import json,subprocess
from pathlib import Path
ROOT=Path('/root/parakeet-benchmark-20261010')
state=json.loads(subprocess.check_output(['docker','inspect','--format','{{json .State}}','parakeet-setup-20261010'],text=True))
assert not state['Running'] and state['ExitCode']==0,'Model preparation is incomplete'
log=(ROOT/'driver.log').open('a')
process=subprocess.Popen(['/usr/bin/python3','-u',str(ROOT/'driver.py')],cwd=ROOT,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
(ROOT/'driver.pid').write_text(str(process.pid))
print(json.dumps({'driver_started':True,'pid':process.pid,'test_cpu_limit':1,'network_during_inference':'none'}))

