"""Authenticated command API. Bot state and vault remain read-only/unmounted."""
import os
import asyncio
import json
from pathlib import Path
import re
import secrets
import shutil
import time
from urllib.parse import urlsplit
from aiohttp import web
import web_commands as commands
import web_access as access

ALLOWED={'stage_retry','voice_restart','book_rules_read','book_rules_save','task_remote_read','task_remote_preview','task_remote_confirm','task_sync','task_remove','task_restore','task_list','task_import','task_save','task_preview','task_confirm','book_create_chapter','book_tree','folders','delete_folder','book_catalog','book_state','book_preview','book_confirm','templates','template_read','template_save','template_choose','regenerate','projects','create_project','people','editor','save','version','participants','move','preview','confirm','url','stop'}
ALLOWED.update({'book_rules_test','book_manage_preview','book_manage_confirm','book_manage_pending'})
ALLOWED.update({'template_create','template_delete','template_rename','settings_read','settings_save'})
EXTENSIONS={'.aac','.flac','.m4a','.m4v','.mkv','.mov','.mp3','.mp4','.oga','.ogg','.opus','.wav','.webm','.wma','.3gp'}





def csrf(request):
    origin=request.headers.get('Origin')
    if request.headers.get('X-Requested-With')!='Transcriber' or (origin and urlsplit(origin).netloc!=request.host):
        raise web.HTTPForbidden(text='Откройте действие на странице транскрибатора.')

async def session(request):
    if access.enabled():
        user=request['principal']
        return web.json_response({'authenticated':True,'access':'oidc','service_id':os.getenv('WEB_BITRIX_AUTHOR'),'user':{'id':user['id'],'name':user['name']},
                                  'roles':sorted(access.roles(user)), 'admin':access.is_admin(user)})
    return web.json_response({'authenticated':True,'access':'shared'})



async def response(ident,admin=False):
    for _ in range(15):
        row=commands.result(ident)
        if row['state'] not in {'queued','running'}:
            if admin:await asyncio.to_thread(enrich,row)
            return web.json_response(row,status=200 if row['state']=='done' else 400)
        await asyncio.sleep(.15)
    return web.json_response(row,status=202)

async def submit(request):
    csrf(request)
    action=request.match_info['action']
    if action in {'voice_restart','stage_retry'} and not access.enabled(): raise web.HTTPForbidden()
    if action not in ALLOWED: raise web.HTTPNotFound(text='Действие не найдено.')
    if request.content_length and request.content_length>500000: raise web.HTTPBadRequest(text='Слишком большой запрос.')
    value=await request.json()
    if not isinstance(value,dict): raise web.HTTPBadRequest(text='Ожидается объект данных.')
    if access.enabled():
        try:await asyncio.to_thread(access.authorize,request['principal'],action,value)
        except access.Denied as e:raise web.HTTPForbidden(text=str(e))
    ident=request.headers.get('Idempotency-Key','')
    if not re.fullmatch(r'[0-9a-f]{32}',ident): raise web.HTTPBadRequest(text='Обновите страницу и повторите действие.')
    if action=='participants' and value.get('archive_only') is True:
        if not access.enabled():raise web.HTTPForbidden()
        saved=await asyncio.to_thread(save_archive,request['principal'],value)
        return web.json_response(dict(state='done',result=saved))
    try:ident=commands.enqueue(ident,action,value,request['principal'] if access.enabled() else None)
    except ValueError as e:raise web.HTTPConflict(text=str(e))
    return await response(ident,access.enabled() and access.is_admin(request["principal"]))


def archive_people(mid,change=None,actor=None):
    import meeting_trash
    with access.c.connect() as db:
        if change is not None:
            db.execute('BEGIN IMMEDIATE')
            meeting_trash.require_available(mid)
            db.execute('CREATE TABLE IF NOT EXISTS archive_people28(material TEXT PRIMARY KEY,ids TEXT,revision INTEGER,actor TEXT)')
        row=None
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='archive_people28'").fetchone():
            row=db.execute('SELECT ids,revision FROM archive_people28 WHERE material=?',(mid,)).fetchone()
        rev=row[1] if row else 0
        ids=json.loads(row[0]) if row else sorted(access.membership(mid)[1]-{os.getenv('WEB_BITRIX_AUTHOR','103')})
        names={}
        for r in db.execute("SELECT result FROM commands WHERE action='people' AND state='done' ORDER BY created DESC LIMIT 500"):
            for p in json.loads(r[0]).get('people',[]):
                names.setdefault(str(p['id']),p['name'])
        if change is not None:
            if change.get('revision')!=rev:raise web.HTTPConflict(text='Список изменился. Откройте встречу заново.')
            new=change.get('ids')
            if not isinstance(new,list) or len(new)>100 or any(not isinstance(i,str) or not re.fullmatch('[1-9][0-9]{0,17}',i) or (i not in names and i not in ids) for i in new):
                raise web.HTTPBadRequest(text='Проверьте участников.')
            ids=sorted(set(new))
            rev+=1
            db.execute('INSERT OR REPLACE INTO archive_people28 VALUES(?,?,?,?)',(mid,json.dumps(ids),rev,actor))
        return dict(participants=[dict(id=i,name=names.get(i,'Битрикс24 №'+i)) for i in ids],roster_revision=rev)

