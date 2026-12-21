"""Authorized web actions executed by the bot with its existing vault and workers."""
import asyncio
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import time
from urllib.parse import quote

import aiohttp
import identity
import nextcloud_objects as nc
import workflow_store as store
import web_commands as commands
import project_folders as projects

def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()

def operator():
    import access_groups
    uid = os.environ.get('WEB_ADMIN_UID', '')
    if not uid or uid not in access_groups.settings_admins(identity.server_url()):
        raise ValueError('Администратору панели не выдано право настройки бота.')
    with store._connect() as db:
        row = db.execute("SELECT telegram_id FROM identities WHERE uid=? AND status='active'", (uid,)).fetchone()
    if not row:
        raise ValueError('Подключите аккаунт администратора к боту.')
    return row[0]

def material(ident):
    import meeting_trash
    meeting_trash.require_available(ident)
    with store._connect() as db:
        row = db.execute("SELECT * FROM materials WHERE id=? AND kind='meeting'", (ident,)).fetchone()
    if not row:
        raise ValueError('Встреча не найдена.')
    return dict(row)

def author():
    value = os.environ.get('WEB_BITRIX_AUTHOR', '')
    if not re.fullmatch(r'[1-9][0-9]{0,17}', value):
        raise ValueError('Не настроена учётная запись администратора в Битрикс24.')
    return value


def actor_label():
    import web_access
    user=web_access.current.get()
    return 'oidc:'+user['id'] if user else os.environ['WEB_ADMIN_UID']

def event(item):
    with store._connect() as db:
        row = db.execute('SELECT * FROM bitrix_recording_events WHERE material_id=?', (item['id'],)).fetchone()
    return dict(row) if row else {'creator_id':author(), 'attendees_json':'[]'}

def ensure_event(item, attendees=None):
    current = event(item)
    with store._connect() as db:
        db.execute('''INSERT OR IGNORE INTO bitrix_recording_events
            (material_id,event_id,occurrence,project_hint,backup_room,attendees_json,creator_id,notify_state)
            VALUES(?,?,?,'','',?,?,'pending')''',
            (item['id'],'web:'+item['id'],str(int(time.time())),json.dumps(attendees or []),current['creator_id']))
        if attendees is not None:
            db.execute('UPDATE bitrix_recording_events SET attendees_json=? WHERE material_id=?',
                       (json.dumps(sorted(set(attendees))),item['id']))

async def bitrix(method, payload):
    import bitrix_schedule as schedule
    import bitrix_notifications as notices
    profile = schedule._profile()
    base = schedule._endpoint(profile['url']).rsplit('/',1)[0]
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
        return await notices.api(session, base, method, payload)

async def people(query, offset=0):
    query = ' '.join(query.split())
    if len(query)>120 or query and len(query)<2:
        raise ValueError('Введите хотя бы два символа имени или фамилии.')
    offset=max(0,min(int(offset),10000))
    if query:
        found=await bitrix('im.search.user.list',{'FIND':query,'LIMIT':30,'OFFSET':offset})
        if isinstance(found,dict): found=list(found.values())
    else:
        departments=[]
        for start in range(0,10000,50):
            page=await bitrix('im.search.department.list',{'FIND':'','LIMIT':50,'OFFSET':start})
            if isinstance(page,dict): page=list(page.values())
            departments.extend(str(p['id']) for p in page)
            if len(page)<50: break
        else: raise ValueError('Слишком много подразделений. Используйте поиск.')
        found=[]
        for start in range(0,len(departments),25):
            result=await bitrix('im.department.employees.get',{'ID':departments[start:start+25],'USER_DATA':'Y'})
            for rows in result.values(): found.extend(rows)
    unique={str(p['id']):{'id':str(p['id']),'name':str(p.get('name') or p.get('NAME') or '')}
            for p in found if isinstance(p,dict) and re.fullmatch(r'[1-9][0-9]*',str(p.get('id','')))
            and p.get('active',True) not in (False,'N') and not p.get('bot')}
    ordered=sorted(unique.values(),key=lambda p:(p['name'].casefold(),int(p['id'])))
    return ordered[:30] if query else ordered[offset:offset+30]


