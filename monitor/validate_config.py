"""Validate resolved Compose settings without reading state or Docker."""
import json
import sys
from monitor import Settings

config=json.load(sys.stdin)
service=config['services']['monitor']
enabled=str(service['environment'].get('MONITOR_ENABLED','1'))
if enabled not in {'0','1'}:raise ValueError('MONITOR_ENABLED must be 0 or 1')
Settings(service['environment'])
if service.get('network_mode')!='none' or service.get('ports') or not service.get('read_only'):
    raise ValueError('Monitor isolation configuration changed')
mounts={volume['target']:volume for volume in service['volumes']}
if any(not mounts[target].get('read_only') for target in ['/var/run/docker.sock','/backups','/review']):
    raise ValueError('Monitor input mounts must be read-only')
print(enabled)
