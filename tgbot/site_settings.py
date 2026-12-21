"""Admin settings with optimistic versions and a Nextcloud source document."""
import hashlib,json,re,time,xml.etree.ElementTree as ET
import app_settings as effective
import web_commands as commands
import identity,nextcloud_objects as nc,project_folders as folders

DOCUMENT='Транскрибатор_настройки/Настройки сайта.json'
def initialize():
    with commands.connect() as db:
        db.execute('CREATE TABLE IF NOT EXISTS site_settings(id INTEGER PRIMARY KEY CHECK(id=1),value TEXT NOT NULL,version TEXT NOT NULL,updated INTEGER NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS site_settings_history(id INTEGER PRIMARY KEY,value TEXT NOT NULL,version TEXT NOT NULL,created INTEGER NOT NULL)')

        db.execute('CREATE TABLE IF NOT EXISTS site_settings_events(event INTEGER PRIMARY KEY, actor TEXT, actor_id TEXT, restored INTEGER)')

def digest(value):return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
def valid_path(value):
    if not isinstance(value,str) or not value.strip() or len(value)>400 or value!=value.strip() or value.startswith('/') or re.search(r'[\\:*?"<>|\x00-\x1f\x7f]',value) or any(p in {'','.','..'} for p in value.split('/')):
        raise ValueError('Укажите относительный путь Nextcloud без начального /, пустых частей и ..')
    if len(value.split('/'))<2:raise ValueError('Выберите отдельную подпапку, а не корень хранилища.')
    return value

def validate(value):
    if not isinstance(value,dict) or set(value)!={'paths','recording','processing','speakers','interface'}:raise ValueError('Некорректный набор настроек.')
    if not isinstance(value['paths'],dict) or set(value['paths'])!={'recordings','templates'}:raise ValueError('Некорректные пути.')
    speakers=value['speakers']
    if not isinstance(speakers,dict) or set(speakers)!=set(effective.PREFERENCES['speakers']) or any(type(v) is not bool for v in speakers.values()):
        raise ValueError('Проверьте параметры спикеров.')
    ui=value['interface']
    if (not isinstance(ui,dict) or set(ui)!=set(effective.PREFERENCES['interface'])
            or type(ui['page_size']) is not int or ui['page_size'] not in (10,20,50)
            or ui['first_tab'] not in ('auto','raw_text','checked_text','protocol_text')):
        raise ValueError('Проверьте параметры интерфейса.')
    paths={k:valid_path(v) for k,v in value['paths'].items()}
    if paths['recordings']==paths['templates'] or any(a.startswith(b+'/') for a,b in [(paths['recordings'],paths['templates']),(paths['templates'],paths['recordings'])]):raise ValueError('Папки встреч и шаблонов должны быть раздельными.')
    ranges={'recording':{'wait_for_people_seconds':(60,1800),'leave_empty_seconds':(30,300),'max_seconds':(300,14400)},'processing':{'max_seconds':(600,28800)}}
    for section,fields in ranges.items():
        if not isinstance(value[section],dict) or set(value[section])!=set(fields):raise ValueError('Некорректные параметры '+section)
        for key,(a,b) in fields.items():
            if type(value[section][key]) is not int or not a<=value[section][key]<=b:raise ValueError(f'Параметр {key}: допустимо от {a} до {b} секунд.')
    if value['processing']['max_seconds']<value['recording']['max_seconds']+60:raise ValueError('Предел обработки должен быть хотя бы на минуту больше предела записи.')
    if value['recording']['max_seconds']<value['recording']['wait_for_people_seconds']+60:raise ValueError('Максимальная запись должна быть хотя бы на минуту длиннее ожидания первого участника.')
    return dict(value,paths=paths)

async def remote():
    with identity.service_scope():status,raw,headers=await nc._request('GET',folders.path(DOCUMENT),expected=(200,404),include_headers=True,response_limit=60000)
    if status==404:return None,None
    return json.loads(raw),next((v for k,v in headers.items() if k.lower()=='etag'),None)

def visible(value):
    return {key:dict(value.get(key,effective.PREFERENCES.get(key,{})))
            for key in ('paths','recording','processing','speakers','interface')}

def changes(before,after):
    a,b=visible(before),visible(after)
    return [[section,key,old,b[section][key]] for section,fields in a.items()
            for key,old in fields.items() if old!=b[section][key]]

