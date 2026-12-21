"""Fresh, fail-closed destination rules shared by catalogue and publication."""
import json
import hashlib
import identity
import nextcloud_objects as nc
import project_folders as folders
import bookstack_publish as bs

FOLDER='Транскрибатор_настройки/BookStack'
FILE='Назначения.json'
DEFAULT={'allowed_shelf_ids':[45,64],'archive_shelf_ids':[77],
         'meeting_chapter_names':['Записи встреч','Встречи и записи','Протоколы встреч'],
         'new_chapter_name':'Записи встреч'}

def norm(s):return ' '.join(str(s).casefold().split())

def parse(raw):
    try:v=json.loads(raw)
    except (ValueError,UnicodeError):raise ValueError('Исправьте JSON настроек BookStack в Nextcloud.')
    for key in ('allowed_shelf_ids','archive_shelf_ids'):
        if not isinstance(v.get(key),list) or any(type(i)is not int or i<=0 for i in v[key]):raise ValueError('В настройках BookStack нужны списки положительных ID полок.')
    v.setdefault('all_non_archive_books',False)
    if type(v['all_non_archive_books']) is not bool:raise ValueError('Поле all_non_archive_books должно быть true или false.')
    for key in ('hidden_book_ids','only_book_ids','allowed_book_ids'):
        v.setdefault(key,[])
        if not isinstance(v[key],list) or any(type(i)is not int or i<=0 for i in v[key]):raise ValueError('Список книг должен содержать положительные ID.')
    names=v.get('meeting_chapter_names')
    if not isinstance(names,list) or not names or any(not isinstance(x,str) or not x.strip() or len(x)>100 for x in names):raise ValueError('Укажите названия глав встреч в настройках BookStack.')
    if v.get('new_chapter_name') not in names:raise ValueError('Название новой главы должно входить в список глав встреч.')
    return v

async def read():
    with identity.service_scope():
        status,raw=await nc._request('GET',folders.path(FOLDER+'/'+FILE),expected=(200,404),response_limit=20000)
    if status==404:raise ValueError('Не найден файл настроек BookStack: '+FOLDER+'/'+FILE)
    return parse(raw)

async def update_allowances(*, add_books=(), remove_books=(), chapter_names=()):
    """Merge only management-owned additions/removals, preserving concurrent edits."""
    with identity.service_scope():
        # A gzip representation has a different ETag; WebDAV If-Match needs the file's identity representation.
        _,raw,headers=await nc._request('GET',folders.path(FOLDER+'/'+FILE),extra_headers={'Accept-Encoding':'identity'},include_headers=True,response_limit=20000)
        rules=parse(raw)
        etag=next((v for k,v in headers.items() if k.lower()=='etag'),None)
        if not etag:raise ValueError('Nextcloud не подтвердил версию настроек каталога.')
        rules['allowed_book_ids']=sorted((set(rules['allowed_book_ids'])|set(add_books))-set(remove_books))
        known={norm(x) for x in rules['meeting_chapter_names']}
        for name in chapter_names:
            if norm(name) not in known:rules['meeting_chapter_names'].append(name);known.add(norm(name))
        await nc._request('PUT',folders.path(FOLDER+'/'+FILE),data=json.dumps(rules,ensure_ascii=False,indent=2).encode(),
            extra_headers={'If-Match':etag,'Content-Type':'application/json'},expected=(201,204))

