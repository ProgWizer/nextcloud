"""Read-only operational checks. No recordings, credentials, or external messages."""
from datetime import datetime,timezone
from contextlib import closing
import http.client
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import sqlite3
import sys
import tempfile
import time

MAX_JSON=1024*1024
STOP=False

def positive(environment,name,default):
    value=str(environment.get(name,default))
    if not value.isascii() or not value.isdecimal() or int(value)<1:
        raise ValueError('Invalid positive monitor parameter: '+name)
    return int(value)

def read_json(path,maximum=MAX_JSON):
    descriptor=os.open(path,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0))
    with os.fdopen(descriptor,'rb') as stream:
        content=stream.read(maximum+1)
    if len(content)>maximum:raise ValueError('JSON limit exceeded')
    return json.loads(content)

class DockerConnection(http.client.HTTPConnection):
    def __init__(self,socket_path):
        super().__init__('localhost',timeout=5)
        self.socket_path=socket_path
    def connect(self):
        self.sock=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.socket_path)

class DockerReader:
    def __init__(self,socket_path='/var/run/docker.sock'):
        self.socket_path=socket_path
    def inspect(self,name):
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}',name):
            raise ValueError('Invalid monitored container name')
        connection=DockerConnection(self.socket_path)
        try:
            # This client has no create, exec, restart, or arbitrary request API.
            connection.request('GET','/containers/'+name+'/json')
            response=connection.getresponse()
            content=response.read(MAX_JSON+1)
            if response.status!=200 or len(content)>MAX_JSON:
                raise RuntimeError('Container inspection unavailable')
            data=json.loads(content)
            state=data['State']
            # Docker inspect includes sensitive Env and health logs. Never retain them.
            return {'running':bool(state['Running']),
                'health':state.get('Health',{}).get('Status','not_configured'),
                'oom_killed':bool(state.get('OOMKilled',False)),
                'restart_count':int(data.get('RestartCount',0))}
        finally:connection.close()

class Settings:
    def __init__(self,environment):
        self.interval=positive(environment,'MONITOR_INTERVAL_SECONDS',60)
        if self.interval>3600:raise ValueError('Monitor interval too long')
        self.minimum_free=positive(environment,'MONITOR_MIN_FREE_GIB',8)*1024**3
        self.backup_age=positive(environment,'MONITOR_BACKUP_MAX_AGE_HOURS',26)*3600
        self.maintenance_max=positive(environment,'MONITOR_MAINTENANCE_MAX_SECONDS',7200)
        self.waiting_max=positive(environment,'MONITOR_QUEUE_MAX_WAIT_SECONDS',21600)
        self.running_max=positive(environment,'MONITOR_RUNNING_MAX_SECONDS',14400)
        self.backups=Path(environment.get('MONITOR_BACKUP_PATH','/backups'))
        self.database=Path(environment.get('MONITOR_DB_PATH','/review/reviews.sqlite3'))
        self.state=Path(environment.get('MONITOR_STATE_PATH','/state'))
        self.containers={role:environment.get(key,default) for role,key,default in [
            ('app','NEXTCLOUD_CONTAINER','nextcloud-app'),('db','DATABASE_CONTAINER','nextcloud-db'),
            ('redis','REDIS_CONTAINER','nextcloud-redis'),('cron','CRON_CONTAINER','nextcloud-cron'),
            ('bot','BOT_CONTAINER','nextcloud-tgbot'),('moderator','MODERATOR_CONTAINER','nextcloud-moderator'),
            ('telegram','TELEGRAM_API_CONTAINER','nextcloud-telegram-bot-api'),
            ('backup','BACKUP_CONTAINER','meeting-backup-backup-1')]}
        if any(not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}',name) for name in self.containers.values()):
            raise ValueError('Invalid monitored container name')
        if len(set(self.containers.values()))!=len(self.containers):raise ValueError('Duplicate monitored services')

