"""Content-free service heartbeat. No Docker API, secrets, or meeting data."""
import json,os,time
from pathlib import Path


def export(states,directory=None):
    directory=directory or os.getenv('SERVICE_STATUS_DIR')
    if not directory:return
    allowed={'media_processing','file_access','web_commands','protocol_delivery','telemost_results','telemost_calendar','bitrix_calendar','bitrix_inbox','bitrix_files','zoom_results','identity_updates','telegram_polling','summary_commands','automatic_protocols','runtime_status'}
    workers={k:{'state':v.get('state') if v.get('state') in {'running','retrying','stopped'} else 'unknown'} for k,v in states.items() if k in allowed and isinstance(v,dict)}
    value={'updated':time.time(),'workers':workers}
    for key,name in [('memory_bytes','memory.current'),('memory_limit_bytes','memory.max')]:
        try:
            raw=(Path('/sys/fs/cgroup')/name).read_text().strip()
            value[key]=int(raw) if raw.isdigit() else None
        except (OSError,ValueError):value[key]=None
    try:
        fields={line.split(':',1)[0]:int(line.split()[1])*1024 for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith(('MemTotal:','MemAvailable:'))}
        value['host_memory_total']=fields.get('MemTotal');value['host_memory_available']=fields.get('MemAvailable')
    except (OSError,ValueError):pass
    root=Path(directory);root.mkdir(mode=0o755,parents=True,exist_ok=True)
    target=root/'status.json';temporary=root/'status.tmp'
    fd=os.open(temporary,os.O_CREAT|os.O_WRONLY|os.O_TRUNC|getattr(os,'O_NOFOLLOW',0),0o644)
    with os.fdopen(fd,'w',encoding='utf-8') as stream:json.dump(value,stream)
    temporary.replace(target)
