"""Guarded GigaAM replacement, with offline validation and automatic code rollback."""
import argparse, datetime, hashlib, importlib.util, json, os, re, shutil, subprocess, time, zipfile
from pathlib import Path

OPS=Path('/root/gigaam-integration-20261010')
ROOT=Path('/root/nextcloud')
RELEASE=OPS/'release'
STATE=OPS/'deployment.json'
PREFIX=['docker','compose','-f',str(ROOT/'tgbot/compose.yml'),'-f',str(ROOT/'tgbot/compose.fast.yml')]
KEYS=['ASR_MODEL','ASR_MODEL_DIR','ASR_CPU_THREADS','ASR_MAX_SPEECH_SECONDS','ASR_VAD_MIN_SILENCE_MS','HF_HUB_OFFLINE','OLLAMA_MODEL','OLLAMA_DRAFT_NUM_PREDICT']

def run(args):
    result=subprocess.run(args,capture_output=True,text=True)
    if result.returncode:
        raise RuntimeError('Command failed: '+' '.join(args[:3])+'; exit='+str(result.returncode))
    return result.stdout.strip()

def digest(path):
    if not path.is_file(): return None
    with path.open('rb') as stream: return hashlib.file_digest(stream,'sha256').hexdigest()

def checked(name):
    path=(ROOT/name).resolve()
    assert path.is_relative_to(ROOT.resolve()) and path!=ROOT.resolve()
    return path

def inspect(name='nextcloud-tgbot'):
    return json.loads(run(['docker','inspect',name]))[0]

def settings(data):
    env=dict(value.split('=',1) for value in data['Config']['Env'])
    return {key:env.get(key) for key in KEYS}

def check_files(manifest,key):
    for name,record in manifest.items():
        assert digest(checked(name))==record[key],'Concurrent source edit: '+name

def save(data):
    STATE.write_text(json.dumps(data,indent=2))

def health(timeout=240):
    until=time.monotonic()+timeout
    while time.monotonic()<until:
        data=inspect()
        if data['State']['Status']=='running' and data['State'].get('Health',{}).get('Status')=='healthy': return
        if data['State']['Status'] in {'exited','dead'}: raise RuntimeError('Bot exited during startup')
        time.sleep(3)
    raise RuntimeError('Bot did not become healthy')

def idle():
    # Meeting/GPT handlers hold these directories while awaiting external stages.
    code="from pathlib import Path; import sqlite3,os,json,time; dirs=sum(p.is_dir() and p.name.startswith(('meeting-','gpt-draft-','gigaam-audio-','parakeet-audio-')) for p in Path('/tmp').iterdir()); db=sqlite3.connect('file:'+os.getenv('REVIEW_DB_PATH','/state/reviews.sqlite3')+'?mode=ro',uri=True); print(json.dumps({'directories':dirs,'generating':db.execute(\"SELECT count(*) FROM materials WHERE generation_state='generating'\").fetchone()[0],'publishing':db.execute(\"SELECT count(*) FROM items WHERE status='publishing' AND updated_at>=?\",(time.time()-1800,)).fetchone()[0]}))"
    value=json.loads(run(['docker','exec','nextcloud-tgbot','python','-c',code]))
    return not any(value.values())

def await_idle():
    stable=0; until=time.monotonic()+600
    while stable<4:
        if time.monotonic()>until: raise RuntimeError('Bot is processing a job; restart deferred')
        stable=stable+1 if idle() else 0
        time.sleep(3)

def counts():
    code="import sqlite3,os,json; db=sqlite3.connect('file:'+os.getenv('REVIEW_DB_PATH','/state/reviews.sqlite3')+'?mode=ro',uri=True); print(json.dumps({t:db.execute('SELECT count(*) FROM '+t).fetchone()[0] for t in ['materials','drafts']}))"
    return json.loads(run(['docker','exec','nextcloud-tgbot','python','-c',code]))