async def names(ids):
    import bitrix_review as review
    import bitrix_schedule as schedule
    profile=schedule._profile();base=schedule._endpoint(profile['url']).rsplit('/',1)[0]
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
        result = await review.recipient_names(session,base,ids)
    if any(not result.get(uid) or result[uid] == uid for uid in ids):
        raise ValueError('Не удалось подтвердить имена участников в Битрикс24.')
    return result

def participant_ids(item):
    value=json.loads(event(item)['attendees_json'] or '[]')
    return sorted(set(map(str,value)))

async def snapshot(item):
    import protocol_storage
    from bitrix_notifications import EDITOR_FILE
    if not item.get('protocol_text'):
        return {'text':'', 'version':digest(''), 'editable':False}
    folder=protocol_storage.info(item)['folder']
    with identity.service_scope():
        target=projects.path(folder+'/'+EDITOR_FILE)
        status,raw,headers=await nc._request('GET',target,expected=(200,404),include_headers=True,response_limit=400000)
    text=raw.decode('utf-8') if status==200 else item['protocol_text']
    version=next((v for k,v in headers.items() if k.lower()=='etag'),None) if status==200 else None
    if status==200 and not version:
        raise ValueError('Не удалось проверить версию документа Nextcloud.')
    return {'text':text,'version':digest(text),'editable':item.get('generation_state')!='generating',
            '_path':target,'_etag':version}

def last_delivery(ident):
    with commands.connect() as db:
        row=db.execute("SELECT result,created FROM commands WHERE action='confirm' AND state='done' AND json_extract(payload,'$.material_id')=? ORDER BY created DESC,rowid DESC LIMIT 1",(ident,)).fetchone()
    if not row:return None
    value=json.loads(row['result'])
    return {'message':value.get('message',''),'delivery':value.get('delivery',{}),'created':row['created']}

async def editor(item):
    snap=await snapshot(item)
    ids=participant_ids(item)
    import web_access
    scoped=web_access.enabled() and (web_access.archived_on_site(item) or web_access.meeting_mode(item)!='legacy')
    if scoped:
        ids=sorted(web_access.selected_event(item,'private')[1])
    with store._connect() as db:
        saved_event=db.execute('SELECT creator_id FROM bitrix_recording_events WHERE material_id=?',(item['id'],)).fetchone()
    creator=saved_event['creator_id'] if saved_event else None
    lookup=sorted(set(ids+([creator] if re.fullmatch(r'[1-9][0-9]*',str(creator or '')) else [])))
    labels=await names(lookup) if lookup else {}
    with commands.connect() as db:
        history=[dict(r) for r in db.execute('SELECT id,created,digest,actor,content FROM versions WHERE material_id=? ORDER BY id DESC',(item['id'],))]
    import protocol_history
    origin=protocol_history.origin(item['id'],snap['text'])
    history=protocol_history.history(item['id'],snap['text'],history)
    return {k:v for k,v in snap.items() if not k.startswith('_')} | {
        'private_roster':scoped,
        'archived_roster':bool(scoped and web_access.archived_on_site(item)),
        'roster_owner':bool(scoped and not web_access.archived_on_site(item) and web_access.current.get() and web_access.meeting_owner(
            web_access.linked_user(web_access.current.get()),creator,item['id'])),
        'participants':[{'id':uid,'name':labels.get(uid,'Транскрибатор' if uid==os.getenv('WEB_BITRIX_AUTHOR','103') else 'Участник')} for uid in ids],
        'history':history,'create_version':store.generation_version(item) if not item.get('protocol_text') and item['status']=='passed' else None,'origin':origin,'organizer':labels.get(creator),'last_delivery':last_delivery(item['id'])}

