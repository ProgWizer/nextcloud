"""Confirmed, journaled removal of trashed meeting content and its dedicated DAV folder."""
import asyncio
import hashlib
import json
from pathlib import Path
import secrets
import sqlite3
import time
from urllib.parse import quote
import xml.etree.ElementTree as ET

import identity
import meeting_trash
from meeting_purge_plan import dedicated_folder
import nextcloud_objects as nc
import web_commands as commands
import workflow_store as store

SUCCESS='Встреча и её файлы удалены. Страницы BookStack, задачи и отправленные сообщения сохранены.'


def initialize():
    with commands.connect() as db:
        db.execute('CREATE TABLE IF NOT EXISTS meeting_purge_plans(token TEXT PRIMARY KEY,material_id TEXT,actor TEXT,created INTEGER,state TEXT,value TEXT)')
        db.execute('CREATE TABLE IF NOT EXISTS web_meeting_purged(material_id TEXT PRIMARY KEY,created INTEGER,actor TEXT)')


def material(ident):
    with store._connect() as db:
        row=db.execute('SELECT * FROM materials WHERE id=?',(ident,)).fetchone()
        if not row:raise ValueError('Встреча не найдена.')
        return dict(row)


def validate(item):
    with store._connect() as db:
        meeting_trash.assert_idle(db,item['id'])
        others=[r[0] for r in db.execute('SELECT storage_folder FROM materials WHERE id!=?',(item['id'],))]
    return dedicated_folder(item['storage_folder'],others)


def fingerprint(item):
    keys=['id','user_id','storage_folder','raw_text','checked_text','protocol_text','draft_id','recording_name','transcript_name','checked_name']
    return hashlib.sha256(json.dumps({k:item.get(k) for k in keys},sort_keys=True,ensure_ascii=False).encode()).hexdigest()


def require_trash(ident):
    with commands.connect() as db:
        row=db.execute('SELECT title FROM web_meeting_trash WHERE material_id=?',(ident,)).fetchone()
    if not row:raise ValueError('Сначала переместите встречу в корзину.')
    return row['title']


async def remote_stat(folder):
    credential=identity.credentials()
    path='/remote.php/dav/files/'+quote(credential.uid,safe='')+'/'+nc._safe_path(folder)
    body=b'<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns"><d:prop><d:resourcetype/><d:getetag/><oc:fileid/><oc:owner-id/></d:prop></d:propfind>'
    status,raw=await nc._request('PROPFIND',path,data=body,extra_headers={'Depth':'0','Content-Type':'application/xml'},expected=(207,404),response_limit=65536)
    if status==404:return None
    document=ET.fromstring(raw)
    props=None
    for part in document.findall('.//{DAV:}propstat'):
        if ' 200 ' in (part.findtext('{DAV:}status') or ''):
            props=part.find('{DAV:}prop');break
    if props is None or props.find('{DAV:}resourcetype/{DAV:}collection') is None:
        raise ValueError('Не подтверждена папка встречи в Nextcloud.')
    native=props.findtext('{http://owncloud.org/ns}fileid')
    owner=props.findtext('{http://owncloud.org/ns}owner-id')
    etag=props.findtext('{DAV:}getetag')
    if not native or owner!=credential.uid or not etag or etag.startswith('W/'):
        raise ValueError('Не удалось подтвердить владельца и версию папки. Удалите её вручную в Nextcloud.')
    return {'id':native,'etag':etag}


async def remote_delete(folder,etag):
    credential=identity.credentials()
    path='/remote.php/dav/files/'+quote(credential.uid,safe='')+'/'+nc._safe_path(folder)
    await nc._request('DELETE',path,extra_headers={'If-Match':etag},expected=(204,200,404),response_limit=65536)


