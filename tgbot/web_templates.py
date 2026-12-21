"""Editable summary styles, separate from the paused report-schema rollout."""
import contextvars
import hashlib
import re
import time
import xml.etree.ElementTree as ET
from urllib.parse import unquote,urlsplit
import identity
import nextcloud_objects as nc
import project_folders as folders
import web_commands as commands

FOLDER='Транскрибатор_настройки/Шаблоны суммаризации'
def folder():
    import app_settings
    return app_settings.path('templates')
DEFAULT='По умолчанию'
active_prompt=contextvars.ContextVar('summary_style',default='')
active_format=contextvars.ContextVar('summary_format',default='')
active_participants=contextvars.ContextVar('summary_participants',default=())

def initialize():
    with commands.connect() as db:
        db.execute('CREATE TABLE IF NOT EXISTS summary_styles(material_id TEXT PRIMARY KEY,name TEXT NOT NULL)')

def valid(name):
    if not isinstance(name,str) or not re.fullmatch(r'[\wА-Яа-яЁё ()—-]{1,60}',name):
        raise ValueError('Название шаблона: до 60 букв, цифр, пробелов или дефисов.')
    return name

async def read(name):
    valid(name)
    with identity.service_scope():
        status,raw,headers=await nc._request('GET',folders.path(folder()+'/'+name+'.md'),expected=(200,404),include_headers=True,response_limit=60000)
    if status==404: raise ValueError('Шаблон не найден в Nextcloud.')
    text=raw.decode('utf-8')
    return {'name':name,'text':text,'version':hashlib.sha256(text.encode()).hexdigest(),'etag':next((v for k,v in headers.items() if k.lower()=='etag'),None)}

async def catalog():
    with identity.service_scope():
        status,raw=await nc._request('PROPFIND',folders.path(folder()),extra_headers={'Depth':'1'},expected=(207,404),response_limit=300000)
    if status==404: return []
    result=[]
    for row in ET.fromstring(raw).findall('{DAV:}response'):
        name=unquote(urlsplit(row.findtext('{DAV:}href') or '').path).rstrip('/').rsplit('/',1)[-1]
        if name.endswith('.md') and name!='Инструкция.md':
            try:result.append(valid(name[:-3]))
            except ValueError:pass
    return sorted(set(result),key=lambda n:(n!=DEFAULT,n.casefold()))

def selected(item):
    initialize()
    with commands.connect() as db:
        row=db.execute('SELECT name FROM summary_styles WHERE material_id=?',(item['id'],)).fetchone()
    return row[0] if row else DEFAULT

async def choose(item,name):
    if name not in await catalog(): raise ValueError('Выберите существующий шаблон.')
    if item['generation_state']=='generating': raise ValueError('Дождитесь завершения суммаризации.')
    initialize()
    with commands.connect() as db:
        db.execute('INSERT OR REPLACE INTO summary_styles VALUES(?,?)',(item['id'],name))
    return {'message':('Шаблон сохранён. Нажмите «Переделать суммаризацию».' if item.get('protocol_text') else 'Шаблон сохранён. Нажмите «Создать протокол».'),'selected':name}

async def write(value):
    name=valid(value['name']);text=str(value.get('text','')).strip()
    if not text or len(text)>20000: raise ValueError('Промпт должен содержать от 1 до 20000 символов.')
    current=await read(name)
    if current['version']!=value.get('version') or not current['etag']:
        raise ValueError('Шаблон изменился. Откройте его заново.')
    history(current,'edit')
    with identity.service_scope():
        await nc._request('PUT',folders.path(folder()+'/'+name+'.md'),data=text.encode(),extra_headers={'If-Match':current['etag'],'Content-Type':'text/markdown; charset=utf-8'},expected=(204,201))
    return await read(name)

def history(current,operation):
    with commands.connect() as db:
        db.execute('CREATE TABLE IF NOT EXISTS summary_style_history(id INTEGER PRIMARY KEY,name TEXT,text TEXT,version TEXT,operation TEXT,created INTEGER)')
        db.execute('INSERT INTO summary_style_history(name,text,version,operation,created) VALUES(?,?,?,?,?)',(current['name'],current['text'],current['version'],operation,int(time.time())))

