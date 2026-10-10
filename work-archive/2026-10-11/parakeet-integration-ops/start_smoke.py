import json,subprocess
from pathlib import Path
root=Path('/root/parakeet-integration-20261010')
command=['docker','run','--name','parakeet-integration-smoke','--network','none','--cpus','1',
         '--memory','4g','--read-only','--tmpfs','/tmp:size=256m',
         '-e','ASR_MODEL_DIR=/asr-models','-e','HF_HUB_OFFLINE=1',
         '-v','/root/parakeet-benchmark-20261010/models:/asr-models:ro',
         '-v','/root/parakeet-benchmark-20261010/input.wav:/input.wav:ro',
         '-v',str(root/'asr_smoke.py')+':/smoke.py:ro',
         'nextcloud-parakeet:candidate','python','/smoke.py']
with (root/'smoke.log').open('w') as log:
    process=subprocess.Popen(command,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
print(json.dumps({'smoke_pid':process.pid}))