async def save(item, value, *, generation=False):
    import protocol_storage
    text=str(value.get('text','')).strip()
    if not text or len(text)>200000:
        raise ValueError('Протокол должен содержать от 1 до 200000 символов.')
    async with protocol_storage.material_lock(item['id']):
        fresh=material(item['id'])
        initial=generation and value.get('create') is True and not fresh.get('protocol_text')
        if (not fresh.get('protocol_text') and not initial) or (fresh.get('generation_state')=='generating' and not generation):
            raise ValueError('Сначала дождитесь готовности протокола.')
        current=await snapshot(fresh)
        if current['version']!=value.get('version'):
            raise ValueError('Документ уже изменён. Откройте свежую версию, ваши правки оставлены в редакторе.')
        if initial:
            from bitrix_notifications import EDITOR_FILE
            with identity.service_scope():
                current.update(_path=projects.path(protocol_storage._target(fresh)[0]+'/'+EDITOR_FILE),_etag=None)
        with commands.connect() as db:
            if not initial:db.execute('INSERT INTO versions(material_id,content,digest,created,actor) VALUES(?,?,?,?,?)',
                       (item['id'],current['text'],current['version'],int(time.time()),actor_label()))
        headers={'Content-Type':'text/markdown; charset=utf-8'}
        headers.update({'If-Match':current['_etag']} if current['_etag'] else {'If-None-Match':'*'})
        with identity.service_scope():
            try:
                await nc._request('PUT',current['_path'],data=text.encode(),extra_headers=headers,expected=(201,204))
            except nc.NextcloudError as error:
                if error.status==412:
                    raise ValueError('Документ изменён в Nextcloud. Откройте свежую версию; правки остались в редакторе.') from error
                raise
            _,checked=await nc._request('GET',current['_path'],response_limit=400000)
        if checked.decode()!=text:
            raise ValueError('Сохранение не подтверждено. Откройте документ заново перед повтором.')
        with store._connect() as db:
            updated=db.execute("UPDATE materials SET protocol_text=?,updated_at=?,generation_state=? WHERE id=? AND protocol_text=? AND generation_state=?",
                               (text,int(time.time()),'done' if generation else fresh['generation_state'],item['id'],fresh['protocol_text'],fresh['generation_state'])).rowcount
        if not updated:
            raise ValueError('Правки сохранены в Nextcloud, но карточка обновилась параллельно. Откройте встречу заново.')
        with commands.connect() as db:
            db.execute('INSERT INTO versions(material_id,content,digest,created,actor) VALUES(?,?,?,?,?)',
                       (item['id'],text,digest(text),int(time.time()),actor_label()))
    import protocol_history
    protocol_history.inherit(item['id'],current['text'],text)
    return {'version':digest(text),'text':text,'message':'Правки сохранены в Nextcloud. Предыдущая версия доступна в истории.'}

async def move(item, project_id):
    import meeting_storage, protocol_storage
    project=await projects.choose(project_id)
    source=item.get('storage_folder') or ''
    import app_settings
    prefix=(app_settings.root_for_folder(source) or projects.root())+'/'
    rest=source[len(prefix):].split('/') if source.startswith(prefix) else []
    if len(rest)!=3 or not re.fullmatch(r'\d{2}-\d{2}-\d{4}',rest[1]):
        raise ValueError('Перенос доступен для записей в папке «Записи и встречи».')
    with store._connect() as db:
        busy=db.execute("SELECT 1 FROM media_jobs WHERE material_id=? AND state IN ('queued','running')",(item['id'],)).fetchone()
        active=db.execute("SELECT 1 FROM telemost_jobs WHERE material_id=? AND state IN ('queued','submitted')",(item['id'],)).fetchone()
        if not active and db.execute("SELECT 1 FROM sqlite_master WHERE name='talk_capture_jobs'").fetchone():
            active=db.execute("SELECT 1 FROM talk_capture_jobs WHERE material_id=? AND state IN ('queued','submitted')",(item['id'],)).fetchone()
    if busy or active or item['generation_state']=='generating':
        raise ValueError('Дождитесь завершения записи и обработки, затем переносите встречу.')
    target=prefix+project['title']+'/'+rest[1]+'/'+rest[2]
    async with protocol_storage.material_lock(item['id']):
        await meeting_storage._move_folder(item['id'],item['user_id'],source,target,keep_share=True)
        with store._connect() as db:
            db.execute('UPDATE telemost_jobs SET board_id=0,project=?,last_notice=NULL WHERE material_id=?',(project['title'],item['id']))
            db.execute('UPDATE bitrix_recording_events SET project_hint=? WHERE material_id=?',(project['title'],item['id']))
    return {'message':'Встреча перенесена в «'+project['label']+'».','project':project['label']}