def prepare():
    assert not STATE.exists(),'Deployment already prepared'
    RELEASE.mkdir(mode=0o700,exist_ok=True)
    with zipfile.ZipFile(OPS/'release.zip') as archive:
        for name in archive.namelist():
            assert (RELEASE/name).resolve().is_relative_to(RELEASE.resolve())
        archive.extractall(RELEASE)
    manifest=json.loads((RELEASE/'release-manifest.json').read_text())
    check_files(manifest,'before')
    for name,record in manifest.items():
        assert digest(RELEASE/name)==record['after'],name
    runtime=json.loads((OPS/'runtime.json').read_text())
    current=inspect()
    assert current['Image']==runtime['image'] and settings(current)==runtime['settings'],'Production changed since inspection'
    run(PREFIX+['config','--quiet'])
    spec=importlib.util.spec_from_file_location('release_asr_models',RELEASE/'tgbot/asr_models.py')
    models=importlib.util.module_from_spec(spec);spec.loader.exec_module(models)
    volume='tgbot_gigaam_models'
    run(['docker','volume','create','--label','com.docker.compose.project=tgbot','--label','com.docker.compose.volume=gigaam_models',volume])
    model_root=Path(json.loads(run(['docker','volume','inspect',volume]))[0]['Mountpoint'])
    assert model_root.resolve()==Path('/var/lib/docker/volumes/tgbot_gigaam_models/_data').resolve()
    for name,(size,sha) in models.MODEL_FILES.items():
        folder,filename=name.split('/',1)
        source=(Path('/root/gigaam-benchmark-20261010/models/gigaam') if folder=='gigaam' else Path('/root/parakeet-benchmark-20261010/models/vad'))/filename
        assert source.stat().st_size==size and digest(source)==sha,name
        target=model_root/name
        assert target.resolve().is_relative_to(model_root.resolve())
        target.parent.mkdir(parents=True,exist_ok=True)
        if target.exists(): assert target.stat().st_size==size and digest(target)==sha,name
        else: shutil.copy2(source,target)
        target.chmod(0o644)
    models.check_models(model_root,verify_hashes=True)
    tag='nextcloud-gigaam:release-'+datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%d-%H%M%S')
    base_tag='nextcloud-gigaam:base-'+current['Image'].split(':')[1][:12]
    run(['docker','image','tag',current['Image'],base_tag])
    assert run(['docker','image','inspect',base_tag,'--format','{{.Id}}'])==current['Image']
    changed_python=[Path(name).name for name,record in manifest.items() if name.startswith('tgbot/') and name.endswith('.py') and record['after'] is not None]
    dockerfile=RELEASE/'tgbot/Dockerfile.release'
    dockerfile.write_text('FROM '+base_tag+'\nCOPY '+' '.join(changed_python)+' /app/\nRUN rm -f /app/test_transcription_parakeet.py\n')
    run(['docker','build','--pull=false','-t',tag,'-f',str(dockerfile),str(RELEASE/'tgbot')])
    test=subprocess.run(['docker','run','--rm','--network','none','--cpus','1','--memory','2g','-e','HF_HUB_OFFLINE=1','--entrypoint','python',tag,'-m','unittest','discover','-p','test_*.py','-v'],capture_output=True,text=True)
    log=test.stdout+test.stderr
    (OPS/'unit-tests.log').write_text(log)
    if test.returncode: raise RuntimeError('Unit tests failed; inspect unit-tests.log')
    count=re.search(r'Ran (\d+) tests? in',log)
    assert count,'Unit test count not found'
    print('UNIT_TESTS_PASSED '+count.group(1),flush=True)
    # Test the actual loader with networking disabled before restart.
    run(['docker','run','--rm','--network','none','--cpus','1','--memory','4g','-v',volume+':/asr-models:ro','-e','HF_HUB_OFFLINE=1','--entrypoint','python',tag,'preload_asr.py'])
    smoke=subprocess.run(['docker','run','--rm','--network','none','--cpus','1','--memory','4g','-v',volume+':/asr-models:ro','-v','/root/gigaam-benchmark-20261010/synthetic:/synthetic:ro','-v',str(OPS/'asr_smoke.py')+':/app/asr_smoke.py:ro','-e','HF_HUB_OFFLINE=1','--entrypoint','python',tag,'/app/asr_smoke.py'],capture_output=True,text=True)
    (OPS/'asr-smoke.log').write_text(smoke.stdout+smoke.stderr)
    if smoke.returncode: raise RuntimeError('Offline ASR smoke failed; inspect asr-smoke.log')
    result=json.loads(smoke.stdout.strip().splitlines()[-1])
    original=OPS/'original-code'
    with zipfile.ZipFile(OPS/'source.zip') as archive:
        for name,record in manifest.items():
            if record['before'] is not None:
                target=original/name; target.parent.mkdir(parents=True,exist_ok=True)
                target.write_bytes(archive.read(name))
                assert digest(target)==record['before']
    moderator=inspect('nextcloud-moderator')
    state={'state':'prepared','manifest':manifest,'old_image':current['Image'],'old_tag':current['Config']['Image'],'new_tag':tag,'new_image':run(['docker','image','inspect',tag,'--format','{{.Id}}']),'settings_before':settings(current),'volume':volume,'tests':int(count.group(1)),'smoke':result,'moderator_image':moderator['Image'],'moderator_started':moderator['State']['StartedAt'],'original_mounts':current['Mounts']}
    save(state)
    print(json.dumps({'state':'prepared','tests':state['tests'],'offline_asr':result},ensure_ascii=False),flush=True)

