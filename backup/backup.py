"""Docker-only, consistent encrypted backups. No user data in logs."""
import argparse
from datetime import datetime, timezone
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import signal
import shutil
import sqlite3
import subprocess
import sys
import time
import runtime_images

ROOT=Path(os.environ.get('BACKUP_ROOT','/root/nextcloud'))
OUT=Path('/out')
PAYLOAD=Path('/payload')
METADATA=Path('/metadata')
PROJECT=Path('/project')
SHUTDOWN_REQUESTED=False
class BackupShutdown(BaseException):
    """Stop control flow that subprocess/select cannot mistake for an OS retry."""

def request_shutdown(signum,frame):
    global SHUTDOWN_REQUESTED
    SHUTDOWN_REQUESTED=True
    raise BackupShutdown('Backup termination requested')

NAMES={key:os.environ.get(env,default) for key,env,default in [
    ('app','NEXTCLOUD_CONTAINER','nextcloud-app'),('db','DATABASE_CONTAINER','nextcloud-db'),
    ('cron','CRON_CONTAINER','nextcloud-cron'),('bot','BOT_CONTAINER','nextcloud-tgbot'),
    ('telegram','TELEGRAM_API_CONTAINER','nextcloud-telegram-bot-api')]}

def command(args, timeout=60, **kwargs):
    result=subprocess.run(args,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=timeout,**kwargs)
    if result.returncode: raise RuntimeError('Command failed: '+args[0])
    return result.stdout

def inspect():
    raw=json.loads(command(['docker','inspect',*NAMES.values()]))
    return {key:next(item for item in raw if item['Name']=='/'+name) for key,name in NAMES.items()}

def save_json(path,value):
    temporary=path.with_suffix(path.suffix+'.new')
    temporary.write_text(json.dumps(value,ensure_ascii=False,indent=2))
    os.replace(temporary,path)

def status():
    return json.loads(command(['docker','exec','-u','www-data',NAMES['app'],'php','occ','status','--output=json']))

def wait_health(key,timeout=240):
    until=time.monotonic()+timeout
    while time.monotonic()<until:
        item=json.loads(command(['docker','inspect',NAMES[key]]))[0]
        state=item['State']
        if state['Status']=='running' and state.get('Health',{}).get('Status','healthy')=='healthy': return
        if state['Status'] in {'exited','dead'}: raise RuntimeError('Container stopped: '+key)
        time.sleep(3)
    raise RuntimeError('Readiness timeout: '+key)

def volume(item,destination):
    match=[m for m in item['Mounts'] if m['Destination']==destination]
    if len(match)!=1 or match[0]['Type']!='volume': raise RuntimeError('Unsupported state mount')
    name=match[0]['Name']
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*',name): raise RuntimeError('Invalid volume name')
    return name

def identity_key_relative(item):
    """Old images have no vault; new images must keep its key in the backed-up volume."""
    if not any(m['Destination']=='/identity-secrets' for m in item['Mounts']):
        return None
    environment=dict(value.split('=',1) for value in item.get('Config',{}).get('Env',[]) if '=' in value)
    path=PurePosixPath(environment.get('IDENTITY_KEY_FILE') or '/identity-secrets/vault.key')
    if not path.is_absolute() or '..' in path.parts or path.parent!=PurePosixPath('/identity-secrets'):
        raise RuntimeError('Identity key is outside the supported backup volume')
    return 'identity_secrets/'+path.name

def configured_recipient():
    recipient=os.environ.get('BACKUP_AGE_RECIPIENT','').strip()
    if not recipient: recipient=(PROJECT/'backup/recipient.txt').read_text().strip()
    if not re.fullmatch(r'age1[0-9a-z]{58}',recipient): raise RuntimeError('Invalid age recipient')
    # Validate the bech32 checksum/key before entering maintenance, not just shape.
    command(['age','--recipient',recipient],input=b'',timeout=10)
    return recipient