async def preview(ident,actor):
    initialize()
    title=require_trash(ident)
    item=material(ident)
    with commands.connect() as db:
        old=db.execute("SELECT * FROM meeting_purge_plans WHERE material_id=? AND actor=? AND state IN ('deleting','remote_done') ORDER BY created DESC LIMIT 1",(ident,actor)).fetchone()
    if old:
        value=json.loads(old['value'])
        return {'token':old['token'],'title':title,'folder':value['folder'],'resume':True}
    folder=validate(item)
    with identity.service_scope():
        native=await remote_stat(folder)
    token=secrets.token_urlsafe(24)
    value={'folder':folder,'native':native,'fingerprint':fingerprint(item),
           'draft_id':item.get('draft_id'),'user_id':item['user_id'],'recording_name':item.get('recording_name')}
    with commands.connect() as db:
        db.execute('INSERT INTO meeting_purge_plans VALUES(?,?,?,?,?,?)',(token,ident,actor,int(time.time()),'preview',json.dumps(value)))
    return {'token':token,'title':title,'folder':folder,'already_missing':native is None,'resume':False}


def columns(db,table):
    return [r[1] for r in db.execute('PRAGMA table_info("'+table.replace('"','""')+'")')]


def tables(db):
    return [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]


def scrub_main(ident,value):
    """Keep content-free deduplication receipts so calendar import cannot recreate it."""
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('PRAGMA defer_foreign_keys=ON')
        keep={'media_jobs','telemost_jobs','text_receipts','bitrix_recording_events','bitrix_review_dispatch'}
        for table in tables(db):
            if table not in keep and 'material_id' in columns(db,table):
                db.execute('DELETE FROM "'+table.replace('"','""')+'" WHERE material_id=?',(ident,))
        if 'media_jobs' in tables(db):
            db.execute("UPDATE media_jobs SET state='done',phase='purged',transcript_json=NULL,source_recording_name='',original_filename='',recording_target='',file_id='',file_size=NULL,status_message_id=NULL,chat_id=0,claim_token=NULL WHERE material_id=?",(ident,))
        if 'telemost_jobs' in tables(db):
            db.execute("UPDATE telemost_jobs SET state='done',project='',room='',failure='',last_notice=0 WHERE material_id=?",(ident,))
        if 'bitrix_recording_events' in tables(db):
            db.execute("UPDATE bitrix_recording_events SET attendees_json='[]',project_hint='',backup_room='',notify_state='done' WHERE material_id=?",(ident,))
        # Original public material ID survives only as an empty receipt.
        db.execute("UPDATE materials SET source_name='',status='purged',raw_text='',checked_text='',protocol_text='',storage_folder='',recording_name='',transcript_name='',checked_name='',policy_hash='',draft_id=NULL,duration=NULL,failure_stage=NULL,generation_state='attention',cloud_saved=0,cloud_access=0 WHERE id=?",(ident,))
        draft=value.get('draft_id')
        if draft and not db.execute('SELECT 1 FROM materials WHERE draft_id=?',(draft,)).fetchone():
            if 'edit_requests' in tables(db):
                db.execute('DELETE FROM edit_requests WHERE item_id IN (SELECT id FROM items WHERE draft_id=?)',(draft,))
            for table in tables(db):
                if 'draft_id' in columns(db,table) and table!='materials':
                    db.execute('DELETE FROM "'+table.replace('"','""')+'" WHERE draft_id=?',(draft,))
            db.execute('DELETE FROM drafts WHERE id=?',(draft,))
        # Related encrypted checkpoint content is also removed, by exact scope only.
    for name in ['asr-progress.sqlite3','moderation-progress.sqlite3']:
        path=store.database_path().parent/name
        if not path.exists():continue
        with sqlite3.connect(path) as cache:
            for table in ['fragments','timing']:
                if table in tables(cache):
                    cache.execute('DELETE FROM '+table+' WHERE material=? AND user=?',(ident,str(value['user_id'])))