def rollback(state):
    check_files(state['manifest'],'after')
    for name,record in state['manifest'].items():
        target=checked(name)
        if record['before'] is None: target.unlink(missing_ok=True)
        else: shutil.copy2(OPS/'original-code'/name,target)
    run(['docker','image','tag',state['old_image'],state['old_tag']])
    run(PREFIX+['config','--quiet'])
    run(PREFIX+['up','-d','--no-build','--pull','never','--no-deps','tgbot'])
    health()
    state['state']='rolled_back';save(state)

def apply():
    state=json.loads(STATE.read_text())
    assert state['state']=='prepared'
    await_idle()
    assert inspect()['Image']==state['old_image'] and settings(inspect())==state['settings_before'],'Production changed'
    check_files(state['manifest'],'before')
    state['counts_before']=counts()
    # Keep the already-tested code of other modules and every runtime secret.
    for name,record in state['manifest'].items():
        target=checked(name)
        if record['after'] is None: target.unlink()
        else: shutil.copy2(RELEASE/name,target)
    state['state']='files_applied';save(state)
    try:
        run(PREFIX+['config','--quiet'])
        run(['docker','image','tag',state['new_tag'],state['old_tag']])
        run(PREFIX+['up','-d','--no-build','--pull','never','--no-deps','tgbot'])
        health()
        current=inspect()
        assert current['Image']==state['new_image']
        expected=dict(state['settings_before']);expected['ASR_MODEL']='gigaam-v3-e2e-rnnt'
        assert settings(current)==expected,'Unexpected runtime setting changes'
        moderator=inspect('nextcloud-moderator')
        assert moderator['Image']==state['moderator_image'] and moderator['State']['StartedAt']==state['moderator_started'],'Moderator was changed'
        old_mounts={row['Destination']:row.get('Name') or row['Source'] for row in state['original_mounts']}
        new_mounts={row['Destination']:row.get('Name') or row['Source'] for row in current['Mounts']}
        for destination,value in old_mounts.items():
            if destination!='/asr-models': assert new_mounts[destination]==value,'State mount changed'
        assert new_mounts['/asr-models']==state['volume']
        status=json.loads(run(['docker','exec','-u','www-data','nextcloud-app','php','occ','status','--output=json']))
        assert status.get('installed') and not status.get('maintenance') and not status.get('needsDbUpgrade')
        state.update(state='deployed',counts_after=counts(),started=current['State']['StartedAt'],settings=settings(current),nextcloud_version=status['versionstring'])
        assert all(state['counts_after'][key]>=value for key,value in state['counts_before'].items()),'Saved item count decreased'
        save(state)
        print(json.dumps({'state':'deployed','healthy':True,'settings':state['settings'],'tests':state['tests'],'counts_before':state['counts_before'],'counts_after':state['counts_after'],'moderator_preserved':True,'nextcloud_healthy':True}),flush=True)
    except Exception:
        rollback(state)
        raise

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('action',choices=['prepare','apply','rollback']);args=parser.parse_args()
    if args.action=='rollback': rollback(json.loads(STATE.read_text()))
    else: {'prepare':prepare,'apply':apply}[args.action]()
