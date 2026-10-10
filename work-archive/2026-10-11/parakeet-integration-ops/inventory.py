import hashlib,json,subprocess
from pathlib import Path
root=Path('/root/nextcloud')
names=['AGENTS.md','README.md','scripts/deploy.sh','tgbot/AGENTS.md','tgbot/README.md','tgbot/.env.example','tgbot/bot.py','tgbot/intake.py','tgbot/transcription.py','tgbot/test_transcription.py','tgbot/test_media_pipeline.py','tgbot/requirements.txt','tgbot/compose.yml','tgbot/compose.fast.yml','tgbot/healthcheck.py']
files={name:hashlib.sha256((root/name).read_bytes()).hexdigest() if (root/name).exists() else None for name in names}
Path('/root/parakeet-integration-baseline.json').write_text(json.dumps(files,indent=2))
print(json.dumps(files,indent=2))
package=Path('/root/parakeet-benchmark-20261010/venv/lib/python3.12/site-packages/onnx_asr')
for file in package.rglob('*.py'):
    content=file.read_text()
    if 'silero' in content and ('repo_id' in content or 'onnx-community' in content):
        print('PACKAGE',file.name)
        print(content[:14000])