def timestamp(value):
    return datetime.strptime(value,'%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc).timestamp()

def queue_metrics(path,now):
    if not path.is_file() or path.is_symlink():raise ValueError('Queue database unavailable')
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        counts=dict(db.execute('SELECT state,count(*) FROM media_jobs GROUP BY state'))
        oldest_waiting=db.execute("SELECT min(created_at) FROM media_jobs WHERE state='queued'").fetchone()[0]
        oldest_running=db.execute("SELECT min(updated_at) FROM media_jobs WHERE state='running'").fetchone()[0]
        receipts=dict(db.execute('SELECT phase,count(*) FROM telegram_receipts GROUP BY phase'))
    def age(value):
        if value is None:return None
        if not isinstance(value,(int,float)) or not math.isfinite(value) or value>now+60:
            raise ValueError('Queue timestamp invalid')
        return max(0,int(now-value))
    return {'states':counts,'oldest_waiting_seconds':age(oldest_waiting),
            'oldest_running_seconds':age(oldest_running),'receipt_states':receipts}

def collect(settings,reader,now=None):
    now=time.time() if now is None else now
    alerts=[];services={}
    def alert(code,role=None):
        value={'code':code}
        if role is not None:value['service']=role
        alerts.append(value)
    for role,name in settings.containers.items():
        try:services[role]=reader.inspect(name)
        except Exception:services[role]={'inspection_available':False};alert('service_inspection_unavailable',role)
    maintenance=False
    journal=settings.backups/'active.json'
    if journal.exists():
        try:
            value=read_json(journal,65536)
            age=now-timestamp(value['created_utc'])
            expected={role:settings.containers[role] for role in ['app','db','cron','bot','telegram']}
            valid_names=value['names']==expected
            maintenance=(valid_names and 0<=age<=settings.maintenance_max
                and services.get('backup',{}).get('running',False))
            if not maintenance:alert('maintenance_requires_attention')
        except Exception:alert('maintenance_metadata_unreadable')
    for role,state in services.items():
        if 'running' not in state:continue
        expected_stop=maintenance and role in {'app','cron','bot','telegram'}
        if not state['running'] and not expected_stop:alert('service_stopped',role)
        if state['running'] and state['health'] not in {'healthy','not_configured'} and not expected_stop:
            alert('service_unhealthy',role)
        if state['oom_killed']:alert('service_oom',role)
    backup={}
    try:
        metadata=read_json(settings.backups/'latest.json',65536)
        age=now-timestamp(metadata['created_utc'])
        backup={'age_seconds':max(0,int(age)),'encrypted':metadata['encrypted'] is True,
                'services_restored':metadata['services_restored'] is True}
        if age< -60:alert('backup_clock_invalid')
        if age>settings.backup_age:alert('backup_stale')
        if not backup['encrypted'] or not backup['services_restored']:alert('backup_incomplete')
    except Exception:alert('backup_metadata_unavailable')
    disk={}
    try:
        usage=shutil.disk_usage(settings.backups)
        disk={'free_bytes':usage.free,'total_bytes':usage.total,'minimum_free_bytes':settings.minimum_free}
        if usage.free<settings.minimum_free:alert('disk_low')
    except Exception:alert('disk_measurement_unavailable')
    queue={}
    try:
        queue=queue_metrics(settings.database,now)
        if not maintenance:
            if (queue['oldest_waiting_seconds'] or 0)>settings.waiting_max:alert('queue_waiting_too_long')
            if (queue['oldest_running_seconds'] or 0)>settings.running_max:alert('queue_running_too_long')
        # Invalid uploads and actions awaiting owner review are normal states.
    except Exception:alert('queue_metrics_unavailable')
    return {'checked_unix':now,'ok':not alerts,'alerts':alerts,'services':services,
        'backup':backup,'disk':disk,'queue':queue,'maintenance_expected':maintenance,
        'tls_checked':False,'notification_recipient_configured':False}

def save(settings,result):
    settings.state.mkdir(mode=0o700,parents=True,exist_ok=True)
    path=settings.state/'status.json'
    with tempfile.NamedTemporaryFile(mode='w',dir=settings.state,prefix='.status-',delete=False) as stream:
        temporary=Path(stream.name)
        json.dump(result,stream,indent=2)
    try:temporary.replace(path)
    finally:temporary.unlink(missing_ok=True)

def health(settings,now=None):
    now=time.time() if now is None else now
    data=read_json(settings.state/'status.json',65536)
    age=now-float(data['checked_unix'])
    return math.isfinite(age) and 0<=age<=settings.interval*2+15 and data['ok'] is True

def shutdown(signum,frame):
    global STOP
    STOP=True

def main():
    os.umask(0o077)
    settings=Settings(os.environ)
    mode=sys.argv[1] if len(sys.argv)>1 else 'serve'
    if mode=='health':raise SystemExit(0 if health(settings) else 1)
    if mode not in {'serve','once'}:raise ValueError('Unsupported monitoring mode')
    signal.signal(signal.SIGTERM,shutdown);signal.signal(signal.SIGINT,shutdown)
    reader=DockerReader();previous=None
    while not STOP:
        result=collect(settings,reader);save(settings,result)
        signature=json.dumps(result['alerts'],sort_keys=True)
        if signature!=previous:
            print(json.dumps({'monitor_ok':result['ok'],'alerts':result['alerts']}),flush=True)
            previous=signature
        if mode=='once':return
        until=time.monotonic()+settings.interval
        while not STOP and time.monotonic()<until:time.sleep(min(1,max(0,until-time.monotonic())))

if __name__=='__main__':main()
