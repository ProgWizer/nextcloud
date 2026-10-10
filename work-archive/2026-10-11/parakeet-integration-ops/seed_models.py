import json,subprocess
from pathlib import Path
root=Path('/root/parakeet-integration-20261010')
volume='tgbot_parakeet_models'
subprocess.run(['docker','volume','create','--label','com.docker.compose.project=tgbot',
                '--label','com.docker.compose.volume=parakeet_models',volume],check=True)
code='''import shutil
from pathlib import Path
from asr_models import MODEL_FILES,check_models
source=Path('/tested-models'); target=Path('/asr-models')
check_models(source,verify_hashes=True)
for name in MODEL_FILES:
    destination=target/name
    destination.parent.mkdir(parents=True,exist_ok=True)
    if not destination.exists():
        shutil.copyfile(source/name,destination)
check_models(target,verify_hashes=True)
print('PRODUCTION_MODEL_VOLUME_VERIFIED')
'''
subprocess.run(['docker','run','--rm','--network','none','--cpus','1','--memory','1g',
                '-v',volume+':/asr-models',
                '-v','/root/parakeet-benchmark-20261010/models:/tested-models:ro',
                'nextcloud-parakeet:candidate','python','-c',code],check=True)
