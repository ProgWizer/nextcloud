import json, subprocess
from pathlib import Path

root = Path('/root/nextcloud')
for name in ['AGENTS.md', 'tgbot/AGENTS.md']:
    print('\nFILE ' + name)
    print((root / name).read_text())
print('GIT_STATUS')
print(subprocess.run(['git', '-C', str(root), 'status', '--short'], capture_output=True, text=True).stdout)
for container in ['nextcloud-tgbot', 'nextcloud-moderator']:
    data = json.loads(subprocess.check_output(['docker', 'inspect', container]))[0]
    env = dict(value.split('=', 1) for value in data['Config']['Env'])
    keys = ['ASR_MODEL', 'ASR_MODEL_DIR', 'ASR_CPU_THREADS', 'ASR_MAX_SPEECH_SECONDS', 'ASR_VAD_MIN_SILENCE_MS', 'HF_HUB_OFFLINE', 'OLLAMA_MODEL', 'OLLAMA_DRAFT_NUM_PREDICT']
    print(json.dumps({'container': container, 'image': data['Image'], 'tag': data['Config']['Image'], 'state': data['State']['Status'], 'health': data['State'].get('Health', {}).get('Status'), 'settings': {k: env.get(k) for k in keys}, 'mounts': data['Mounts'], 'compose_labels': {k:v for k,v in data['Config'].get('Labels', {}).items() if k.startswith('com.docker.compose.')}}, ensure_ascii=False))
print('MODEL_FILES')
for path in sorted(Path('/root/gigaam-benchmark-20261010/models/gigaam').glob('*')):
    print(path.name, path.stat().st_size)
