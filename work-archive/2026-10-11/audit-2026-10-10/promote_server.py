"""Back up source, verify an idle bot, then update only its tested image."""
import hashlib
import json
import shutil
import subprocess
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

root = Path('/root/nextcloud')
ops = Path('/root/tgbot-logic-fixes-20261010')
state = json.loads((ops / 'state.json').read_text())
assert state['state'] == 'tested'
assert json.loads(subprocess.check_output(['docker','image','inspect',state['candidate_tag']]))[0]['Id'] == state['candidate_image']
archive = zipfile.ZipFile('/tmp/tgbot-logic-fix-20261010.zip')
manifest = state['manifest']
moderator_now = json.loads(subprocess.check_output(['docker','inspect','nextcloud-moderator']))[0]
assert moderator_now['Image'] == state['moderator_image'], 'Concurrent moderator update'
for path in (root/'tgbot').iterdir():
    if path.is_file() and (path.suffix == '.py' or path.name in {'Dockerfile','requirements.txt','moderation_policy.md'}):
        name='tgbot/'+path.name
        if name not in manifest:
            assert path.read_bytes() == (ops/'candidate'/path.name).read_bytes(), 'Concurrent preserved source change: '+name
compose = ['docker', 'compose', '-f', str(root / 'tgbot/compose.yml'), '-f', str(root / 'tgbot/compose.fast.yml')]
subprocess.run(compose + ['config', '--quiet'], check=True)
idle_code = """import sqlite3,os,json,time
from pathlib import Path
db=sqlite3.connect('file:'+os.getenv('REVIEW_DB_PATH','/state/reviews.sqlite3')+'?mode=ro',uri=True)
busy=db.execute("SELECT count(*) FROM materials WHERE status IN ('received','queued','transcribing','checking','saving','saving_recording') OR generation_state='generating'").fetchone()[0]
publishing=db.execute("SELECT count(*) FROM items WHERE status='publishing' AND updated_at>=?",(time.time()-1800,)).fetchone()[0]
actions=db.execute("SELECT count(*) FROM object_actions WHERE phase='running'").fetchone()[0] if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='object_actions'").fetchone() else 0
temporary=sum(p.is_dir() and p.name.startswith(('meeting-','gigaam-audio-','gpt-draft-')) for p in Path('/tmp').iterdir())
print(json.dumps({'busy':busy,'publishing':publishing,'actions':actions,'temporary':temporary}))
"""
idle = json.loads(subprocess.check_output(['docker', 'exec', 'nextcloud-tgbot', 'python', '-c', idle_code]))
assert not any(idle.values()), 'Bot has active jobs: ' + json.dumps(idle)
for name, record in manifest.items():
    path = root / name
    actual = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None
    assert actual == record['before'], 'Concurrent source change: ' + name
backup = root / 'backups' / ('tgbot-logic-' + datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S'))
backup.mkdir(mode=0o700, parents=True)
names = list(manifest) + ['AGENTS.md','README.md','tgbot/AGENTS.md','tgbot/README.md']
for name in names:
    original = root / name
    if original.exists():
        saved = backup / name
        saved.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(original, saved)
        assert saved.read_bytes() == original.read_bytes(), name
state.update(backup=str(backup), started=datetime.now(timezone.utc).isoformat(), state='promoting')
(ops / 'state.json').write_text(json.dumps(state, indent=2))
for name, record in manifest.items():
    content = archive.read(name)
    assert hashlib.sha256(content).hexdigest() == record['after']
    (root / name).write_bytes(content)
note = archive.read('note.txt').decode('utf-8')
for name in ['AGENTS.md','README.md','tgbot/AGENTS.md','tgbot/README.md']:
    path = root / name
    content = path.read_text()
    if '## Исправления логики и удобства — 2026-10-10' not in content:
        path.write_text(content + note)
    elif '## Полный проход Telegram интерфейса — 2026-10-10' not in content:
        path.write_text(content + '\n\n## Полный проход Telegram интерфейса — 2026-10-10' + note.split('## Полный проход Telegram интерфейса — 2026-10-10',1)[1])
    feedback_marker = '## Уточнения интерфейса по приёмке — 2026-10-11'
    if feedback_marker in note and feedback_marker not in path.read_text():
        path.write_text(path.read_text() + '\n\n' + feedback_marker + note.split(feedback_marker, 1)[1])
override = ops / 'runtime.yml'
override.write_text('services:\n  tgbot:\n    image: ' + state['candidate_tag'] + '\n')
try:
    subprocess.run(compose + ['-f', str(override), 'up', '-d', '--no-deps', '--no-build', 'tgbot'], check=True)
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        current = json.loads(subprocess.check_output(['docker', 'inspect', 'nextcloud-tgbot']))[0]
        health = current['State'].get('Health', {}).get('Status')
        if health == 'healthy':
            break
        if health == 'unhealthy' or current['State']['Status'] != 'running':
            raise RuntimeError('Candidate bot unhealthy')
        time.sleep(5)
    else:
        raise RuntimeError('Candidate healthcheck timeout')
except Exception:
    rollback = ops / 'rollback.yml'
    rollback.write_text('services:\n  tgbot:\n    image: ' + state['old_image'] + '\n')
    subprocess.run(compose + ['-f', str(rollback), 'up', '-d', '--no-deps', '--no-build', 'tgbot'], check=True)
    for name in names:
        saved = backup / name
        if saved.exists():
            shutil.copy2(saved, root / name)
    state['state'] = 'rolled_back'
    (ops / 'state.json').write_text(json.dumps(state, indent=2))
    raise
moderator = json.loads(subprocess.check_output(['docker', 'inspect', 'nextcloud-moderator']))[0]
assert moderator['Image'] == state['moderator_image']
assert current['Image'] == state['candidate_image']
state.update(state='deployed', new_image=current['Image'])
(ops / 'state.json').write_text(json.dumps(state, indent=2))
print(json.dumps({'state':state['state'],'health':health,'moderator_preserved':True,'source_backup_verified':True}))
