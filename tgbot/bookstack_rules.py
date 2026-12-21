"""Editable, literal title routing. Suggestions never publish or create destinations."""
import hashlib,json,re,string
from datetime import datetime
from zoneinfo import ZoneInfo
import bookstack_policy as policy
import identity,nextcloud_objects as nc,project_folders as folders

FILE=policy.FOLDER+'/Правила публикации.json'

def parse(raw):
    if len(raw)>40000:raise ValueError('Файл правил должен быть не больше 40 КБ.')
    try:data=json.loads(raw)
    except (ValueError,UnicodeError):raise ValueError('Исправьте JSON правил публикации.')
    if not isinstance(data,dict) or (type(data.get('version')) is not int or data.get('version')!=1) or not isinstance(data.get('rules'),list) or len(data['rules'])>100:raise ValueError('Нужны version: 1 и список rules (до 100 правил).')
    ids=set()
    for r in data['rules']:
        if not isinstance(r,dict) or not re.fullmatch(r'[a-z0-9_-]{1,60}',str(r.get('id',''))) or r['id'] in ids:raise ValueError('У каждого правила должен быть уникальный id из латинских букв, цифр и дефисов.')
        ids.add(r['id'])
        if type(r.get('enabled')) is not bool or not isinstance(r.get('name'),str) or not 1<=len(r['name'])<=120:raise ValueError('Укажите name и enabled: true/false.')
        if not isinstance(r.get('title_contains'),list) or not 1<=len(r['title_contains'])<=10 or any(not isinstance(x,str) or not x.strip() or len(x)>200 for x in r['title_contains']):raise ValueError('title_contains — непустой список фраз, которые должны встретиться в названии.')
        if type(r.get('book_id')) is not int or r['book_id']<=0 or type(r.get('chapter_id')) is not int or r['chapter_id']<0:raise ValueError('Выберите книгу и главу.')
        if type(r.get('shelf_id',0)) is not int or r.get('shelf_id',0)<0:raise ValueError('Некорректная полка.')
        if r.get('match_mode','contains') not in {'exact','contains'}:raise ValueError('Выберите способ сравнения названия.')
        if r.get('match_mode')=='exact' and len(r['title_contains'])!=1:raise ValueError('Для точного совпадения укажите одно название встречи.')
        if r.get('mode') not in ['full','link']:raise ValueError('mode: full (полный протокол) или link (ссылка).')
        template=r.get('title_template','{date} — {team}')
        if not isinstance(template,str) or not 1<=len(template)<=240:raise ValueError('Название страницы должно быть до 240 символов.')
        try:
            for _,field,spec,conversion in string.Formatter().parse(template):
                if field is not None and (field not in {'date','time','team','title'} or spec or conversion):raise ValueError()
        except ValueError:raise ValueError('В названии допустимы только {date}, {time}, {team}, {title}.')
    return data

