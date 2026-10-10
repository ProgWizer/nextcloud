"""Check the installed feedback revision without creating more source fixtures."""
import hashlib
import json
import subprocess
from pathlib import Path

root = Path('/root/nextcloud')
ops = Path('/root/tgbot-logic-fixes-20261010')
state = json.loads((ops / 'state.json').read_text())
assert state['state'] == 'deployed'
bot = json.loads(subprocess.check_output(['docker', 'inspect', 'nextcloud-tgbot']))[0]
moderator = json.loads(subprocess.check_output(['docker', 'inspect', 'nextcloud-moderator']))[0]
assert bot['Image'] == state['candidate_image']
assert bot['State']['Health']['Status'] == 'healthy'
assert moderator['Image'] == state['moderator_image']
assert moderator['State']['Health']['Status'] == 'healthy'
for name, record in state['manifest'].items():
    assert hashlib.sha256((root / name).read_bytes()).hexdigest() == record['after'], name
    body = subprocess.check_output(['docker', 'exec', 'nextcloud-tgbot', 'cat', '/app/' + Path(name).name])
    assert hashlib.sha256(body).hexdigest() == record['after'], name
for name in ['AGENTS.md', 'README.md', 'tgbot/AGENTS.md', 'tgbot/README.md']:
    assert '## Уточнения интерфейса по приёмке — 2026-10-11' in (root / name).read_text()
logs = subprocess.check_output(['docker', 'logs', '--since', state['started'], 'nextcloud-tgbot'],
                               stderr=subprocess.STDOUT).decode(errors='replace')
assert 'Start polling' in logs
assert 'ERROR' not in logs and 'TerminatedByOtherGetUpdates' not in logs and 'Conflict: terminated' not in logs
status = json.loads(subprocess.check_output(['docker', 'compose', '-f', str(root / 'docker-compose.yml'),
    'exec', '-T', '-u', 'www-data', 'nextcloud', 'php', 'occ', 'status', '--output=json']))
assert status['installed'] and not status['maintenance'] and not status['needsDbUpgrade']
result = {'source_hashes': True, 'health': True, 'moderator': True, 'polling': True,
          'nextcloud': True, 'feedback_docs': True, 'image': state['candidate_image']}
(ops / 'verification.json').write_text(json.dumps(result))
print(json.dumps(result))