def scrub_web(ident,actor,current_command):
    with commands.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        task_ids=set()
        if 'web_task_drafts' in tables(db):
            task_ids={r[0] for r in db.execute('SELECT id FROM web_task_drafts WHERE material_id=?',(ident,))}
        for table in tables(db):
            if table in {'web_meeting_trash','meeting_purge_plans','web_meeting_purged'}:continue
            if 'material_id' in columns(db,table):
                db.execute('DELETE FROM "'+table.replace('"','""')+'" WHERE material_id=?',(ident,))
        for table in ['web_task_meta','web_task_edits']:
            if table in tables(db):
                field='task_id' if 'task_id' in columns(db,table) else 'id'
                for task in task_ids:db.execute('DELETE FROM '+table+' WHERE '+field+'=?',(task,))
        for row in db.execute('SELECT id,payload FROM commands').fetchall():
            if row['id']==current_command:continue
            data=json.loads(row['payload'])
            if data.get('material_id')==ident or data.get('id') in task_ids:
                db.execute('DELETE FROM web_command_owners WHERE command_id=?',(row['id'],))
                db.execute('DELETE FROM commands WHERE id=?',(row['id'],))
        for table in ['web_task_previews','web_task_edits']:
            if table in tables(db) and 'payload' in columns(db,table):
                for row in db.execute('SELECT rowid,payload FROM '+table).fetchall():
                    def contains(x):
                        if isinstance(x,dict):return x.get('material_id')==ident or x.get('id') in task_ids or any(contains(v) for v in x.values())
                        return isinstance(x,list) and any(contains(v) for v in x)
                    if contains(json.loads(row['payload'])):db.execute('DELETE FROM '+table+' WHERE rowid=?',(row['rowid'],))
        db.execute("DELETE FROM web_grants WHERE scope='material' AND target=?",(ident,)) if 'web_grants' in tables(db) else None
        db.execute('INSERT OR IGNORE INTO web_meeting_purged VALUES(?,?,?)',(ident,int(time.time()),actor))
        db.execute('DELETE FROM web_meeting_trash WHERE material_id=?',(ident,))
        db.execute("UPDATE meeting_purge_plans SET state='done' WHERE material_id=?",(ident,))
        db.execute('INSERT INTO web_access_audit(created,actor,target,kind,value) VALUES(?,?,?,?,?)',(int(time.time()),actor,ident,'meeting_purged','{}'))


async def confirm(ident,actor,token,title,current_command):
    initialize()
    with commands.connect() as db:row=db.execute('SELECT * FROM meeting_purge_plans WHERE token=? AND material_id=? AND actor=?',(token,ident,actor)).fetchone()
    if not row:raise ValueError('Откройте собственное подтверждение удаления.')
    if row['state']=='done':return {'message':SUCCESS}
    if row['state']=='preview' and row['created']<time.time()-900:raise ValueError('Подтверждение устарело. Откройте его заново.')
    if require_trash(ident)!=title:raise ValueError('Введите точное название встречи.')
    item=material(ident);value=json.loads(row['value'])
    if row['state']!='remote_done':
        folder=validate(item)
        if folder!=value['folder']:raise ValueError('Папка встречи изменилась. Удаление остановлено.')
        if row['state']=='preview' and fingerprint(item)!=value['fingerprint']:raise ValueError('Материалы изменились. Откройте подтверждение заново.')
        with commands.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM web_meeting_trash WHERE material_id=?',(ident,)).fetchone():raise ValueError('Встреча восстановлена. Удаление отменено.')
            db.execute("UPDATE meeting_purge_plans SET state='deleting' WHERE token=?",(token,))
        with store._connect() as db:
            db.execute('BEGIN IMMEDIATE');meeting_trash.assert_idle(db,ident)
            db.execute("UPDATE materials SET status='purging',generation_state='attention' WHERE id=?",(ident,))
        with identity.service_scope():
            native=await remote_stat(folder)
            if native is not None:
                if native!=value['native']:raise ValueError('Папка изменилась после подтверждения. Новая или изменённая папка не удалена.')
                from purge_worker import principal
                principal(current_command)
                await remote_delete(folder,native['etag'])
                if await remote_stat(folder) is not None:raise ValueError('Nextcloud ещё не подтвердил удаление папки. Повторите проверку позже.')
        with commands.connect() as db:db.execute("UPDATE meeting_purge_plans SET state='remote_done' WHERE token=?",(token,))
    from purge_worker import principal
    principal(current_command)
    from pathlib import Path as VoicePath
    if VoicePath('/voice/jobs').is_dir():
        import voice_spool
        voice_spool.purge(ident)
    scrub_main(ident,value)
    scrub_web(ident,actor,current_command)
    return {'message':SUCCESS}