async def preview(item, recipients=None):
    snap=await snapshot(item)
    if not item.get('protocol_text') or item['generation_state']!='done':
        raise ValueError('Дождитесь готовности протокола.')
    ids=participant_ids(item)
    if recipients is None:
        recipients=[uid for uid in ids if uid!=os.getenv('WEB_BITRIX_AUTHOR','103')] or ([os.getenv('WEB_BITRIX_AUTHOR','103')] if os.getenv('WEB_BITRIX_AUTHOR','103') in ids else [])
    if not isinstance(recipients,list) or len(recipients)>200 or any(type(uid) not in (str,int) or not re.fullmatch(r'[1-9][0-9]{0,17}',str(uid)) for uid in recipients):
        raise ValueError('Выберите до 200 получателей из списка сотрудников.')
    recipients=sorted(set(map(str,recipients)))
    labels=await names(recipients) if recipients else {}
    import bitrix_format
    from datetime import datetime
    from zoneinfo import ZoneInfo
    title=re.sub(r'^Телемост\s*[·—]\s*','',item['source_name']).strip()
    if title in {'Входящие','Встречи','Телемост','Внеплановая встреча'}:
        title='Встреча — '+datetime.fromtimestamp(item['created_at'],ZoneInfo('Europe/Moscow')).strftime('%d.%m.%Y')
    title=title.replace('[','［').replace(']','］')
    project_link=None
    folder=item.get('storage_folder') or ''
    import app_settings
    configured_root=app_settings.root_for_folder(folder)
    if configured_root:
        project_name=folder[len(configured_root)+1:].split('/')[0]
        target=next((p for p in await projects.catalogue() if p['title']==project_name),None)
        if target: project_link=identity.server_url().rstrip('/')+'/f/'+str(target['id'])
    content=snap['text']
    if '# Протокол встречи' in content: content=content[content.index('# Протокол встречи'):]
    content=content.split('\n## Материалы встречи',1)[0]
    body='[b]Протокол встречи «'+title+'» готов[/b]\n\n'+bitrix_format.markdown(content)
    if project_link:
        body+='\n\n[url='+project_link+']Папка проекта[/url]'
    if len(body)>28000:
        raise ValueError('Протокол слишком большой для одного сообщения Битрикс24. Сократите текст перед отправкой.')
    plan={uid:body for uid in recipients}
    fingerprint=digest(json.dumps({'version':snap['version'],'participants':ids,'plan':plan},sort_keys=True))
    token=secrets.token_hex(16)
    value={'plan':plan,'version':snap['version'],'participants':ids,'labels':labels,'folder':item.get('storage_folder'),'source_name':item.get('source_name')}
    with commands.connect() as db:
        db.execute('INSERT INTO previews(id,material_id,fingerprint,payload,created) VALUES(?,?,?,?,?)',
                   (token,item['id'],fingerprint,json.dumps(value),int(time.time())))
    return {'token':token,'text':'**Протокол встречи «'+title+'» готов**\n\n'+content+('\n\n[Папка проекта]('+project_link+')' if project_link else ''),'recipients':[{'id':uid,'name':labels[uid]} for uid in recipients],
            'message':'Проверьте текст и получателей. Отправка начнётся только после подтверждения.'}

