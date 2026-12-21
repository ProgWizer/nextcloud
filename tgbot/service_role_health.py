"""Local process/worker health, without model or remote-service probes."""
import json
import os
import time
from pathlib import Path
from service_roles import current_role, worker_enabled, TELEGRAM


def check(snapshot,role,now):
    if not isinstance(snapshot.get('pid'),int) or snapshot['pid'] < 1:
        raise RuntimeError('Invalid worker PID')
    age=now-snapshot['updated']
    if age < -5 or age > 20:
        raise RuntimeError('Worker status is stale')
    workers=snapshot['workers']
    required={'automatic_protocols','runtime_status'} if role=='automatic' else {'summary_commands','runtime_status'} if role=='summary' else TELEGRAM|{'runtime_status'} if role=='telegram' else {'media_processing','file_access','protocol_delivery','runtime_status'}
    if not required <= workers.keys():
        raise RuntimeError('Required workers are missing')
    for name,value in workers.items():
        if not worker_enabled(role,name) or value['state']!='running':
            raise RuntimeError('Worker ownership or liveness failed')


def main():
    if current_role() == 'core':
        from core_dependencies import verify
        verify()
    snapshot=json.loads(Path('/tmp/meetingbot-workers.json').read_text())
    check(snapshot,current_role(),time.time())
    os.kill(snapshot['pid'],0)


if __name__=='__main__':
    main()