def preflight():
    if not ROOT.is_absolute() or ROOT==Path('/') or not (PROJECT/'docker-compose.yml').is_file():
        raise RuntimeError('Invalid project')
    current=inspect()
    for key,item in current.items():
        if item['State']['Status']!='running': raise RuntimeError('Service is not running: '+key)
    for key in ['app','db','bot']:
        if current[key]['State'].get('Health',{}).get('Status')!='healthy': raise RuntimeError('Service is not healthy: '+key)
    nc=status()
    if not nc['installed'] or nc['maintenance'] or nc['needsDbUpgrade']: raise RuntimeError('Nextcloud is not ready')
    idle='''import os,sqlite3
db=sqlite3.connect('file:'+os.environ.get('REVIEW_DB_PATH','/state/reviews.sqlite3')+'?mode=ro',uri=True)
queries=['SELECT count(*) FROM media_jobs WHERE state IN ("queued","running")','SELECT count(*) FROM materials WHERE generation_state="generating"','SELECT count(*) FROM items WHERE status="publishing"','SELECT count(*) FROM object_actions WHERE phase="running"']
tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
if 'material_checks' in tables: queries.append("SELECT count(*) FROM material_checks WHERE state IN ('queued','running')")
if 'identity_flows' in tables: queries.append("SELECT count(*) FROM identity_flows WHERE state IN ('polling','verifying')")
assert all(db.execute(q).fetchone()[0]==0 for q in queries)
print('IDLE')'''
    if command(['docker','exec',NAMES['bot'],'python','-c',idle]).strip()!=b'IDLE': raise RuntimeError('Work is active')
    volumes={key:volume(current[key],dest) for key,dest in [('app','/var/www/html'),('bot','/state'),('telegram','/var/lib/telegram-bot-api')]}
    if identity_key_relative(current['bot']):
        volumes['identity']=volume(current['bot'],'/identity-secrets')
    minimum=int(os.environ.get('BACKUP_MIN_FREE_GIB','8'))*1024**3
    if shutil.disk_usage(OUT).free<minimum: raise RuntimeError('Insufficient backup disk space')
    recipient=configured_recipient()
    return current,volumes,nc,recipient

def portable_images(images,recipient):
    roles=dict(images)
    extras={'redis':os.environ.get('REDIS_CONTAINER','nextcloud-redis'),
            'moderator':os.environ.get('MODERATOR_CONTAINER','nextcloud-moderator')}
    inspected=json.loads(command(['docker','inspect',*extras.values()]))
    for role,name in extras.items():
        item=next(c for c in inspected if c['Name']=='/'+name)
        if item['State']['Status']!='running':raise RuntimeError('Runtime image source is stopped: '+role)
        roles[role]=item['Image']
    helper=os.environ.get('BACKUP_HELPER_IMAGE','meeting-backup:local')
    roles['backup']=json.loads(command(['docker','image','inspect',helper]))[0]['Id']
    minimum=int(os.environ.get('BACKUP_MIN_FREE_GIB','8'))*1024**3
    return runtime_images.ensure_images(roles,recipient,OUT,minimum)