async def confirm(item, token):
    with commands.connect() as db:
        row=db.execute('SELECT * FROM previews WHERE id=? AND material_id=? AND used=0 AND created>?',
                       (token,item['id'],int(time.time())-900)).fetchone()
    if not row: raise ValueError('Предпросмотр истёк или уже подтверждён. Откройте новый.')
    value=json.loads(row['payload'])
    if not value.get('plan'):raise ValueError('Выберите хотя бы одного получателя.')
    if value.get('kind')=='bookstack':raise ValueError('Неверный тип подтверждения.')
    snap=await snapshot(item)
    if snap['version']!=value['version'] or participant_ids(item)!=value['participants'] or item.get('storage_folder')!=value.get('folder') or item.get('source_name')!=value.get('source_name'):
        raise ValueError('Итоги или участники изменились. Откройте новый предпросмотр.')
    with commands.connect() as db:
        if db.execute('UPDATE previews SET used=1 WHERE id=? AND used=0',(token,)).rowcount!=1:
            raise ValueError('Этот предпросмотр уже подтверждён.')
    import bitrix_review
    result=await bitrix_review.deliver(item['id'],'web:'+row['fingerprint'][:24],value['plan'])
    return {'message':bitrix_review.delivery_result(result,value['labels']), 'delivery':result}

async def regenerate(item,value,command_id=None):
    import protocol_storage,web_templates,openai_pipeline
    if item['status']!='passed' or not item.get('checked_text'):
        raise ValueError('Нужна готовая проверенная расшифровка.')
    first=not item.get('protocol_text')
    if first:
        if value.get('create') is not True:raise ValueError('Для первого протокола нажмите «Создать протокол».')
        if item.get('capture_partial') and value.get('partial_ack') is not True:raise ValueError('Подтвердите создание протокола по сохранённой части записи.')
        if value.get('create_version')!=store.generation_version(item):raise ValueError('Расшифровка изменилась. Откройте встречу заново.')
        from bitrix_notifications import EDITOR_FILE
        with identity.service_scope():
            folder=protocol_storage._target(item)[0]
            await nc._request('MKCOL',projects.path(folder),expected=(201,405),response_limit=65536)
            path=projects.path(folder+'/'+EDITOR_FILE)
            status,_=await nc._request('HEAD',path,expected=(200,404),response_limit=65536)
        if status==200:raise ValueError('В Nextcloud уже есть документ протокола. Проверьте его перед новым запросом к модели.')
    commands.progress(command_id,'preparing')
    before=await snapshot(item)
    if before['version']!=value.get('version'): raise ValueError('Протокол изменился. Откройте его заново.')
    async with protocol_storage.material_lock(item['id']):
        with store._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            fresh=db.execute('SELECT * FROM materials WHERE id=?',(item['id'],)).fetchone()
            if fresh['generation_state']=='generating': raise ValueError('Суммаризация уже выполняется.')
            if fresh['status']!='passed' or fresh['checked_text']!=item['checked_text'] or fresh['protocol_text']!=item['protocol_text']:
                raise ValueError('Материалы изменились. Откройте встречу заново.')
            if db.execute("SELECT 1 FROM media_jobs WHERE material_id=? AND state IN ('queued','running')",(item['id'],)).fetchone():
                raise ValueError('Сначала дождитесь завершения обработки записи.')
            if first and (fresh['policy_hash'] is None or value.get('create_version')!=store.generation_version(dict(fresh))):
                raise ValueError('Проверенная расшифровка изменилась. Откройте встречу заново.')
            if first and fresh['generation_state']!='ready' and not store.can_retry_generation(dict(fresh)):
                raise ValueError('Сначала проверьте результат предыдущей попытки создания протокола.')
            db.execute("UPDATE materials SET generation_state='generating',generation_nonce=?,updated_at=? WHERE id=?",
                       ('web:summary:'+command_id if command_id else item.get('generation_nonce'),int(time.time()),item['id']))
    saving=False
    import stage_metrics
    stage_metrics.begin(item['user_id'],item['id'],'protocol')
    try:
        commands.progress(command_id,'generating')
        draft,usage=await web_templates.generate(openai_pipeline,item)
        text=openai_pipeline.render_recording_summary(draft)
        saving=True
        commands.progress(command_id,'saving')
        result=await save(item,{'text':text,'version':before['version'],'create':first},generation=True)
    except BaseException as error:
        stage_metrics.end(item['user_id'],item['id'],'protocol','error')
        with store._connect() as db:
            db.execute("UPDATE materials SET generation_state=?,generation_nonce=?,updated_at=? WHERE id=? AND generation_state='generating' AND generation_nonce IS ?",
                       (item['generation_state'],item.get('generation_nonce'),int(time.time()),item['id'],
                        'web:summary:'+command_id if command_id else item.get('generation_nonce')))
        if isinstance(error,Exception) and not saving:
            import web_action_errors
            raise web_action_errors.SummaryPreparationError(error) from error
        raise
    stage_metrics.end(item['user_id'],item['id'],'protocol')
    result['message']=('Протокол создан по сохранённой части записи.' if item.get('capture_partial') else 'Протокол создан.') if first else 'Суммаризация переделана. Предыдущий протокол сохранён в истории версий.'
    return result

