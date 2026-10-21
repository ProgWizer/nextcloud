"""Authenticate and restore only into a new private directory and internal Docker network."""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import time
import traceback
import runtime_images

TARGET=Path('/restore')
HOST=Path(os.environ['RESTORE_HOST_DIRECTORY'])
ARCHIVE=Path('/archive/backup.age')
PREFIX='transcriber-restore-'+time.strftime('%Y%m%d%H%M%S',time.gmtime())

def command(args,timeout=60,input=None):
    result=subprocess.run(args,capture_output=True,timeout=timeout,input=input)
    if result.returncode: raise RuntimeError('Restore command failed: '+args[0])
    return result.stdout

def wait(name,timeout=240):
    until=time.monotonic()+timeout
    while time.monotonic()<until:
        current=json.loads(command(['docker','inspect',name]))[0]['State']
        if current['Status']=='running' and current.get('Health',{}).get('Status','healthy')=='healthy': return
        if current['Status'] in {'exited','dead'}: raise RuntimeError('Restore container stopped')
        time.sleep(3)
    raise RuntimeError('Restore container readiness timeout')

def run():
    assert HOST.is_absolute() and HOST.parent.name=='backups' and HOST.name.startswith('restore-check-')
    started=time.monotonic()
    expected=os.environ.get('RESTORE_ARCHIVE_SHA256','')
    assert re.fullmatch(r'[0-9a-f]{64}',expected),'A trusted archive SHA256 is required'
    archive_hash=runtime_images.digest(ARCHIVE)
    assert archive_hash==expected,'Encrypted archive does not match the trusted checksum'
    checkpoint=TARGET/'authenticated.json'
    if not checkpoint.exists():
        assert not list(TARGET.iterdir()),'Restore destination must be empty'
        plaintext=TARGET/'authenticated.tar.gz'
        with plaintext.open('xb') as output:
            result=subprocess.run(['age','-d','-i','/run/identity',str(ARCHIVE)],stdout=output,stderr=subprocess.PIPE,timeout=600)
            if result.returncode: raise RuntimeError('Archive authentication failed')
        command(['tar','--numeric-owner','--same-owner','-xzf',str(plaintext),'-C',str(TARGET)],timeout=300)
        plaintext.unlink()
    else:
        digest=hashlib.sha256()
        with ARCHIVE.open('rb') as stream:
            for chunk in iter(lambda:stream.read(1024*1024),b''): digest.update(chunk)
        assert json.loads(checkpoint.read_text())['archive_sha256']==digest.hexdigest()
    manifest=json.loads((TARGET/'metadata/manifest.json').read_text())
    references=manifest.get('runtime_images')
    if not references:
        sidecar=json.loads(Path('/archive/runtime-images.json').read_text())
        assert sidecar['snapshot_sha256']==archive_hash,'Runtime sidecar belongs to another snapshot'
        references=sidecar['runtime_images']
    assert all(references[role]['image']==image for role,image in manifest['images'].items())
    runtime=runtime_images.load_images(references,Path('/runtime-images'),Path('/run/identity'),TARGET)
    for relative,expected in (manifest['files'].items() if not checkpoint.exists() else []):
        rel=Path(relative)
        assert not rel.is_absolute() and '..' not in rel.parts
        path=TARGET/rel
        assert path.is_file() and not path.is_symlink()
        digest=hashlib.sha256()
        with path.open('rb') as stream:
            for chunk in iter(lambda:stream.read(1024*1024),b''): digest.update(chunk)
        assert path.stat().st_size==expected['bytes'] and digest.hexdigest()==expected['sha256'],'Restored file mismatch'
    db=sqlite3.connect('file:'+str(TARGET/'review_state/reviews.sqlite3')+'?mode=ro',uri=True)
    assert db.execute('PRAGMA integrity_check').fetchone()[0]=='ok'
    assert not db.execute('PRAGMA foreign_key_check').fetchall()
    sqlite_rows={table:db.execute('SELECT count(*) FROM "'+table.replace('"','""')+'"').fetchone()[0]
        for table in manifest['sqlite_rows']}
    assert sqlite_rows==manifest['sqlite_rows'],'SQLite history mismatch'
    # Validate the key against every restored ciphertext in the exact bot image,
    # offline, without Telegram polling or any Nextcloud/API request.
    vault_verified=False
    key=manifest.get('identity_key_relative')
    encrypted=(('identities' in sqlite_rows and db.execute('SELECT 1 FROM identities WHERE secret IS NOT NULL LIMIT 1').fetchone())
               or ('identity_flows' in sqlite_rows and db.execute('SELECT 1 FROM identity_flows WHERE poll_secret IS NOT NULL OR credential_secret IS NOT NULL LIMIT 1').fetchone()))
    if encrypted and not key:
        raise RuntimeError('Restored identity state is missing its vault key')
    if key:
        rel=Path(key)
        assert rel.parent==Path('identity_secrets') and rel.name not in ('.','..') and key in manifest['files']
        command(['docker','run','--rm','--network','none',
                 '--mount','type=bind,src='+str(HOST/'review_state')+',dst=/state',
                 '--mount','type=bind,src='+str(HOST/'identity_secrets')+',dst=/identity-secrets,readonly',
                 '-e','REVIEW_DB_PATH=/state/reviews.sqlite3',
                 '-e','IDENTITY_KEY_FILE=/identity-secrets/'+rel.name,
                 '--entrypoint','python',manifest['images']['bot'],'-c',
                 'import identity; identity.verify_vault()'])
        vault_verified=True
    if not checkpoint.exists():
        digest=hashlib.sha256()
        with ARCHIVE.open('rb') as stream:
            for chunk in iter(lambda:stream.read(1024*1024),b''): digest.update(chunk)
        checkpoint.write_text(json.dumps({'archive_sha256':digest.hexdigest(),'files_verified':len(manifest['files']),
            'metadata_sha256':hashlib.sha256((TARGET/'metadata/manifest.json').read_bytes()).hexdigest()}))
    assert json.loads(checkpoint.read_text())['metadata_sha256']==hashlib.sha256((TARGET/'metadata/manifest.json').read_bytes()).hexdigest()
    config_code='require "/var/www/html/config/config.php"; echo json_encode(array_intersect_key($CONFIG,array_flip(["dbname","dbuser","dbpassword","dbhost"])));'
    credentials=json.loads(command(['docker','run','--rm','--network','none',
        '--mount','type=bind,src='+str(HOST/'nextcloud')+',dst=/var/www/html,readonly',
        '--entrypoint','php',manifest['images']['app'],'-r',config_code]))
    for key in ['dbname','dbuser','dbpassword']:
        assert isinstance(credentials[key],str) and '\n' not in credentials[key] and '\r' not in credentials[key]
    assert credentials['dbhost']=='db','Restore requires the configured internal db alias'
    env_db=TARGET/'restore-db.env'
    env_db.write_text('MARIADB_ROOT_PASSWORD='+secrets.token_urlsafe(40)+'\nMARIADB_DATABASE='+credentials['dbname']+
        '\nMARIADB_USER='+credentials['dbuser']+'\nMARIADB_PASSWORD='+credentials['dbpassword']+'\n')
    env_app=TARGET/'restore-app.env'
    env_app.write_text('MYSQL_HOST=db\nMYSQL_DATABASE='+credentials['dbname']+'\nMYSQL_USER='+credentials['dbuser']+
        '\nMYSQL_PASSWORD='+credentials['dbpassword']+'\nREDIS_HOST=redis\n')
    env_db.chmod(0o600); env_app.chmod(0o600)
    network=PREFIX+'-network'
    names={key:PREFIX+'-'+key for key in ['db','redis','app']}
    created=[]
    network_created=False
    try:
        command(['docker','network','create','--internal',network]); network_created=True
        for folder in ['database','redis']:
            (TARGET/folder).mkdir(mode=0o700,exist_ok=True)
        command(['docker','run','-d','--name',names['db'],'--label','meeting.restore-check='+PREFIX,
            '--network',network,'--network-alias','db','--memory','1g','--cpus','1',
            '--env-file',str(TARGET/'restore-db.env'),
            '--mount','type=bind,src='+str(HOST/'database')+',dst=/var/lib/mysql',
            '--health-cmd','healthcheck.sh --connect --innodb_initialized','--health-interval','3s','--health-retries','60',
            manifest['images']['db']]); created.append('db'); wait(names['db'])
        import_sql='export MYSQL_PWD="$MARIADB_PASSWORD"; exec mariadb --user="$MARIADB_USER" "$MARIADB_DATABASE"'
        if not (TARGET/'database-imported.json').exists():
            with (TARGET/'metadata/nextcloud.sql').open('rb') as sql:
                result=subprocess.run(['docker','exec','-i',names['db'],'sh','-c',import_sql],stdin=sql,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=180)
                if result.returncode: raise RuntimeError('Database import failed')
            (TARGET/'database-imported.json').write_text(json.dumps({'mysql_rows_sha256':hashlib.sha256(json.dumps(manifest['mysql_rows'],sort_keys=True).encode()).hexdigest()}))
        tables=manifest['mysql_rows']
        assert all(re.fullmatch(r'[A-Za-z0-9_]+',t) for t in tables)
        query='\n'.join("SELECT '"+t+"',COUNT(*) FROM `"+t+'`;' for t in tables)
        counted=command(['docker','exec','-i',names['db'],'sh','-c',import_sql+' --batch --skip-column-names'],input=query.encode()).decode()
        mysql_rows={line.split('\t')[0]:int(line.split('\t')[1]) for line in counted.splitlines()}
        assert mysql_rows==tables,'Nextcloud database history mismatch'
        command(['docker','run','-d','--name',names['redis'],'--label','meeting.restore-check='+PREFIX,
            '--network',network,'--network-alias','redis','--memory','256m','--cpus','0.5',
            references['redis']['image']]); created.append('redis')
        command(['docker','run','-d','--name',names['app'],'--label','meeting.restore-check='+PREFIX,
            '--network',network,'--network-alias','app','--memory','2g','--cpus','1',
            '--env-file',str(TARGET/'restore-app.env'),
            '--mount','type=bind,src='+str(HOST/'nextcloud')+',dst=/var/www/html',
            '--health-cmd','curl -fsS http://127.0.0.1/status.php >/dev/null','--health-interval','5s','--health-retries','60',
            manifest['images']['app']]); created.append('app'); wait(names['app'])
        command(['docker','exec','-u','www-data',names['app'],'php','occ','maintenance:mode','--off'])
        status=json.loads(command(['docker','exec','-u','www-data',names['app'],'php','occ','status','--output=json']))
        assert status['installed'] and not status['maintenance'] and not status['needsDbUpgrade']
        assert status['versionstring']==manifest['nextcloud_version']
        command(['docker','exec','-u','www-data',names['app'],'php','occ','config:system:set','trusted_domains','1','--value=app'])
        check='''import base64,json,os
from urllib.request import Request,urlopen
from urllib.parse import quote
from urllib.error import HTTPError
try:
    url='http://app'; credentials=(os.environ['NEXTCLOUD_USER'],os.environ['NEXTCLOUD_PASSWORD'])
    with urlopen(url+'/status.php',timeout=30) as response: assert response.status==200
    token=base64.b64encode((credentials[0]+':'+credentials[1]).encode()).decode()
    request=Request(url+'/remote.php/dav/files/'+quote(credentials[0],safe='')+'/',method='PROPFIND',headers={'Authorization':'Basic '+token,'Depth':'0'})
    with urlopen(request,timeout=30) as response: assert response.status==207
    print('AUTHENTICATED_WEBDAV')
except HTTPError as error:
    print(json.dumps({'phase':'webdav','status':error.code})); raise SystemExit(1)
except Exception as error:
    print(json.dumps({'phase':'webdav','type':type(error).__name__})); raise SystemExit(1)'''
        checked=subprocess.run(['docker','run','--rm','--network',network,
            '--env-file',str(TARGET/'project/tgbot/.env'),'--entrypoint','python',manifest['images']['bot'],'-c',check],capture_output=True,timeout=60)
        if checked.returncode:
            try:
                diagnostic=json.loads(checked.stdout)
                if set(diagnostic) in [{'phase','status'},{'phase','type'}]: print(json.dumps(diagnostic),file=sys.stderr)
            except (ValueError,TypeError): pass
            raise RuntimeError('Authenticated WebDAV check failed')
        assert checked.stdout.strip()==b'AUTHENTICATED_WEBDAV'
        for name in names.values():
            container=json.loads(command(['docker','inspect',name]))[0]
            assert not container['HostConfig']['PortBindings']
        result={'archive_authenticated':True,'all_restored_file_hashes_match':True,'files_verified':len(manifest['files']),
            'identity_vault_verified':vault_verified,
            'sqlite_integrity':True,'sqlite_history_preserved':True,'mysql_history_preserved':True,'mysql_tables':len(tables),
            'nextcloud_healthy':True,'authenticated_webdav':True,'published_ports':False,
            'production_volumes_mounted':False,'telegram_polling_started':False,'external_api_calls':0,
            'restore_seconds':round(time.monotonic()-started,2),'created_utc':manifest['created_utc']}
        result['runtime_images']=runtime
        (TARGET/'verification.json').write_text(json.dumps(result,indent=2))
        print(json.dumps(result))
    finally:
        for key in reversed(created):
            name=names[key]
            item=json.loads(command(['docker','inspect',name]))[0]
            assert item['Config']['Labels'].get('meeting.restore-check')==PREFIX
            command(['docker','rm','-f',name])
        if network_created: command(['docker','network','rm',network])

if __name__=='__main__':
    os.umask(0o077)
    try: run()
    except Exception as error:
        print('Restore check failed: '+type(error).__name__,file=sys.stderr)
        print(json.dumps({'frames':[{'function':f.name,'line':f.lineno} for f in traceback.extract_tb(error.__traceback__)]}),file=sys.stderr)
        sys.exit(1)
