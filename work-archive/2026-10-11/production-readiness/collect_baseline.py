"""Read code/config templates and aggregate runtime metadata, never user content."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tarfile

ROOT = Path('/root/nextcloud')
OUT = Path('/tmp/production-readiness-baseline')
OUT.mkdir(mode=0o700, exist_ok=True)
fixed = [
    'AGENTS.md', 'README.md', '.env.example', 'docker-compose.yml',
    'ТЗ_развития_бота.md', 'ПЛАН_ПРОДУКТА.md', 'ГОТОВНОСТЬ_К_ПРОДУ.txt',
    'scripts/deploy.sh', 'tgbot/AGENTS.md', 'tgbot/README.md',
    'tgbot/.env.example', 'tgbot/.dockerignore', 'tgbot/Dockerfile',
    'tgbot/requirements.txt', 'tgbot/compose.yml', 'tgbot/compose.fast.yml',
]
paths = sorted(set(fixed + [str(p.relative_to(ROOT)) for p in (ROOT / 'tgbot').glob('*.py')]))
manifest = {}
missing = []
with tarfile.open(OUT / 'source.tar.gz', 'w:gz') as archive:
    for rel in paths:
        path = ROOT / rel
        if not path.is_file() or path.is_symlink():
            missing.append(rel)
            continue
        manifest[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
        archive.add(path, arcname=rel, recursive=False)

def run(args):
    result = subprocess.run(args, capture_output=True, text=True, timeout=40)
    if result.returncode:
        raise RuntimeError('Metadata command failed: ' + args[0])
    return result.stdout.strip()

container_ids = run(['docker', 'ps', '-aq']).splitlines()
raw = json.loads(run(['docker', 'inspect', *container_ids])) if container_ids else []
containers = []
for item in raw:
    host = item['HostConfig']
    state = item['State']
    containers.append({
        'name': item['Name'].lstrip('/'), 'image': item['Config']['Image'],
        'image_id': item['Image'], 'status': state['Status'],
        'health': state.get('Health', {}).get('Status'),
        'memory_limit_bytes': host['Memory'], 'nano_cpus': host['NanoCpus'],
        'restart_count': item['RestartCount'],
        'ports': item['NetworkSettings'].get('Ports'),
        'networks': sorted(item['NetworkSettings']['Networks']),
        'mounts': [{'type': m['Type'], 'name': m.get('Name'), 'destination': m['Destination']} for m in item['Mounts']],
        'env_names': sorted(e.split('=', 1)[0] for e in item['Config'].get('Env', [])),
    })

report = {
    'source_sha256': manifest, 'missing_source_files': missing,
    'containers': containers, 'logical_cpus': os.cpu_count(),
    'architecture': run(['uname', '-m']),
    'memory_kib': {line.split(':', 1)[0]: int(line.split()[1]) for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith(('MemTotal:', 'MemAvailable:', 'SwapTotal:'))},
    'docker_version': run(['docker', 'version', '--format', '{{.Server.Version}}']),
    'compose_version': run(['docker', 'compose', 'version', '--short']),
    'stats': json.loads('[' + ','.join(run(['docker', 'stats', '--no-stream', '--format', '{{json .}}']).splitlines()) + ']'),
}
(OUT / 'metadata.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
print(json.dumps({'source_files': len(manifest), 'missing': missing, 'containers': len(containers), 'logical_cpus': report['logical_cpus'], 'memory_kib': report['memory_kib']}))
