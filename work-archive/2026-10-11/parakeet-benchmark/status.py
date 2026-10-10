import json,subprocess
from pathlib import Path
ROOT=Path('/root/parakeet-benchmark-20261010')
result={}
for name in ['driver-status.json','results/progress-parakeet.json','results/progress-whisper.json','results/parakeet.json','results/whisper.json']:
    path=ROOT/name
    if path.exists(): result[name]=json.loads(path.read_text())
result['containers']=subprocess.check_output(['docker','ps','--format','{{.Names}} | {{.Status}}'],text=True).splitlines()
result['cpu']=subprocess.check_output(['docker','stats','--no-stream','--format','{{.Name}} | {{.CPUPerc}} | {{.MemUsage}}'],text=True).splitlines()
if result.get('driver-status.json',{}).get('stage')=='failed':
    result['driver_log']=(ROOT/'driver.log').read_text()[-5000:]
    failed=result['driver-status.json'].get('model')
    logs=ROOT/'results'/('runtime-'+str(failed)+'.log')
    if logs.exists(): result['error_log']=logs.read_text()[-5000:]
print(json.dumps(result,ensure_ascii=False,indent=2))