async def inventory(client,config,*,chapters=True):
    import web_bookstack as web
    rules=await read()
    shelves=await web.listing(client,config,'shelves')
    blocked=set();working=[];books={};memberships={}
    # Every visible shelf must be checked; incomplete archive inspection blocks writes.
    for shelf in shelves:
        row=await bs.request(client,config,'GET','shelves/'+str(int(shelf['id'])))
        members=row.get('books')
        if not isinstance(members,list):raise ValueError('BookStack не подтвердил состав полки.')
        ids={int(b['id']) for b in members}
        for ident in ids:memberships.setdefault(ident,[]).append(int(shelf['id']))
        if shelf['id'] in rules['archive_shelf_ids'] or norm(shelf['name'])=='материалы из рывка':blocked.update(ids)
        if (rules.get('all_non_archive_books') or shelf['id'] in rules['allowed_shelf_ids']) and shelf['id'] not in rules['archive_shelf_ids'] and norm(shelf['name'])!='материалы из рывка':
            working.append({'id':shelf['id'],'name':shelf['name'],'slug':shelf.get('slug',''),'book_ids':sorted(ids)})
            books.update({int(b['id']):dict(b) for b in members})
    # A configured but unreadable archive must never silently become an empty archive.
    visible={s['id'] for s in shelves}
    if not set(rules['archive_shelf_ids']).issubset(visible):raise ValueError('Архивная полка BookStack недоступна для проверки. Публикация заблокирована.')
    # In all-books mode the API is the live source, including shelf-free books.
    # A static allow-list must not hide a new book or override archive exclusions.
    extra=rules.get('allowed_book_ids',[])
    if rules.get('all_non_archive_books'):
        books={int(b['id']):dict(b) for b in await web.listing(client,config,'books')}
    elif extra:
        available={int(b['id']):dict(b) for b in await web.listing(client,config,'books')}
        if not set(extra).issubset(available):raise ValueError('Не удалось подтвердить явно разрешённые книги BookStack.')
        books.update({i:available[i] for i in extra})
    blocked.update(rules.get('hidden_book_ids',[]))
    books={i:b for i,b in books.items() if i not in blocked and i!=config['book_id'] and (rules.get('all_non_archive_books') or not rules.get('only_book_ids') or i in rules['only_book_ids'])}
    for s in working:s['book_ids']=[i for i in s['book_ids'] if i in books]
    chapter_rows=await web.listing(client,config,'chapters') if chapters else []
    allowed_names={norm(n) for n in rules['meeting_chapter_names']}
    meeting=[c for c in chapter_rows if c.get('book_id') in books and norm(c.get('name')) in allowed_names]
    return {'rules':rules,'shelves':working,'books':books,'blocked':blocked,'chapters':meeting,'memberships':memberships}

def allow_book(inv,config,book_id):
    if book_id in inv['blocked']:raise ValueError('Эта книга находится на архивной полке. Публикация в неё запрещена.')
    if book_id!=config['book_id'] and book_id not in inv['books']:raise ValueError('Книга не входит в список разрешённых мест публикации.')

async def allow_original(client,config):
    anchor=bs.connection() if config.get('original_book_name') else config
    inv=await inventory(client,anchor,chapters=False)
    allow_book(inv,anchor,config['book_id'])

def allow_place(inv,config,book_id,chapter):
    allow_book(inv,config,book_id)
    if book_id==config['book_id']:return
    if not chapter or norm(chapter.get('name')) not in {norm(n) for n in inv['rules']['meeting_chapter_names']}:
        raise ValueError('Для ссылки выберите главу встреч из настроенного списка.')

async def catalogue(author,value):
    import web_bookstack as web
    await web.access.require_admin(author)
    config=bs.connection()
    async with web.session() as client:
        inv=await inventory(client,config)
        book_id=value.get('book_id')
        if book_id is not None:
            book_id=int(book_id);allow_book(inv,config,book_id)
            book=await bs.request(client,config,'GET','books/'+str(book_id))
            chapters=await web.listing(client,config,'chapters',**{'filter[book_id]':book_id})
            if book_id!=config['book_id']:chapters=[c for c in chapters if norm(c['name']) in {norm(n) for n in inv['rules']['meeting_chapter_names']}]
            return {'book':{'id':book['id'],'name':book['name']},'chapters':[{'id':c['id'],'name':c['name']} for c in chapters],
                    'new_chapter_name':inv['rules']['new_chapter_name']}
        chapters=await web.listing(client,config,'chapters',**{'filter[book_id]':config['book_id']})
    with_chapter={c['book_id'] for c in inv['chapters']}
    return {'original_book':{'id':config['book_id'],'name':bs.BOOK,'shelf_ids':inv.get('memberships',{}).get(config['book_id'],[])},'shelves':inv['shelves'],
            'books':[{'id':i,'name':b['name'],'has_meeting_chapter':i in with_chapter,'shelf_ids':inv.get('memberships',{}).get(i,[])} for i,b in inv['books'].items()],
            'chapters':[{'id':c['id'],'name':c['name']} for c in chapters]}

async def create_chapter(author,value):
    import web_bookstack as web
    await web.access.require_admin(author)
    if value.get('confirm') is not True:raise ValueError('Подтвердите создание главы.')
    config=bs.connection();book_id=int(value['book_id'])
    async with web.session() as client:
        inv=await inventory(client,config,chapters=False);allow_book(inv,config,book_id)
        book=await bs.request(client,config,'GET','books/'+str(book_id))
        title=inv['rules']['new_chapter_name']
        if book['name']!=value.get('book_name') or title!=value.get('chapter_name'):raise ValueError('Назначение изменилось. Обновите выбор книги.')
        ident=await bs.project_chapter(client,config|{'book_id':book_id,'project_name':title})
    return {'id':ident,'name':title}
