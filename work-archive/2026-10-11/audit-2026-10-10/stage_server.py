"""Prepare and test an isolated bot image, preserving current moderator sources."""
import hashlib
import json
import shutil
import subprocess
import zipfile
from pathlib import Path

root = Path('/root/nextcloud')
ops = Path('/root/tgbot-logic-fixes-20261010')
ops.mkdir(mode=0o700, exist_ok=True)
archive = zipfile.ZipFile('/tmp/tgbot-logic-fix-20261010.zip')
manifest = json.loads(archive.read('manifest.json'))
for name, record in manifest.items():
    target = root / name
    actual = hashlib.sha256(target.read_bytes()).hexdigest() if target.exists() else None
    assert actual == record['before'], 'Concurrent source change: ' + name
container = json.loads(subprocess.check_output(['docker', 'inspect', 'nextcloud-tgbot']))[0]
moderator = json.loads(subprocess.check_output(['docker', 'inspect', 'nextcloud-moderator']))[0]
state = {'old_image': container['Image'], 'moderator_image': moderator['Image'], 'manifest': manifest,
         'candidate_tag': 'meeting-tgbot:logic-fix-20261010', 'state': 'staging'}
(ops / 'state.json').write_text(json.dumps(state, indent=2))
candidate = ops / 'candidate'
candidate.mkdir(exist_ok=True)
for path in (root / 'tgbot').iterdir():
    if path.is_file() and (path.suffix == '.py' or path.name in {'Dockerfile', 'requirements.txt', '.dockerignore', 'moderation_policy.md'}):
        shutil.copy2(path, candidate / path.name)
for name, record in manifest.items():
    content = archive.read(name)
    assert hashlib.sha256(content).hexdigest() == record['after'], name
    (candidate / Path(name).name).write_bytes(content)
print('SOURCE_VERIFIED', flush=True)
subprocess.run(['docker', 'build', '-t', state['candidate_tag'], str(candidate)], check=True)
state['candidate_image'] = json.loads(subprocess.check_output(['docker','image','inspect',state['candidate_tag']]))[0]['Id']
subprocess.run(['docker', 'run', '--rm', '--network', 'none', '--entrypoint', 'python', state['candidate_tag'],
                '-m', 'unittest', 'discover', '-p', 'test_*.py', '-v'], check=True)
state['state'] = 'tested'
(ops / 'state.json').write_text(json.dumps(state, indent=2))
print('CANDIDATE_TESTS_PASSED', flush=True)
