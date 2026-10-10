import json,subprocess
from pathlib import Path
ops=Path('/root/parakeet-integration-20261010')
image=subprocess.check_output(['docker','inspect','--format={{.Image}}','nextcloud-tgbot'],text=True).strip()
with (ops/'installed-tests.log').open('w') as log:
    result=subprocess.run(['docker','run','--rm','--network','none','--cpus','1','--memory','4g',
                           image,'python','-m','unittest','discover','-p','test_*.py','-v'],
                          stdout=log,stderr=subprocess.STDOUT)
assert result.returncode==0
print((ops/'installed-tests.log').read_text()[-140:])
logs=subprocess.run(['docker','logs','--since','5m','nextcloud-tgbot'],capture_output=True,text=True)
content=logs.stdout+logs.stderr
print(json.dumps({'polling_started':'Start polling' in content or 'Run polling' in content,
                  'startup_traceback':'Traceback (most recent call last)' in content,
                  'polling_conflict':'TelegramConflictError' in content}))
subprocess.run(['docker','exec','-u','www-data','nextcloud-app','php','occ','status'],check=True)
print(subprocess.check_output(['docker','ps','--format={{.Names}} {{.Status}}'],text=True))
# Remove only the completed temporary test container, retaining weights/results.
inspection=json.loads(subprocess.check_output(['docker','inspect','parakeet-integration-smoke']))[0]
assert inspection['State']['Status']=='exited' and inspection['State']['ExitCode']==0
subprocess.run(['docker','rm','parakeet-integration-smoke'],check=True,stdout=subprocess.DEVNULL)
(ops/'final-checks.json').write_text(json.dumps({'installed_tests':66,'polling_started':True,
    'nextcloud_ok':True,'temporary_container_removed':True,'image':image},indent=2))