def enrich(row):
    if row and row['state']=='done' and isinstance(row['result'],dict) and row['result'].get('archived_roster'):
        with access.c.connect() as db:
            cmd=db.execute("SELECT payload FROM commands WHERE id=? AND action='editor'",(row['id'],)).fetchone()
        if cmd:row['result'].update(archive_people(json.loads(cmd[0])['material_id']))
    return row

def save_archive(user,value):
    mid=value.get('material_id')
    if not isinstance(mid,str) or not access.is_admin(user):raise web.HTTPForbidden()
    item=access.material(mid)
    if not item or not access.archived_on_site(item) or not access.can_view(user,mid):raise web.HTTPForbidden()
    return dict(archive_people(mid,value,user['id']),message='Участники сохранены. Права доступа не изменены.')

async def status(request):
    ident=request.match_info['ident']
    if not re.fullmatch(r'[0-9a-f]{32}',ident): raise web.HTTPNotFound()
    if access.enabled() and not access.command_owner(ident,request['principal']):raise web.HTTPNotFound()
    try:row=access.authorized_result(ident,request['principal']) if access.enabled() else commands.result(ident)
    except access.Denied:raise web.HTTPNotFound()
    if not row: raise web.HTTPNotFound(text='Действие не найдено.')
    if access.enabled() and access.is_admin(request['principal']):
        await asyncio.to_thread(enrich,row)
    return web.json_response(row)

async def upload(request):
    csrf(request)
    if access.enabled():
        try:access.authorize(request['principal'],'upload',{})
        except access.Denied as e:raise web.HTTPForbidden(text=str(e))
    reader=await request.multipart()
    field=await reader.next()
    if field is None or field.name!='file' or not field.filename: raise web.HTTPBadRequest(text='Выберите аудио или видео.')
    filename=field.filename.replace('\\','/').rsplit('/',1)[-1][:180]
    if Path(filename).suffix.casefold() not in EXTENSIONS: raise web.HTTPBadRequest(text='Нужен файл аудио или видео: например MP3, WAV, M4A или MP4.')
    if shutil.disk_usage(commands.root()).free<1024**3: raise web.HTTPInsufficientStorage(text='Недостаточно места для загрузки.')
    ident=secrets.token_hex(16);path=commands.root()/'uploads'/ident;part=path.with_suffix('.part');size=0
    try:
        with part.open('xb') as target:
            while chunk:=await field.read_chunk(65536):
                size+=len(chunk)
                if size>512*1024**2: raise web.HTTPRequestEntityTooLarge(max_size=512*1024**2,actual_size=size)
                target.write(chunk)
        if not size: raise web.HTTPBadRequest(text='Файл пустой.')
        part.chmod(0o600);part.rename(path)
        title=' '.join(request.query.get('title','').split())[:160]
        commands.enqueue(ident,'upload',{'filename':filename,'stored':ident,'size':size,'title':title},request['principal'] if access.enabled() else None)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    return await response(ident)

async def meeting_people(request):
    if access.enabled():
        try:
            access.authorize(request['principal'], 'people', {})
        except access.Denied as exc:
            raise web.HTTPForbidden(text=str(exc))
    query = ' '.join(request.query.get('query', '').split()).casefold()
    raw_offset = request.query.get('offset', '0')
    if len(query) > 120 or not re.fullmatch('[0-9]{1,5}', raw_offset):
        raise web.HTTPBadRequest(text='Проверьте параметры поиска.')
    offset = int(raw_offset)
    headers = {'Cache-Control': 'private, no-store'}
    with commands.connect() as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        row = None
        if {'web_directory', 'staff_snapshot'} <= tables:
            row = db.execute("""SELECT s.data FROM staff_snapshot s JOIN web_directory d ON d.id=s.id
                                WHERE s.id=1 AND d.refreshed BETWEEN ? AND ?""",
                             (int(time.time()) - 900, int(time.time()))).fetchone()
    if not row:
        return web.json_response({'refresh': True}, headers=headers)
    staff = json.loads(row[0]).get('people') or []
    if not staff:
        return web.json_response({'refresh': True}, headers=headers)
    people = [{'id': str(p['bid']), 'name': p['name']} for p in staff
              if all(word in p['name'].casefold() for word in query.split())]
    people.sort(key=lambda p: (p['name'].casefold(),p['id']))
    return web.json_response({'people': people[offset:offset+30], 'more': len(people)>offset+30},
                             headers=headers)


def routes(application):
    application.router.add_get('/api/meeting-people',meeting_people)
    application.router.add_get('/api/session',session)
    application.router.add_post('/api/commands/{action}',submit)
    application.router.add_get('/api/commands/{ident}',status)
    application.router.add_post('/api/upload',upload)
