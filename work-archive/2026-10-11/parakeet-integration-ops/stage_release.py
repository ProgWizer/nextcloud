import json,os,subprocess,tarfile
from pathlib import Path
root=Path('/root/parakeet-integration-20261010')
stage=root/'release'
stage.mkdir(mode=0o700,exist_ok=True)
with tarfile.open(root/'release.tar.gz') as archive:
    for member in archive.getmembers():
        if not (stage/member.name).resolve().is_relative_to(stage.resolve()) or not member.isfile():
            raise RuntimeError('Unsafe release archive')
    archive.extractall(stage,filter='data')
# Compose consumes the original server env file; its contents are never read here.
env=stage/'tgbot/.env'
if not env.exists():
    env.symlink_to('/root/nextcloud/tgbot/.env')
compose=['docker','compose','--project-name','tgbot','-f',str(stage/'tgbot/compose.yml'),
         '-f',str(stage/'tgbot/compose.fast.yml')]
subprocess.run(compose+['config','--quiet'],check=True)
result=subprocess.run(compose+['config','--format','json'],capture_output=True,check=True)
config=json.loads(result.stdout)
environment=config['services']['tgbot']['environment']
print(json.dumps({'compose_valid':True,'asr':{key:environment.get(key) for key in
      ['ASR_MODEL','ASR_MODEL_DIR','ASR_CPU_THREADS','ASR_MAX_SPEECH_SECONDS','HF_HUB_OFFLINE']},
      'model_volume':config['volumes']['parakeet_models']['name']}))
existing=json.loads(subprocess.check_output(['docker','inspect','nextcloud-tgbot']))[0]
project=existing['Config']['Labels']['com.docker.compose.project']
assert project=='tgbot', project
print('EXISTING_PROJECT_MATCHES')
