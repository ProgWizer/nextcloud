import json,subprocess
from pathlib import Path
ROOT=Path('/root/parakeet-benchmark-20261010')
config=json.loads((ROOT/'configuration.json').read_text())
name='parakeet-setup-20261010'
command="python -m venv --system-site-packages /bench/venv && /bench/venv/bin/python -m pip install --disable-pip-version-check --no-cache-dir 'onnx-asr[cpu,hub]' && /bench/venv/bin/python /bench/fetch_models.py"
args=['docker','run','-d','--name',name,'--cpus','1','--memory','4g','--pids-limit','256','--cap-drop','ALL','--security-opt','no-new-privileges:true','--mount','type=bind,source='+str(ROOT)+',target=/bench','--env','HF_HOME=/bench/cache','--env','HF_HUB_CACHE=/bench/cache/hub','--env','HF_HUB_DISABLE_PROGRESS_BARS=1','--env','OMP_NUM_THREADS=1','--env','OPENBLAS_NUM_THREADS=1','--env','MKL_NUM_THREADS=1','--entrypoint','/bin/sh',config['bot_image'],'-c',command]
p=subprocess.run(args,capture_output=True,text=True,check=True)
print(json.dumps({'setup_container':name,'container_id':p.stdout.strip()}))