def initialize():
    import web_commands as commands
    commands.initialize()
    with commands.connect() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS book_routing_meta(id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, imported_from TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS book_routing_rules(id TEXT PRIMARY KEY, position INTEGER NOT NULL, name TEXT NOT NULL, enabled INTEGER NOT NULL, match_mode TEXT NOT NULL, shelf_id INTEGER NOT NULL, book_id INTEGER NOT NULL, chapter_id INTEGER NOT NULL, mode TEXT NOT NULL, title_template TEXT NOT NULL, book_name TEXT NOT NULL, chapter_name TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS book_routing_phrases(rule_id TEXT NOT NULL, position INTEGER NOT NULL, phrase TEXT NOT NULL, PRIMARY KEY(rule_id,position));
        """)

def store_rows(db,data):
    db.execute('DELETE FROM book_routing_phrases');db.execute('DELETE FROM book_routing_rules')
    for pos,r in enumerate(data['rules']):
        db.execute('INSERT INTO book_routing_rules VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',(r['id'],pos,r['name'],int(r['enabled']),r.get('match_mode','contains'),r.get('shelf_id',0),r['book_id'],r['chapter_id'],r['mode'],r.get('title_template','{date} — {team}'),r.get('book_name',''),r.get('chapter_name','')))
        db.executemany('INSERT INTO book_routing_phrases VALUES(?,?,?)',[(r['id'],i,p) for i,p in enumerate(r['title_contains'])])

async def _database_read():
    import web_commands as commands
    initialize()
    with commands.connect() as db:meta=db.execute('SELECT * FROM book_routing_meta WHERE id=1').fetchone()
    if not meta:
        # One-time import only. Keep the old file intact for rollback.
        with identity.service_scope():status,raw=await nc._request('GET',folders.path(FILE),expected=(200,404),extra_headers={'Accept-Encoding':'identity'},response_limit=60000)
        data=parse(raw) if status==200 else {'version':1,'rules':[]}
        with commands.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM book_routing_meta WHERE id=1').fetchone():
                store_rows(db,data);db.execute('INSERT INTO book_routing_meta VALUES(1,1,?)',(FILE if status==200 else '',))
    with commands.connect() as db:
        meta=db.execute('SELECT * FROM book_routing_meta WHERE id=1').fetchone();rows=db.execute('SELECT * FROM book_routing_rules ORDER BY position').fetchall()
        result=[]
        for row in rows:
            r={k:row[k] for k in ('id','name','match_mode','shelf_id','book_id','chapter_id','mode','title_template','book_name','chapter_name')};r['enabled']=bool(row['enabled'])
            r['title_contains']=[p[0] for p in db.execute('SELECT phrase FROM book_routing_phrases WHERE rule_id=? ORDER BY position',(r['id'],))];result.append(r)
    return {'data':{'version':1,'rules':result},'version':str(meta['revision']),'storage':'database'}

async def read():
    import routing_file
    return await routing_file.read()

async def editor(settings=None):
    import workflow_store as store
    settings=settings or await read()
    with store._connect() as db:items=db.execute("SELECT id,source_name,created_at FROM materials WHERE kind='meeting' ORDER BY created_at DESC LIMIT 500").fetchall()
    def title(item):return re.sub(r'^Телемост\s*[·—]\s*','',item['source_name']).strip()
    return {'version':settings['version'],'rules':settings['data']['rules'],'storage':settings.get('storage','nextcloud'),
            'meetings':[{'id':i['id'],'title':title(i),'date':datetime.fromtimestamp(i['created_at'],ZoneInfo('Europe/Moscow')).strftime('%d.%m.%Y %H:%M')} for i in items]}

def match(item,data):
    title=re.sub(r'^Телемост\s*[·—]\s*','',item['source_name']).strip()
    found=[r for r in data['rules'] if r['enabled'] and (policy.norm(title)==policy.norm(r['title_contains'][0]) if r.get('match_mode')=='exact' else all(policy.norm(p) in policy.norm(title) for p in r['title_contains']))]
    if len(found)!=1:return {'status':'ambiguous' if found else 'none','message':'Подходит несколько правил. Выберите место вручную.' if found else 'Правило не найдено. Выберите место вручную.'}
    r=found[0];stamp=datetime.fromtimestamp(item['created_at'],ZoneInfo('Europe/Moscow'))
    team=title.split('/',1)[1].strip() if '/' in title else title
    page=r.get('title_template','{date} — {team}').format(date=stamp.strftime('%d.%m.%Y'),time=stamp.strftime('%H:%M'),team=team,title=title)
    if not page.strip() or len(page)>240:return {'status':'blocked','message':'Название по правилу получилось слишком длинным. Укажите его вручную.'}
    return {'status':'matched','rule':r,'title':page.strip(),'message':'По правилу «'+r['name']+'»'}

async def place(client,config,inv,r):
    import web_bookstack as web
    if r.get('shelf_id'):
        shelf=next((s for s in inv['shelves'] if s['id']==r['shelf_id']),None)
        if not shelf or r['book_id'] not in shelf['book_ids']:raise ValueError('Книга правила не находится на выбранной рабочей полке.')
    return await web.target(client,config,r['book_id'],r['chapter_id'],inv)

async def recommend(item):
    import web_bookstack as web,bookstack_publish as bs
    try:settings=await read()
    except (ValueError,RuntimeError) as error:return {'status':'blocked','message':'Не удалось прочитать назначения из Nextcloud. Выберите книгу вручную.'}
    result=match(item,settings['data'])
    if result['status']=='matched':
        try:
            config=bs.connection()
            async with web.session() as client:
                inv=await policy.inventory(client,config);result['place']=await place(client,config,inv,result['rule'])
                existing=await bs.request(client,config,'GET','pages',params={'filter[name]':result['title'],'filter[book_id]':result['rule']['book_id'],'count':2})
                if existing.get('data'):
                    stamp=datetime.fromtimestamp(item['created_at'],ZoneInfo('Europe/Moscow'))
                    result['title']+=' — '+stamp.strftime('%H:%M')
        except (ValueError,RuntimeError) as e:return {'status':'blocked','message':'Правило недоступно: '+str(e)+' Выберите место вручную.'}
    return result

async def write(value):
    import web_bookstack as web,bookstack_publish as bs,web_commands as commands
    if not isinstance(value.get('rules'),list):raise ValueError('Откройте обновлённую форму настройки назначений.')
    data=parse(json.dumps({'version':1,'rules':value['rules']},ensure_ascii=False));current=await read()
    if str(value.get('version'))!=current['version']:raise ValueError('Настройки изменились. Закройте и откройте список заново.')
    config=bs.connection()
    async with web.session() as client:
        inv=await policy.inventory(client,config)
        for r in data['rules']:
            if r['enabled']:
                try:target=await place(client,config,inv,r)
                except (ValueError,RuntimeError) as error:raise ValueError('Назначение «'+r['name']+'» недоступно: '+str(error)+' Выберите другую книгу/главу или выключите эту настройку.') from None
                r.update(book_name=target['book_name'],chapter_name=target['chapter_name'])
    import routing_file
    saved=await routing_file.write(data,current)
    return await editor(saved)

async def test(value,item):
    data=parse(json.dumps({'version':1,'rules':[value['rule']]},ensure_ascii=False));result=match(item,data)
    if result['status']=='matched':
        import web_bookstack as web,bookstack_publish as bs
        config=bs.connection()
        async with web.session() as client:
            inv=await policy.inventory(client,config);result['place']=await place(client,config,inv,result['rule'])
    return {k:v for k,v in result.items() if k!='rule'}