def snapshot_files():
    """Runs in an isolated helper with read-only state mounts."""
    metadata=METADATA
    manifest=json.loads((metadata/'manifest.json').read_text())
    files={}
    for folder in ['nextcloud','review_state','telegram_api','project','identity_secrets']:
        base=PAYLOAD/folder
        for p in sorted(base.rglob('*')):
            rel=p.relative_to(base)
            if folder=='project' and any(part in {'backups','.git','__pycache__','.deploy-lock'} or part.startswith('.deploy-work.') for part in rel.parts): continue
            if not p.is_file() or p.is_symlink(): continue
            digest=hashlib.sha256()
            with p.open('rb') as stream:
                for chunk in iter(lambda:stream.read(1024*1024),b''): digest.update(chunk)
            files[folder+'/'+str(rel)]={'sha256':digest.hexdigest(),'bytes':p.stat().st_size}
    db=sqlite3.connect('file:'+str(PAYLOAD/'review_state/reviews.sqlite3')+'?mode=ro',uri=True)
    if db.execute('PRAGMA integrity_check').fetchone()[0]!='ok' or db.execute('PRAGMA foreign_key_check').fetchall():
        raise RuntimeError('SQLite integrity failed')
    tables=[r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    encrypted=(('identities' in tables and db.execute('SELECT 1 FROM identities WHERE secret IS NOT NULL LIMIT 1').fetchone())
               or ('identity_flows' in tables and db.execute('SELECT 1 FROM identity_flows WHERE poll_secret IS NOT NULL OR credential_secret IS NOT NULL LIMIT 1').fetchone()))
    key=manifest.get('identity_key_relative')
    if (encrypted and not key) or (key and key not in files):
        raise RuntimeError('Encrypted identity state has no backed-up vault key')
    manifest['sqlite_rows']={t:db.execute('SELECT count(*) FROM "'+t.replace('"','""')+'"').fetchone()[0] for t in tables}
    manifest['files']=files
    manifest['sqlite_integrity']=True
    save_json(metadata/'manifest.json',manifest)
    print(json.dumps({'files':len(files),'sqlite_integrity':True}))

def sql_counts():
    program='''export MYSQL_PWD="$MARIADB_PASSWORD"; exec mariadb --batch --skip-column-names --user="$MARIADB_USER" "$MARIADB_DATABASE"'''
    tables=command(['docker','exec','-i',NAMES['db'],'sh','-c',program],input=b'SHOW TABLES;\n').decode().splitlines()
    if not tables or any(not re.fullmatch(r'[A-Za-z0-9_]+',t) for t in tables): raise RuntimeError('Invalid database tables')
    query='\n'.join("SELECT '"+t+"', COUNT(*) FROM `"+t+'`;' for t in tables)
    raw=command(['docker','exec','-i',NAMES['db'],'sh','-c',program],input=query.encode())
    return {line.split('\t')[0]:int(line.split('\t')[1]) for line in raw.decode().splitlines()}

@contextmanager
def uninterrupted_recovery():
    previous=signal.getsignal(signal.SIGTERM)
    def defer(signum,frame):
        global SHUTDOWN_REQUESTED
        SHUTDOWN_REQUESTED=True
    signal.signal(signal.SIGTERM,defer)
    try: yield
    finally: signal.signal(signal.SIGTERM,previous)

def restore_services(stopped,maintenance_attempted):
    with uninterrupted_recovery():
        _restore_services(stopped,maintenance_attempted)

def _restore_services(stopped,maintenance_attempted):
    errors=[]
    if 'app' in stopped:
        try:
            command(['docker','start',NAMES['app']]); wait_health('app')
        except Exception as error: errors.append(type(error).__name__)
    if maintenance_attempted:
        try: command(['docker','exec','-u','www-data',NAMES['app'],'php','occ','maintenance:mode','--off'])
        except Exception as error: errors.append(type(error).__name__)
    for key in ['cron','telegram','bot']:
        if key in stopped:
            try:
                command(['docker','start',NAMES[key]])
                if key=='bot': wait_health(key)
            except Exception as error: errors.append(type(error).__name__)
    if errors: raise RuntimeError('Service recovery requires attention')

def recover_active():
    journal=OUT/'active.json'
    if not journal.exists(): return
    interrupted=json.loads(journal.read_text())
    if interrupted['names']!=NAMES: raise RuntimeError('Recovery configuration changed')
    current=inspect()
    if {key:item['Image'] for key,item in current.items()}!=interrupted['images']:
        raise RuntimeError('Recovery images changed; manual inspection required')
    if not set(interrupted['stopped'])<=set(NAMES): raise RuntimeError('Invalid recovery journal')
    restore_services(interrupted['stopped'],interrupted['maintenance_attempted'])
    if status()['maintenance']: raise RuntimeError('Maintenance recovery failed')
    journal.unlink()
    print('Interrupted maintenance recovered',flush=True)

def run_backup():
    OUT.mkdir(mode=0o700,exist_ok=True)
    with (OUT/'.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        recover_active()
        current,volumes,nc,recipient=preflight()
        images={key:item['Image'] for key,item in current.items()}
        references=portable_images(images,recipient)
        # Image export can take minutes. Check readiness again before downtime.
        refreshed,new_volumes,new_nc,new_recipient=preflight()
        if ({key:item['Image'] for key,item in refreshed.items()}!=images
                or new_volumes!=volumes or new_recipient!=recipient or new_nc['versionstring']!=nc['versionstring']):
            raise RuntimeError('Runtime changed during image export')
        stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        staging=OUT/(stamp+'.metadata')
        staging.mkdir(mode=0o700,exist_ok=False)
        host_staging=ROOT/'backups/system'/staging.name
        image=os.environ.get('BACKUP_HELPER_IMAGE','meeting-backup:local')
        base=['docker','run','--rm','--network','none','--memory','512m','--cpus','1',
              '--mount','type=volume,src='+volumes['app']+',dst=/payload/nextcloud,readonly',
              '--mount','type=volume,src='+volumes['bot']+',dst=/payload/review_state,readonly',
              '--mount','type=volume,src='+volumes['telegram']+',dst=/payload/telegram_api,readonly',
              '--mount','type=bind,src='+str(ROOT)+',dst=/payload/project,readonly',
              '--mount','type=bind,src='+str(host_staging)+',dst=/metadata']
        if 'identity' in volumes:
            base+=['--mount','type=volume,src='+volumes['identity']+',dst=/payload/identity_secrets,readonly']
        stopped=[]
        maintenance_attempted=False
        started=time.monotonic()
        result=None
        journal=OUT/'active.json'
        recovery={'names':NAMES,'images':images,'stopped':stopped,'maintenance_attempted':False,'created_utc':stamp}
        save_json(journal,recovery)
        try:
            for key in ['bot','cron','telegram']:
                stopped.append(key)
                save_json(journal,recovery)
                command(['docker','stop','--time','60',NAMES[key]],timeout=90)
            maintenance_attempted=True
            recovery['maintenance_attempted']=True
            save_json(journal,recovery)
            command(['docker','exec','-u','www-data',NAMES['app'],'php','occ','maintenance:mode','--on'])
            stopped.append('app')
            save_json(journal,recovery)
            command(['docker','stop','--time','30',NAMES['app']],timeout=45)
            manifest={'created_utc':stamp,'images':images,'nextcloud_version':nc['versionstring'],
                'runtime_images':references,
                'mysql_rows':sql_counts(),'source_volumes':volumes,
                'excluded':['Redis disposable cache','ASR and Qwen public model weights'],
                'encryption':'age v1.3.2 X25519 recipient; authenticated streaming encryption'}
            if 'identity' in volumes:
                manifest['identity_key_relative']=identity_key_relative(current['bot'])
            save_json(staging/'manifest.json',manifest)
            dump='''export MYSQL_PWD="$MARIADB_PASSWORD"; exec mariadb-dump --single-transaction --quick --default-character-set=utf8mb4 --user="$MARIADB_USER" "$MARIADB_DATABASE"'''
            with (staging/'nextcloud.sql').open('xb') as output:
                dumped=subprocess.run(['docker','exec',NAMES['db'],'sh','-c',dump],stdout=output,stderr=subprocess.PIPE,timeout=180)
                if dumped.returncode: raise RuntimeError('Database dump failed')
            if (staging/'nextcloud.sql').stat().st_size<100: raise RuntimeError('Empty database dump')
            command(base+[image,'snapshot-files'],timeout=300)
            manifest=json.loads((staging/'manifest.json').read_text())
            partial=OUT/(stamp+'.tar.gz.age.partial')
            final=OUT/(stamp+'.tar.gz.age')
            with partial.open('xb') as output:
                tar=subprocess.Popen(base+['--entrypoint','tar',image,'--numeric-owner','--acls','--xattrs',
                    '--exclude=project/backups','--exclude=project/.git','--exclude=project/**/__pycache__',
                    '--exclude=project/.deploy-lock','--exclude=project/.deploy-work.*',
                    '-czf','-','-C','/payload','nextcloud','review_state','telegram_api','project',
                    *(['identity_secrets'] if 'identity' in volumes else []),'-C','/','metadata'],
                    stdout=subprocess.PIPE,stderr=subprocess.PIPE)
                encrypt=subprocess.Popen(['age','--recipient',recipient],stdin=tar.stdout,stdout=output,stderr=subprocess.PIPE)
                tar.stdout.close()
                try:
                    encrypt.communicate(timeout=600)
                    tar.communicate(timeout=30)
                    if encrypt.returncode or tar.returncode: raise RuntimeError('Archive encryption failed')
                except BaseException:
                    encrypt.kill(); tar.kill()
                    encrypt.wait(); tar.wait()
                    raise
                output.flush(); os.fsync(output.fileno())
            os.replace(partial,final)
            digest=hashlib.sha256()
            with final.open('rb') as stream:
                for chunk in iter(lambda:stream.read(1024*1024),b''): digest.update(chunk)
            result={'created_utc':stamp,'archive':final.name,'bytes':final.stat().st_size,'sha256':digest.hexdigest(),
                'files':len(manifest['files']),'mysql_tables':len(manifest['mysql_rows']),
                'sqlite_integrity':True,'encrypted':True,'external_copy':False,'restore_verified':False,
                'backup_seconds':round(time.monotonic()-started,2),'images':images,'runtime_images':references}
            save_json(OUT/(stamp+'.json'),result)
        finally:
            # Preserve the original images and every data volume. Always undo our maintenance window.
            restore_services(stopped,maintenance_attempted)
            journal.unlink()
            for name in ['nextcloud.sql','manifest.json']:
                target=staging/name
                if target.is_file() and target.parent.resolve()==staging.resolve(): target.unlink()
            if not list(staging.iterdir()): staging.rmdir()
        after=inspect()
        if {key:item['Image'] for key,item in after.items()}!=images or status()['maintenance']:
            raise RuntimeError('Runtime did not return to its previous state')
        result['services_restored']=True
        save_json(OUT/(stamp+'.json'),result)
        save_json(OUT/'latest.json',result)
        print(json.dumps(result))
        return result

def schedule():
    interval=max(1,int(os.environ.get('BACKUP_INTERVAL_HOURS','24')))*3600
    while True:
        if SHUTDOWN_REQUESTED: raise BackupShutdown('Backup shutdown requested')
        if (OUT/'active.json').exists():
            try:
                with (OUT/'.lock').open('a') as lock:
                    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                    recover_active()
            except BackupShutdown: raise
            except Exception as error:
                if SHUTDOWN_REQUESTED: raise
                print('Maintenance recovery deferred: '+type(error).__name__,flush=True)
                time.sleep(300)
                continue
        if SHUTDOWN_REQUESTED: raise BackupShutdown('Backup shutdown requested')
        latest=OUT/'latest.json'
        last=json.loads(latest.read_text()) if latest.is_file() else None
        due=not last or time.time()-datetime.strptime(last['created_utc'],'%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc).timestamp()>=interval
        if due:
            try: run_backup()
            except BackupShutdown: raise
            except Exception as error:
                save_json(OUT/'last-error.json',{'utc':datetime.now(timezone.utc).isoformat(),'type':type(error).__name__})
                print('Backup deferred: '+type(error).__name__,flush=True)
        if SHUTDOWN_REQUESTED: raise BackupShutdown('Backup shutdown requested')
        time.sleep(300)

def health():
    latest=json.loads((OUT/'latest.json').read_text())
    age=time.time()-datetime.strptime(latest['created_utc'],'%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc).timestamp()
    assert age<=max(1,int(os.environ.get('BACKUP_INTERVAL_HOURS','24')))*3600+7200
    assert latest['services_restored'] and latest['encrypted']
    assert (OUT/latest['archive']).stat().st_size==latest['bytes']

if __name__=='__main__':
    os.umask(0o077)
    parser=argparse.ArgumentParser()
    parser.add_argument('mode',choices=['preflight','run','snapshot-files','schedule','health','image-export'])
    parser.add_argument('--snapshot',help='Existing metadata filename in /out; no path components')
    args=parser.parse_args()
    try:
        if args.mode in {'run','schedule','image-export'}:
            signal.signal(signal.SIGTERM,request_shutdown)
        if args.mode=='preflight': preflight(); print('Preflight passed')
        elif args.mode=='run': run_backup()
        elif args.mode=='snapshot-files': snapshot_files()
        elif args.mode=='schedule': schedule()
        elif args.mode=='image-export':
            if not args.snapshot or not re.fullmatch(r'[0-9]{8}T[0-9]{6}Z\.json',args.snapshot):
                raise RuntimeError('Invalid snapshot metadata filename')
            with (OUT/'.lock').open('a') as lock:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                saved=json.loads((OUT/args.snapshot).read_text())
                refs=portable_images(saved['images'],configured_recipient())
                sidecar={'snapshot_sha256':saved['sha256'],'snapshot_archive':saved['archive'],'runtime_images':refs}
                destination=OUT/(args.snapshot.removesuffix('.json')+'.runtime-images.json')
                if destination.exists():
                    if json.loads(destination.read_text())!=sidecar:raise RuntimeError('Existing runtime sidecar differs')
                else:save_json(destination,sidecar)
                print(json.dumps({'runtime_images':len(set(ref['image'] for ref in refs.values())),
                    'sidecar':destination.name,'snapshot_unchanged':True}))
        else: health()
    except BackupShutdown:
        # run_backup's finally has restored services before we leave the daemon.
        sys.exit(0)
    except Exception as error:
        print('Backup failed: '+type(error).__name__,file=sys.stderr)
        sys.exit(1)