async def create(value):
    name=valid(value.get('name'));text=value.get('text')
    if not isinstance(text,str) or not text.strip() or len(text)>20000:raise ValueError('Промпт должен содержать от 1 до 20000 символов.')
    if name in await catalog():raise ValueError('Такой шаблон уже существует. Выберите другое название.')
    with identity.service_scope():
        await nc._request('MKCOL',folders.path(folder()),expected=(201,405))
        await nc._request('PUT',folders.path(folder()+'/'+name+'.md'),data=text.strip().encode(),extra_headers={'If-None-Match':'*','Content-Type':'text/markdown; charset=utf-8'},expected=(201,))
    return await read(name)

async def remove(value):
    name=valid(value.get('name'))
    if name==DEFAULT:raise ValueError('Шаблон «По умолчанию» нужен для встреч без выбранного шаблона. Его можно редактировать или копировать.')
    if value.get('confirmation')!=name:raise ValueError('Подтвердите удаление точным названием шаблона.')
    current=await read(name)
    if not current['etag'] or current['version']!=value.get('version'):raise ValueError('Шаблон изменился. Откройте свежую версию.')
    history(current,'delete')
    with identity.service_scope():await nc._request('DELETE',folders.path(folder()+'/'+name+'.md'),extra_headers={'If-Match':current['etag']},expected=(204,))
    initialize()
    with commands.connect() as db:db.execute('UPDATE summary_styles SET name=? WHERE name=?',(DEFAULT,name))
    return {'templates':await catalog(),'message':'Шаблон удалён. Готовые протоколы сохранены; для будущей обработки выбран шаблон по умолчанию.'}

async def rename(value):
    name=valid(value.get('name'));target=valid(value.get('new_name'))
    if name==DEFAULT:raise ValueError('Системный шаблон «По умолчанию» нельзя переименовать. Создайте копию.')
    if target==name:raise ValueError('Укажите новое название.')
    if target in await catalog():raise ValueError('Такое название уже занято.')
    current=await read(name)
    if not current['etag'] or current['version']!=value.get('version'):raise ValueError('Шаблон изменился. Откройте свежую версию.')
    history(current,'rename:'+target)
    with identity.service_scope():
        destination=identity.credentials().base+folders.path(folder()+'/'+target+'.md')
        await nc._request('MOVE',folders.path(folder()+'/'+name+'.md'),extra_headers={'If-Match':current['etag'],'Destination':destination,'Overwrite':'F'},expected=(201,204))
    initialize()
    with commands.connect() as db:db.execute('UPDATE summary_styles SET name=? WHERE name=?',(target,name))
    return await read(target)

async def generate(backend,item):
    name=selected(item)
    try: prompt=(await read(name))['text']
    except ValueError:
        if name!=DEFAULT: raise
        prompt=''
    import weekly_status
    roster=()
    if name in weekly_status.PROFILES:
        import web_workflow
        ids=web_workflow.participant_ids(item)
        roster=tuple((await web_workflow.names(ids)).values()) if ids else ()
    token=active_prompt.set(prompt)
    format_token=active_format.set(weekly_status.PROFILES[name]['kind'] if name in weekly_status.PROFILES else '')
    participant_token=active_participants.set(roster)
    try:
        import meeting_record
        if meeting_record.kind_of(prompt):
            draft,usage=await meeting_record.generate(item,prompt)
        else:
            draft,usage=await backend.create_meeting_draft(item['checked_text'],recorded_at=item['created_at'])
        import protocol_history,openai_pipeline
        metadata={'name':name,'prompt_hash':hashlib.sha256(prompt.encode()).hexdigest(),'generated_at':int(time.time()),'manual':False}
        draft['_summary_template']=metadata
        protocol_history.record(item['id'],openai_pipeline.render_recording_summary(draft),metadata)
        return draft,usage
    finally:
        active_format.reset(format_token)
        active_participants.reset(participant_token)
        active_prompt.reset(token)
