"""Explicit web publication: one original and tracked reference pages, no token in previews."""
import asyncio
import json
import re
import secrets
import time
from datetime import datetime
from zoneinfo import ZoneInfo
import aiohttp
import bookstack_publish as bs
import bookstack_access as access
import workflow_store as store
import web_commands as commands

_lock=asyncio.Lock()

def initialize():
    bs.initialize()
    with store._connect() as db:
        db.execute('''CREATE TABLE IF NOT EXISTS web_bookstack_links(
            material_id TEXT NOT NULL,book_id INTEGER NOT NULL,chapter_id INTEGER NOT NULL,
            state TEXT NOT NULL,page_id INTEGER,url TEXT,digest TEXT,updated INTEGER NOT NULL,
            PRIMARY KEY(material_id,book_id,chapter_id))''')

def session():
    return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25),trust_env=False)

async def listing(client,config,kind,**filters):
    rows=[]
    for offset in range(0,10000,100):
        result=await bs.request(client,config,'GET',kind,params={'count':100,'offset':offset,'sort':'+id',**filters})
        page=result.get('data')
        if not isinstance(page,list):raise ValueError('BookStack вернул неверный каталог.')
        rows.extend(page)
        if len(rows)>=result.get('total',len(rows)) or not page:return rows
    raise ValueError('Каталог BookStack слишком большой.')

async def catalogue(author,book_id=None):
    import bookstack_policy as policy
    return await policy.catalogue(author,{'book_id':book_id} if book_id is not None else {})


def saved_links(ident):
    initialize()
    with store._connect() as db:
        return [dict(r) for r in db.execute('SELECT * FROM web_bookstack_links WHERE material_id=? ORDER BY book_id,chapter_id',(ident,))]

def title_for(item):
    title=re.sub(r'^Телемост\s*[·—]\s*','',item['source_name']).strip()
    stamp=datetime.fromtimestamp(item['created_at'],ZoneInfo('Europe/Moscow'))
    if title in {'Входящие','Встречи','Телемост','Внеплановая встреча'}:return 'Встреча — '+stamp.strftime('%d.%m.%Y %H:%M')
    return stamp.strftime('%d.%m.%Y %H:%M')+' — '+title

async def state(item,author):
    await access.require_admin(author,material_id=item['id'])
    initialize()
    config=await bs.prepare_destination(item['id'],item)
    import bookstack_rules
    suggestion=await bookstack_rules.recommend(item)
    return {'title':title_for(item),'project':bs.project_for(item),'url':bs.published_url(item['id']),
            'original_book_id':config['book_id'],'original_book_name':config.get('original_book_name',bs.BOOK),
            'original_chapter_id':config.get('chapter_id'),'suggestion':suggestion,'links':saved_links(item['id'])}

async def target(client,config,book_id,chapter_id,inv=None):
    book_id=int(book_id);chapter_id=int(chapter_id or 0)
    if book_id<=0 or chapter_id<0:raise ValueError('Выберите книгу и главу из списка.')
    book=await bs.request(client,config,'GET',f'books/{book_id}')
    if book.get('id')!=book_id:raise ValueError('Книга не подтверждена.')
    chapter=None
    if chapter_id:
        chapter=await bs.request(client,config,'GET',f'chapters/{chapter_id}')
        if chapter.get('book_id')!=book_id:raise ValueError('Глава не принадлежит выбранной книге.')
    import bookstack_policy as policy
    inv=inv if inv is not None else await policy.inventory(client,config)
    policy.allow_place(inv,config,book_id,chapter)
    return {'book_id':book_id,'book_name':book['name'],'chapter_id':chapter_id,
            'chapter_name':chapter['name'] if chapter else 'Без главы',
            'shelf_name':' / '.join(s['name'] for s in inv['shelves'] if book_id in s['book_ids'])}