def history(page=1):
    if type(page)!=int or not 1<=page<=1000000:raise ValueError('Некорректная страница истории.')
    initialize()
    with commands.connect() as db:
        db.execute('BEGIN')
        current=effective.read()
        total=db.execute('SELECT count(*) FROM site_settings_history').fetchone()[0]
        pages=max(1,(total+4)//5)
        page=min(page,pages)
        rows=db.execute("""SELECT h.*,m.actor,m.restored FROM site_settings_history h
            LEFT JOIN site_settings_events m ON m.event=h.id ORDER BY h.id DESC LIMIT 6 OFFSET ?""",
            (max(0,(page-1)*5-1),)).fetchall()
    after=json.loads(rows.pop(0)['value']) if page>1 else current
    items=[]
    for row in rows[:5]:
        old=json.loads(row['value'])
        items.append(dict(id=row['id'],created=row['created'],actor=row['actor'],restored=row['restored'],
                          changes=changes(old,after),preview=changes(current,old)))
        after=old
    return dict(items=items,total=total,page=page,pages=pages,version=digest(current))

async def editor():
    initialize();value=effective.read()
    return {'settings':visible(value),'version':digest(value),'storage':DOCUMENT,'applies_to':'new recordings; existing material paths retained'}

async def save(value):
    initialize();current=effective.read()
    if value.get('version')!=digest(current):raise ValueError('Настройки изменились. Обновите страницу перед сохранением.')
    restored=value.get('restore')
    if 'restore' in value:
        if type(restored)!=int or not 0<restored<2**63 or 'settings' in value:raise ValueError('Некорректная версия.')
        with commands.connect() as db:
            row=db.execute('SELECT value,version FROM site_settings_history WHERE id=?',(restored,)).fetchone()
        if not row or digest(json.loads(row['value']))!=row['version']:raise ValueError('Версия недоступна.')
        data=validate(visible(json.loads(row['value'])))
    else:
        data=validate(value.get('settings'))
    if visible(current)==data:return dict(await editor(),message='Эти настройки уже действуют.')
    data['recording_roots']=list(dict.fromkeys([*current.get('recording_roots',[]),current['paths']['recordings'],data['paths']['recordings']]))
    target=data['paths']['recordings']
    for previous in effective.recording_roots():
        if target!=previous and (target.startswith(previous+'/') or previous.startswith(target+'/')):raise ValueError('Новая папка встреч должна быть отдельной от прежних папок, а не их вложенной или родительской папкой.')
    # Folder existence and a usable fallback template are verified before any
    # activation. Old files are never moved as a side effect of a path setting.
    with identity.service_scope():
        for target in data['paths'].values():
            status,raw=await nc._request('PROPFIND',folders.path(target),extra_headers={'Depth':'0'},expected=(207,404),response_limit=60000)
            if status!=207:raise ValueError('Папка не найдена в Nextcloud: '+target)
            if not any(ps.find('{DAV:}prop/{DAV:}resourcetype/{DAV:}collection') is not None and ' 200 ' in (ps.findtext('{DAV:}status') or '') for ps in ET.fromstring(raw).findall('.//{DAV:}propstat')):raise ValueError('Путь должен указывать на папку.')
        status,_=await nc._request('GET',folders.path(data['paths']['templates']+'/По умолчанию.md'),expected=(200,404),response_limit=60000)
        if status!=200:raise ValueError('В папке шаблонов должен быть файл «По умолчанию.md». Сначала скопируйте туда шаблоны через Nextcloud.')
    if data['paths']['templates']!=current['paths']['templates']:
        import web_templates
        missing=[]
        with identity.service_scope():
            for name in await web_templates.catalog():
                status,_=await nc._request('GET',folders.path(data['paths']['templates']+'/'+name+'.md'),expected=(200,404),response_limit=60000)
                if status!=200:missing.append(name)
        if missing:raise ValueError('Сначала скопируйте в новую папку действующие шаблоны: '+', '.join(missing[:10]))
    saved,etag=await remote()
    if saved is not None and saved!=current and saved!=data:raise ValueError('Файл настроек изменён в Nextcloud. Нужна проверка администратором перед перезаписью.')
    if saved!=data:
        headers={'Content-Type':'application/json; charset=utf-8',**({'If-Match':etag} if etag else {'If-None-Match':'*'})}
        with identity.service_scope():await nc._request('PUT',folders.path(DOCUMENT),data=json.dumps(data,ensure_ascii=False,indent=2).encode(),extra_headers=headers,expected=(201,204))
        confirmed,_=await remote()
        if confirmed!=data:raise ValueError('Nextcloud не подтвердил новые настройки. Применение остановлено.')
    with commands.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        previous=db.execute('SELECT value FROM site_settings WHERE id=1').fetchone()
        if previous and digest(json.loads(previous[0]))!=value['version']:raise ValueError('Настройки изменились во время сохранения. Нужна сверка сохранённого файла.')
        event=db.execute('INSERT INTO site_settings_history(value,version,created) VALUES(?,?,?)',(json.dumps(current,ensure_ascii=False),digest(current),int(time.time())))
        import web_access
        actor=web_access.current.get() or {}
        db.execute('INSERT INTO site_settings_events VALUES(?,?,?,?)',
                   (event.lastrowid,actor.get('name'),actor.get('id'),restored))
        db.execute('INSERT OR REPLACE INTO site_settings VALUES(1,?,?,?)',(json.dumps(data,ensure_ascii=False),digest(data),int(time.time())))
    return dict(await editor(),message='Настройки сохранены. Новые пути применяются к новым встречам; прежние материалы остаются на месте.')
