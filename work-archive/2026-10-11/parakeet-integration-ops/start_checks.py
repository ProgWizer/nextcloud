import json,subprocess,tarfile
from pathlib import Path
root=Path('/root/parakeet-integration-20261010')
root.mkdir(mode=0o700,exist_ok=True)
with tarfile.open(root/'candidate.tar.gz') as archive:
    for member in archive.getmembers():
        target=(root/member.name).resolve()
        if not target.is_relative_to(root.resolve()) or not member.isfile():
            raise RuntimeError('Unsafe candidate archive')
    archive.extractall(root,filter='data')
code='''import json,subprocess
from pathlib import Path
root=Path('/root/parakeet-integration-20261010')
steps=[('build',['docker','build','-t','nextcloud-parakeet:candidate',str(root/'tgbot')]),
       ('tests',['docker','run','--rm','--network','none','--cpus','1','--memory','4g',
                 'nextcloud-parakeet:candidate','python','-m','unittest','discover','-p','test_*.py','-v'])]
for name,command in steps:
    (root/'check-status.json').write_text(json.dumps({'stage':name,'running':True}))
    with (root/(name+'.log')).open('w') as log:
        result=subprocess.run(command,stdout=log,stderr=subprocess.STDOUT)
    if result.returncode:
        (root/'check-status.json').write_text(json.dumps({'stage':name,'running':False,'exit':result.returncode}))
        raise SystemExit(result.returncode)
(root/'check-status.json').write_text(json.dumps({'stage':'complete','running':False,'exit':0}))
'''
process=subprocess.Popen(['python3','-c',code],start_new_session=True,
                         stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
print(json.dumps({'checks_pid':process.pid}))