async def preview(item,value,author):
    import web_workflow as web
    await access.require_admin(author,material_id=item['id'])
    if item['generation_state']!='done' or not item.get('protocol_text'):raise ValueError('Дождитесь готовности протокола.')
    snap=await web.snapshot(item)
    title=' '.join(str(value.get('title','')).split())
    if not title or len(title)>240:raise ValueError('Введите название страницы до 240 символов.')
    body=snap['text'].strip()
    if '# Протокол встречи' in body:body=body[body.index('# Протокол встречи'):]
    body=re.split(r'(?m)^## (?:База знаний|Действия с итогами)\s*$',body)[0].strip()
    import identity,project_folders
    folder=item.get('storage_folder') or ''
    import app_settings
    configured_root=app_settings.root_for_folder(folder)
    if configured_root:
        project_name=folder[len(configured_root)+1:].split('/')[0]
        project=next((p for p in await project_folders.catalogue() if p['title']==project_name),None)
        if project:
            link=identity.server_url().rstrip('/')+'/f/'+str(project['id'])
            if link not in body:body+='\n\n## Материалы\n\n[Папка проекта в Nextcloud]('+link+')'
    if not body or len(body.encode())>65536:raise ValueError('Протокол пустой или слишком большой для публикации.')
    config=dict(await bs.prepare_destination(item['id'],item))
    anchor=dict(bs.connection())
    desired_book=int(value.get('original_book_id') or anchor['book_id'])
    if config.get('page_id') and desired_book!=config['book_id']:
        raise ValueError('Оригинал уже опубликован в другой книге. Сохраните его размещение; автоматический перенос между книгами не выполняется.')
    chapter=int(value.get('chapter_id',0))
    refs=value.get('references',[])
    if not isinstance(refs,list) or len(refs)>8:raise ValueError('Можно выбрать до восьми дополнительных мест.')
    planned=[];keys=set();previous_text=''
    old_links={(r['book_id'],r['chapter_id']):r for r in saved_links(item['id'])}
    async with session() as client:
        import bookstack_policy as policy
        inv=await policy.inventory(client,anchor)
        policy.allow_book(inv,anchor,desired_book)
        if desired_book!=anchor['book_id']:
            original=await target(client,anchor,desired_book,chapter,inv)
            config.update(book_id=desired_book,chapter_id=chapter or None,project_name=None,original_book_name=original['book_name'])
        else:config.update(book_id=anchor['book_id'],original_book_name=bs.BOOK)
        if desired_book!=anchor['book_id']:pass
        elif chapter==-1:
            config.update(chapter_id=None,project_name=bs.project_for(item))
            original={'book_name':bs.BOOK,'chapter_name':config['project_name']+' (найти или создать)'}
        else:
            original=await target(client,config,config['book_id'],chapter,inv)
            config.update(chapter_id=chapter or None,project_name=None)
        if config.get('page_id'):
            remote=await bs.request(client,config,'GET',f"pages/{config['page_id']}")
            previous_text=remote.get('markdown') or ''
        for spec in refs:
            mode=spec.get('mode','link')
            if mode not in {'link','include'}:raise ValueError('Выберите встроенный текст или ссылку.')
            place=await target(client,anchor,spec['book_id'],spec.get('chapter_id',0),inv)
            place['mode']=mode
            key=(place['book_id'],place['chapter_id'])
            if place['book_id']==config['book_id'] or key in keys:raise ValueError('Не повторяйте место публикации и не выбирайте книгу оригинала для ссылки.')
            keys.add(key)
            old=old_links.get(key)
            if old:
                if old['state']!='published':raise ValueError('Прежнее создание ссылки не подтверждено. Администратору нужно проверить BookStack.')
                remote=await bs.request(client,config,'GET',f"pages/{old['page_id']}")
                if remote.get('book_id')!=key[0] or int(remote.get('chapter_id') or 0)!=key[1]:raise ValueError('Ссылка перемещена в BookStack. Проверьте назначение.')
                place.update(page_id=old['page_id'],page_version=remote.get('updated_at'))
            planned.append(place)
    public={k:config.get(k) for k in ['book_id','chapter_id','project_name','page_id','page_version','original_book_name']}
    token=secrets.token_hex(16)
    payload={'kind':'bookstack','version':snap['version'],'folder':item.get('storage_folder'),'source_name':item['source_name'],
             'title':title,'body':body,'config':public,'references':planned}
    with commands.connect() as db:
        db.execute('INSERT INTO previews(id,material_id,fingerprint,payload,created) VALUES(?,?,?,?,?)',
                   (token,item['id'],web.digest(json.dumps(payload,sort_keys=True)),json.dumps(payload),int(time.time())))
    return {'token':token,'title':title,'text':body,'previous_text':previous_text,'original':original,
            'updating':bool(config.get('page_id')),'references':planned,
            'message':('Обновим оригинал' if config.get('page_id') else 'Создадим один оригинал')+f' и создадим или обновим дополнительные страницы: {len(planned)}.'}

def reference_body(config,mode,url):
    body='Полный протокол встречи находится в книге «'+config.get('original_book_name',bs.BOOK)+'».\n\n[Открыть основную страницу]('+url+')'
    if mode=='include':
        match=re.fullmatch(re.escape(bs.BASE.rstrip('/'))+r'/link/([1-9][0-9]*)',url)
        if not match:raise ValueError('Не удалось подтвердить ID основной страницы для включения текста.')
        body+='\n\n{{@'+match[1]+'}}'
    elif mode!='link':raise ValueError('Неизвестный способ отображения протокола.')
    return body

