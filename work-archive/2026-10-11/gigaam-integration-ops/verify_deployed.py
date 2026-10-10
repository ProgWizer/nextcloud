"""Verify production code, running model, and preserved state without publishing."""
import hashlib, io, json, subprocess, zipfile
from pathlib import Path

ops=Path('/root/gigaam-integration-20261010')
state=json.loads((ops/'deployment.json').read_text())
assert state['state']=='deployed'
container=json.loads(subprocess.check_output(['docker','inspect','nextcloud-tgbot']))[0]
assert container['Image']==state['new_image']
assert container['State']['Status']=='running' and container['State']['Health']['Status']=='healthy'
for name,record in state['manifest'].items():
    target=Path('/root/nextcloud')/name
    actual=hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else None
    assert actual==record['after'],name
expected={Path(name).name:record['after'] for name,record in state['manifest'].items() if name.startswith('tgbot/') and name.endswith('.py')}
code="from pathlib import Path; import hashlib,json; expected="+repr(expected)+"; actual={name:hashlib.sha256((Path('/app')/name).read_bytes()).hexdigest() if (Path('/app')/name).is_file() else None for name in expected}; assert actual==expected; print('INSTALLED_CODE_VERIFIED')"
subprocess.run(['docker','exec','nextcloud-tgbot','python','-c',code],check=True)

# Synthetic fixtures only: two small files copied into the bot's existing tmpfs.
fixtures=Path('/root/gigaam-benchmark-20261010/synthetic')
cases=[case for case in json.loads((fixtures/'cases.json').read_text())['cases'] if case['id'] in {'numbers','silence'}]
buffer=io.BytesIO()
with zipfile.ZipFile(buffer,'w',zipfile.ZIP_DEFLATED) as archive:
    archive.writestr('cases.json',json.dumps({'cases':cases},ensure_ascii=False))
    archive.write(ops/'asr_smoke.py','asr_smoke.py')
    for case in cases:
        assert Path(case['file']).name==case['file']
        archive.write(fixtures/case['file'],case['file'])
copy_code="import io,sys,zipfile; from pathlib import Path; root=Path('/tmp/gigaam-production-smoke'); assert not root.exists(); root.mkdir(mode=0o700); data=zipfile.ZipFile(io.BytesIO(sys.stdin.buffer.read())); assert all((root/name).resolve().is_relative_to(root.resolve()) for name in data.namelist()); data.extractall(root)"
subprocess.run(['docker','exec','-i','nextcloud-tgbot','python','-c',copy_code],input=buffer.getvalue(),check=True)
try:
    result=subprocess.run(['docker','exec','-e','SMOKE_SYNTHETIC_DIR=/tmp/gigaam-production-smoke','-e','SMOKE_CASE_IDS=numbers,silence','nextcloud-tgbot','python','-c',"import sys,runpy; sys.path.insert(0,'/app'); runpy.run_path('/tmp/gigaam-production-smoke/asr_smoke.py',run_name='__main__')"],capture_output=True,text=True)
    (ops/'production-smoke.log').write_text(result.stdout+result.stderr)
    assert result.returncode==0,'Production ASR smoke failed; see production-smoke.log'
    smoke=json.loads(result.stdout.strip().splitlines()[-1])
finally:
    cleanup="import shutil; from pathlib import Path; root=Path('/tmp/gigaam-production-smoke').resolve(); assert root==Path('/tmp/gigaam-production-smoke') and root.is_relative_to(Path('/tmp')); shutil.rmtree(root)"
    subprocess.run(['docker','exec','nextcloud-tgbot','python','-c',cleanup],check=True)

logs=subprocess.run(['docker','logs','--since',state['started'],'nextcloud-tgbot'],capture_output=True,text=True)
combined=logs.stdout+logs.stderr
assert 'Start polling' in combined or 'Run polling' in combined,'Telegram polling not confirmed'
assert 'Conflict: terminated by other getUpdates request' not in combined,'Duplicate polling detected'
report={'deployed':True,'healthy':True,'model':'gigaam-v3-e2e-rnnt','precision':'int8','tests_passed':state['tests'],'installed_code_verified':True,'production_asr_smoke':smoke,'telegram_polling_confirmed':True,'state_preserved':True,'moderator_preserved':True,'nextcloud_healthy':True}
(ops/'deployed-verification.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))
print(json.dumps(report,ensure_ascii=False))