async def execute(command):
    import web_access as access
    if not access.enabled():return await _execute(command)
    user=access.worker_user(command['id'])
    access.authorize(user,command['action'],json.loads(command['payload']))
    token=access.current.set(user)
    try:
        result=await _execute(command)
        # Do not expose a result or grant access after a role/session was revoked.
        fresh=access.worker_user(command['id'])
        access.authorize(fresh,command['action'],json.loads(command['payload']))
        return access.filter_result(fresh,command['action'],result)
    finally:access.current.reset(token)


async def _execute(command):
    user=operator();value=json.loads(command['payload']);action=command['action']
    if action in {'book_manage_preview','book_manage_confirm','book_manage_pending'}:
        import bookstack_manage
        if action=='book_manage_pending':return await bookstack_manage.pending(author())
        return await (bookstack_manage.preview(author(),value) if action=='book_manage_preview' else bookstack_manage.confirm(author(),value))
    if action.startswith('task_'):
        import web_tasks
        return await web_tasks.execute(action,value)
    if action in {'folders','delete_folder'}:
        import web_folders
        return await web_folders.listing() if action=='folders' else await web_folders.remove(value)
    if action=='book_create_chapter':
        import bookstack_policy
        return await bookstack_policy.create_chapter(author(),value)
    if action in {'book_rules_read','book_rules_save','book_rules_test'}:
        import bookstack_rules,bookstack_access
        await bookstack_access.require_admin(author())
        if action=='book_rules_test':return await bookstack_rules.test(value,material(value['material_id']))
        return await bookstack_rules.editor() if action=='book_rules_read' else await bookstack_rules.write(value)
    if action=='book_tree':
        import web_book_tree
        return await web_book_tree.tree(author(),value)
    if action=='book_catalog':
        import web_bookstack
        return await web_bookstack.catalogue(author(),value.get('book_id'))
    if action=='templates':
        import web_templates
        return {'templates':await web_templates.catalog()}
    if action in {'settings_read','settings_save'}:
        import site_settings
        if action=='settings_read' and 'history_page' in value:
            return site_settings.history(value['history_page'])
        return await site_settings.editor() if action=='settings_read' else await site_settings.save(value)
    if action in {'template_create','template_delete','template_rename'}:
        import web_templates
        fn={'template_create':web_templates.create,'template_delete':web_templates.remove,'template_rename':web_templates.rename}[action]
        return {k:v for k,v in (await fn(value)).items() if k!='etag'}
    if action=='template_read':
        import web_templates
        return {k:v for k,v in (await web_templates.read(value['name'])).items() if k!='etag'}
    if action=='template_save':
        import web_templates
        return {k:v for k,v in (await web_templates.write(value)).items() if k!='etag'}
    if action=='projects': return {'projects':await projects.catalogue()}
    if action=='create_project': return await projects.create(value['title'])
    if action=='people':
        found=await people(value.get('query',''),value.get('offset',0))
        return {'people':found,'more':len(found)>=30,'offset':value.get('offset',0),'scope':'search' if value.get('query') else 'all'}
    if action in {'url','upload'}:
        with identity.acting_as(user):
            await identity.validate_current()
            if action=='url':
                import meeting_capture
                row,_=await meeting_capture.auto_start(user,value['url'],receipt_key='web:'+command['id'],title=value.get('title',''),
                    bitrix_meeting={'event_id':'web:'+command['id'],'occurrence':int(time.time()),'creator_id':author(),'attendees':[author()],'self_chat':True})
                ident=row['material_id']
            else:
                import miniapp_uploads
                filename=value['filename'];stored=value['stored']
                if not re.fullmatch('[0-9a-f]{32}',stored): raise ValueError('Некорректный файл.')
                source=commands.root()/'uploads'/stored
                if source.is_symlink() or not source.is_file() or source.stat().st_size!=value['size']:
                    raise ValueError('Загруженный файл неполный.')
                miniapp_uploads.root().mkdir(mode=0o700,parents=True,exist_ok=True)
                destination=miniapp_uploads.root()/stored
                if not destination.exists(): shutil.copyfile(source,destination)
                row,_=miniapp_uploads.enqueue(user,'web:'+command['id'],filename,value['size'],destination)
                ident=row['material_id']
                source.unlink(missing_ok=True)
                if value.get('title'):
                    with store._connect() as db:
                        db.execute('UPDATE materials SET source_name=? WHERE id=?',(str(value['title'])[:160],ident))
                ensure_event(material(ident),[author()])
        return {'material_id':ident,'message':'Запись принята. Статус появится в списке встреч.'}
    item=material(value['material_id'])
    with identity.acting_as(item['user_id']):
        if action in {'book_state','book_preview','book_confirm'}:
            import web_bookstack
            if action=='book_state':return await web_bookstack.state(item,author())
            if action=='book_preview':return await web_bookstack.preview(item,value,author())
            return await web_bookstack.confirm(item,value['token'],author())
        if action=='stage_retry':
            import stage_retry,web_access
            if not web_access.enabled():raise ValueError('Требуется авторизация.')
            return stage_retry.resume(item,value)
        if action=='voice_restart':
            import voice_restart,web_access
            if not web_access.enabled():raise ValueError('Требуется авторизация.')
            return await voice_restart.restart(item)
        if action=='template_choose':
            import web_templates
            previous=web_templates.selected(item)
            result=await web_templates.choose(item,value['name'])
            return dict(result,previous=previous)
        if action=='regenerate': return await regenerate(item,value,command['id'])
        if action=='editor':
            import web_templates
            return (await editor(item)) | {'template':web_templates.selected(item)}
        if action=='save': return await save(item,value)
        if action=='version':
            with commands.connect() as db:
                row=db.execute('SELECT content FROM versions WHERE id=? AND material_id=?',(int(value['id']),item['id'])).fetchone()
            if not row: raise ValueError('Версия не найдена.')
            return {'text':row['content'],'origin':__import__('protocol_history').origin(item['id'],row['content'])}
        if action=='participants':
            ids=sorted(set(str(x) for x in value['ids']))
            if len(ids)>100 or any(not re.fullmatch(r'[1-9][0-9]{0,17}',x) for x in ids): raise ValueError('Некорректный список участников.')
            labels=await names(ids) if ids else {}
            import web_access
            archived=web_access.enabled() and web_access.archived_on_site(item)
            if not archived:ensure_event(item,ids)
            if archived or web_access.enabled() and web_access.meeting_mode(item)!='legacy':
                with commands.connect() as db:
                    db.execute('INSERT OR REPLACE INTO web_selected_members VALUES(?,?)',(item['id'],json.dumps(ids)))
                    db.execute('INSERT INTO web_access_audit(created,actor,target,kind,value) VALUES(?,?,?,?,?)',
                               (int(time.time()),web_access.current.get()['id'],item['id'],'participants',json.dumps(ids)))
            return {'participants':[{'id':x,'name':labels[x]} for x in ids],'message':'Доступ на сайте обновлён. Права Nextcloud не менялись.' if archived else 'Участники сохранены. Права на файлы обновляются отдельно.'}
        if action=='move': return await move(item,value['project_id'])
        if action=='preview': return await preview(item,value.get('recipients'))
        if action=='confirm': return await confirm(item,value['token'])
        if action=='stop':
            from importlib import import_module, util
            talk_capture_jobs = import_module('talk_capture_jobs') if util.find_spec('talk_capture_jobs') else None
            if talk_capture_jobs and talk_capture_jobs.enabled() and talk_capture_jobs.stop(item['id'],user):
                return {'message':'Запрошена остановка записи Talk. Ожидаем сохранения файла.'}
            import telemost_jobs
            with store._connect() as db:
                row=db.execute("SELECT * FROM telemost_jobs WHERE material_id=? AND state IN ('queued','submitted')",(item['id'],)).fetchone()
            if not row: raise ValueError('Активной записи уже нет. Обновите карточку.')
            telemost_jobs.request_stop(dict(row))
            return {'message':'Запрошена остановка записи. Ожидаем сохранения файла.'}
    raise ValueError('Неизвестное действие.')

