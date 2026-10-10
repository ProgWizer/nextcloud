import hashlib,json,os,shutil,subprocess
from pathlib import Path
root=Path('/root/nextcloud').resolve()
ops=Path('/root/parakeet-integration-20261010')
manifest=json.loads((ops/'release-manifest.json').read_text())
release=json.loads((ops/'pull-request.json').read_text())
assert release['merge_sha']=='57e5fd7d31b0f658639e54e1f16889084f6986cf'
state_code='''import json,os,sqlite3
path=os.getenv('REVIEW_DB_PATH','/state/reviews.sqlite3')
with sqlite3.connect('file:'+path+'?mode=ro',uri=True,timeout=3) as database:
    active=database.execute("SELECT count(*) FROM materials WHERE status IN ('received','queued','transcribing','checking')").fetchone()[0]
    materials=database.execute('SELECT count(*) FROM materials').fetchone()[0]
    drafts=database.execute('SELECT count(*) FROM drafts').fetchone()[0]
print(json.dumps({'active':active,'materials':materials,'drafts':drafts}))
'''
counts=json.loads(subprocess.check_output(['docker','exec','nextcloud-tgbot','python','-c',state_code]))
print(json.dumps({'predeploy_state':counts}))
if counts['active']:
    raise RuntimeError('Wait for active bot jobs before deployment')
for name,record in manifest.items():
    target=(root/name).resolve()
    assert target.is_relative_to(root) and '.env' not in target.name.replace('.env.example','')
    current=hashlib.sha256(target.read_bytes()).hexdigest() if target.exists() else None
    if current not in (record['before'],record['after']):
        raise RuntimeError('Concurrent source change: '+name)
    candidate=ops/'release'/name
    if record['after'] is not None:
        assert hashlib.sha256(candidate.read_bytes()).hexdigest()==record['after']
rollback=ops/'rollback-source'
rollback.mkdir(mode=0o700,exist_ok=True)
before={'image':subprocess.check_output(['docker','inspect','--format={{.Image}}','nextcloud-tgbot'],text=True).strip(),
        'counts':counts,'release':release,'files':manifest}
(ops/'before-deploy.json').write_text(json.dumps(before,indent=2))
for name,record in manifest.items():
    target=root/name
    backup=rollback/name
    if target.exists() and not backup.exists():
        backup.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(target,backup)
    if record['after'] is None:
        if target.exists():
            target.unlink()
    else:
        target.parent.mkdir(parents=True,exist_ok=True)
        temporary=target.with_name(target.name+'.parakeet-release')
        shutil.copy2(ops/'release'/name,temporary)
        os.replace(temporary,target)
(root/'.parakeet-release.json').write_text(json.dumps(release,indent=2))
log=(ops/'deploy.log').open('w')
code='''import json,subprocess
from pathlib import Path
ops=Path('/root/parakeet-integration-20261010')
(ops/'deploy-status.json').write_text(json.dumps({'running':True}))
result=subprocess.run(['bash','scripts/deploy.sh','bot'],cwd='/root/nextcloud')
(ops/'deploy-status.json').write_text(json.dumps({'running':False,'exit':result.returncode}))
'''
process=subprocess.Popen(['python3','-c',code],stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
print(json.dumps({'source_promoted':len(manifest),'deploy_pid':process.pid,'merge_sha':release['merge_sha']}))