async def reference(client,config,ident,place,title,url):
    import web_workflow as web
    await target(client,bs.connection(),place['book_id'],place['chapter_id'])
    key=(ident,place['book_id'],place['chapter_id'])
    body=reference_body(config,place.get('mode','link'),url)
    digest=web.digest(title+'\0'+body)
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        old=db.execute('SELECT * FROM web_bookstack_links WHERE material_id=? AND book_id=? AND chapter_id=?',key).fetchone()
        if old and old['state']!='published':raise ValueError('Результат прежнего создания ссылки не подтверждён; повтор заблокирован.')
        if old and old['page_id']!=place.get('page_id'):raise ValueError('Ссылка изменилась. Нужен новый предпросмотр.')
    if old:
        remote=await bs.request(client,config,'GET',f"pages/{old['page_id']}")
        if remote.get('updated_at')!=place.get('page_version') or remote.get('book_id')!=place['book_id'] or int(remote.get('chapter_id') or 0)!=place['chapter_id']:
            raise ValueError('Страница со ссылкой изменилась. Откройте новый предпросмотр.')
        if old['digest']==digest:return old['url']
    with store._connect() as db:
        db.execute('INSERT OR REPLACE INTO web_bookstack_links VALUES(?,?,?,\'publishing\',?,?,?,?)',
                   (*key,old['page_id'] if old else None,old['url'] if old else None,digest,int(time.time())))
    attempted=False
    try:
        parent={'chapter_id':place['chapter_id']} if place['chapter_id'] else {'book_id':place['book_id']}
        attempted=True
        page=await bs.request(client,config,'PUT' if old else 'POST',f"pages/{old['page_id']}" if old else 'pages',payload={**parent,'name':title,'markdown':body})
        pid=page.get('id')
        if type(pid)is not int or pid<=0 or page.get('book_id')!=place['book_id'] or int(page.get('chapter_id') or 0)!=place['chapter_id'] or (old and pid!=old['page_id']):
            raise ValueError('BookStack не подтвердил страницу со ссылкой.')
        result=bs.BASE+'/link/'+str(pid)
        with store._connect() as db:db.execute("UPDATE web_bookstack_links SET state='published',page_id=?,url=?,updated=? WHERE material_id=? AND book_id=? AND chapter_id=?",(pid,result,int(time.time()),*key))
        return result
    except BaseException as error:
        rejected=isinstance(error,bs.RequestRejected) and 400<=error.status<500 and error.status!=408
        with store._connect() as db:
            if not attempted or rejected:
                if old:db.execute("UPDATE web_bookstack_links SET state='published',digest=? WHERE material_id=? AND book_id=? AND chapter_id=?",(old['digest'],*key))
                else:db.execute('DELETE FROM web_bookstack_links WHERE material_id=? AND book_id=? AND chapter_id=?',key)
            else:db.execute("UPDATE web_bookstack_links SET state='attention' WHERE material_id=? AND book_id=? AND chapter_id=?",key)
        raise

async def confirm(item,token,author):
    import web_workflow as web
    await access.require_admin(author,material_id=item['id'])
    initialize()
    async with _lock:
        with commands.connect() as db:
            row=db.execute('SELECT * FROM previews WHERE id=? AND material_id=? AND used=0 AND created>?',(token,item['id'],int(time.time())-900)).fetchone()
        if not row:raise ValueError('Предпросмотр истёк или уже подтверждён.')
        value=json.loads(row['payload'])
        if value.get('kind')!='bookstack':raise ValueError('Неверный тип подтверждения.')
        current=await web.snapshot(web.material(item['id']))
        fresh=web.material(item['id'])
        if value['version']!=current['version'] or value['folder']!=fresh.get('storage_folder') or value['source_name']!=fresh['source_name']:
            raise ValueError('Итоги или проект изменились. Откройте новый предпросмотр.')
        config=bs.connection() | value['config']
        async with session() as client:
            import bookstack_policy as policy
            anchor=bs.connection()
            inv=await policy.inventory(client,anchor)
            policy.allow_book(inv,anchor,config['book_id'])
            if config['book_id']!=anchor['book_id']:await target(client,anchor,config['book_id'],config['chapter_id'],inv)
            await bs.verify_book(client,config)
            if config.get('page_id'):
                remote=await bs.request(client,config,'GET',f"pages/{config['page_id']}")
                if remote.get('updated_at')!=config.get('page_version'):raise ValueError('Оригинал в BookStack изменился. Откройте новый предпросмотр.')
            for place in value['references']:await target(client,anchor,place['book_id'],place['chapter_id'],inv)
        with commands.connect() as db:
            if db.execute('UPDATE previews SET used=1 WHERE id=? AND used=0',(token,)).rowcount!=1:raise ValueError('Подтверждение уже использовано.')
        url=await bs.publish(item['id'],value['title'],value['body'],config,bs.digest_for(value['title'],value['body'],config),author=author)
        results=[]
        async with session() as client:
            for place in value['references']:
                try:
                    link=await reference(client,config,item['id'],place,value['title'],url)
                    results.append({'book':place['book_name'],'chapter':place['chapter_name'],'url':link,'ok':True})
                except Exception as error:
                    results.append({'book':place['book_name'],'chapter':place['chapter_name'],'ok':False,
                                    'error':str(error) if isinstance(error,ValueError) else 'Результат не подтверждён. Проверьте BookStack перед повтором.'})
        return {'url':url,'references':results,'message':'Оригинал протокола опубликован.','partial':any(not r['ok'] for r in results)}
