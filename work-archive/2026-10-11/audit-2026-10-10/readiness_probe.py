"""Read only operational metadata; never read credentials or meeting bodies."""
import json
import shutil
import subprocess
from pathlib import Path
from urllib.request import urlopen

containers = []
ids = subprocess.check_output(['docker', 'ps', '-aq']).decode().split()
for item in json.loads(subprocess.check_output(['docker', 'inspect', *ids])):
    name = item['Name'].lstrip('/')
    if name.startswith('nextcloud-'):
        containers.append({'name': name, 'status': item['State']['Status'],
            'health': item['State'].get('Health', {}).get('Status'),
            'restarts': item['RestartCount'], 'memory_limit_gib': round(item['HostConfig']['Memory']/2**30, 2),
            'cpu_limit': item['HostConfig']['NanoCpus']/1e9,
            'ports': sorted((item['NetworkSettings'].get('Ports') or {}).keys()),
            'published_ports': {key: [v['HostPort'] for v in value] for key, value in (item['NetworkSettings'].get('Ports') or {}).items() if value}})
root = Path('/root/nextcloud')
backup = root/'backups'
backup_entries = []
if backup.exists():
    for item in sorted(backup.iterdir()):
        if item.is_dir():
            files = [p for p in item.rglob('*') if p.is_file()]
            backup_entries.append({'name': item.name, 'files': len(files),
                'database_files': sum(p.suffix.lower() in {'.sql', '.sqlite3', '.db', '.dump'} for p in files),
                'archives': sum(p.suffix.lower() in {'.gz', '.zip', '.tar', '.zst', '.bz2'} for p in files)})
timers = subprocess.run(['systemctl', 'list-timers', '--all', '--no-pager'], capture_output=True, text=True).stdout
timer_names = [line.split()[-2:] for line in timers.splitlines() if any(x in line.lower() for x in ('backup', 'restic', 'borg'))]
cron = subprocess.run(['crontab', '-l'], capture_output=True, text=True).stdout
cron_files = [Path('/etc/crontab'), *Path('/etc/cron.d').glob('*')]
cron += '\n'.join(p.read_text(errors='replace') for p in cron_files if p.is_file())
backup_cron_detected = any(x in cron.lower() for x in ('backup', 'restic', 'borg', 'mariadb-dump', 'mysqldump'))
disk = shutil.disk_usage('/var/lib/docker')
memory = dict(line.split(':', 1) for line in Path('/proc/meminfo').read_text().splitlines())
try:
    with urlopen('http://13.140.94.101/status.php', timeout=10) as response:
        public = {'url_scheme': response.url.split(':',1)[0], 'status': response.status}
except Exception as exc:
    public = {'error': type(exc).__name__}
db_code = """import os,json,sqlite3
db=sqlite3.connect('file:'+os.getenv('REVIEW_DB_PATH','/state/reviews.sqlite3')+'?mode=ro',uri=True)
print(json.dumps({'materials':dict(db.execute('SELECT status,count(*) FROM materials GROUP BY status').fetchall()),'generation':dict(db.execute('SELECT generation_state,count(*) FROM materials GROUP BY generation_state').fetchall()),'items':dict(db.execute('SELECT status,count(*) FROM items GROUP BY status').fetchall()),'actions':dict(db.execute('SELECT phase,count(*) FROM object_actions GROUP BY phase').fetchall())}))
"""
states = json.loads(subprocess.check_output(['docker', 'exec', 'nextcloud-tgbot', 'python', '-c', db_code]))
health = subprocess.run(['docker', 'exec', 'nextcloud-tgbot', 'python', 'healthcheck.py'], capture_output=True)
logs = subprocess.check_output(['docker', 'logs', '--since', '24h', 'nextcloud-tgbot'], stderr=subprocess.STDOUT).decode(errors='replace')
result = {'containers': containers, 'public_nextcloud': public,
    'disk_gib': {'total': round(disk.total/2**30,1), 'free': round(disk.free/2**30,1)},
    'ram_gib': {'total': round(int(memory['MemTotal'].split()[0])/2**20,1),
                'available': round(int(memory['MemAvailable'].split()[0])/2**20,1)},
    'backup_entries': backup_entries, 'backup_timer_names': timer_names,
    'backup_cron_detected': backup_cron_detected, 'workflow_counts': states,
    'live_healthcheck_passed': health.returncode==0,
    'bot_logs_24h': {'error_lines': sum('ERROR' in line for line in logs.splitlines()),
                     'polling_conflicts': sum('TerminatedByOtherGetUpdates' in line for line in logs.splitlines())}}
print(json.dumps(result, ensure_ascii=False))