async def serve(worker='all'):
    commands.worker_filter(worker)
    if worker!='summary':commands.initialize()
    recover_worker(worker)
    next_tasks=0
    while True:
        command=commands.claim(worker)
        if not command:
            if worker!='summary' and time.monotonic()>=next_tasks:
                next_tasks=time.monotonic()+15
                try:
                    import web_tasks
                    await asyncio.to_thread(web_tasks.collect)
                except Exception as exc:
                    logging.warning('Task collection failed (%s)',type(exc).__name__)
            await asyncio.sleep(.4);continue
        try:
            async with asyncio.timeout(900 if command['action']=='regenerate' else 300):
                value=await execute(command)
            commands.finish(command['id'],'done',value)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logging.warning('Web action %s failed (%s)',command['action'],type(error).__name__)
            import web_action_errors
            if command['action']=='regenerate' and isinstance(error,asyncio.TimeoutError):
                result=commands.result(command['id']) or {}
                stage=(result.get('result') or {}).get('progress',{}).get('stage')
                if stage=='generating':error=web_action_errors.SummaryPreparationError(error)
            message=web_action_errors.message(command['action'],error)
            commands.finish(command['id'],'error',{'error':message})


def recover_worker(worker):
    interrupted=commands.recover(worker)
    if worker in {'all','summary'}:
        # Cross-database recovery is repeatable if restart occurred between writes.
        with commands.connect() as db:
            interrupted=[dict(row) for row in db.execute("SELECT id,action,payload FROM commands WHERE action='regenerate' AND state IN ('error','done')")]
    for command in interrupted:
        if command['action']!='regenerate':continue
        ident=json.loads(command['payload']).get('material_id')
        with store._connect() as db:
            db.execute("""UPDATE materials SET generation_state='attention',failure_stage='protocol_interrupted',updated_at=?
                WHERE id=? AND generation_state='generating' AND generation_nonce=?""",
                (int(time.time()),ident,'web:summary:'+command['id']))
