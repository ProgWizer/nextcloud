"""Confirmed book/chapter management; never recursively delete contents."""
import asyncio
import hashlib
import json
import logging
import secrets
import time
from urllib.parse import quote

import bookstack_access as access
import bookstack_policy as policy
import bookstack_publish as bs
import web_bookstack as web
import web_commands as commands

_lock=asyncio.Lock()
OPERATIONS={'create_book','create_chapter','rename_book','rename_chapter','delete_book','delete_chapter'}
LABELS={'create_book':'Создать книгу','create_chapter':'Создать главу','rename_book':'Переименовать книгу',
        'rename_chapter':'Переименовать главу','delete_book':'Удалить пустую книгу','delete_chapter':'Удалить пустую главу'}

def initialize():
    with commands.connect() as db:
        db.execute('''CREATE TABLE IF NOT EXISTS book_management_ops(
            id TEXT PRIMARY KEY, actor TEXT NOT NULL, payload TEXT NOT NULL,
            created INTEGER NOT NULL, state TEXT NOT NULL, result TEXT)''')

def fingerprint(row):
    # Revalidate structure as well as timestamps immediately before a mutation.
    value={k:row.get(k) for k in ('id','name','updated_at','book_id','contents','pages')}
    return hashlib.sha256(json.dumps(value,sort_keys=True).encode()).hexdigest()

def name(value,limit=160):
    text=' '.join(str(value or '').split())
    if not text or len(text)>limit:raise ValueError(f'Введите название до {limit} символов.')
    return text

async def target(client,config,inv,kind,ident):
    row=await bs.request(client,config,'GET',('books/' if kind=='book' else 'chapters/')+str(ident))
    if row.get('id')!=ident:raise ValueError('BookStack не подтвердил выбранный элемент.')
    parent=ident if kind=='book' else int(row['book_id'])
    policy.allow_book(inv,config,parent)
    return row,parent

async def validate(client,config,inv,value):
    op=value['operation'];kind='chapter' if op.endswith('chapter') else 'book'
    if op=='create_book':
        books=await web.listing(client,config,'books')
        if any(policy.norm(b['name'])==policy.norm(value['name']) for b in books):
            raise ValueError('Книга с таким названием уже существует. Проверьте её в BookStack.')
        return None,None
    ident=value['parent_id'] if op=='create_chapter' else value['id']
    row,parent=await target(client,config,inv,'book' if op=='create_chapter' else kind,ident)
    if op in {'rename_book','delete_book'} and ident==config['book_id']:
        raise ValueError('Общая служебная книга защищена от переименования и удаления.')
    if op=='create_chapter' and any(r.get('type')=='chapter' and policy.norm(r['name'])==policy.norm(value['name']) for r in row.get('contents',[])):
        raise ValueError('В этой книге уже есть глава с таким названием.')
    if op.startswith('delete_'):
        contents=row.get('contents') if kind=='book' else row.get('pages')
        if not isinstance(contents,list):raise ValueError('Не удалось подтвердить состав. Удаление запрещено.')
        if contents:raise ValueError('Удалить можно только пустую книгу или главу. Сначала перенесите содержимое в BookStack.')
        import bookstack_rules
        rules=(await bookstack_rules.read())['data']['rules']
        if any(r.get('enabled') and r.get('book_id' if kind=='book' else 'chapter_id')==ident for r in rules):
            raise ValueError('Это место используется правилом публикации. Сначала измените правило.')
        import workflow_store as store
        with store._connect() as db:
            if db.execute("SELECT 1 FROM web_bookstack_links WHERE "+('book_id' if kind=='book' else 'chapter_id')+"=? LIMIT 1",(ident,)).fetchone():
                raise ValueError('Место связано с опубликованными протоколами. Сначала проверьте связанные страницы в BookStack.')
    return row,parent

async def preview(author,value):
    await access.require_admin(author)
    web.initialize();initialize()
    op=value.get('operation')
    if op not in OPERATIONS:raise ValueError('Выберите действие с книгой или главой.')
    v={'operation':op,'id':int(value.get('id') or 0),'parent_id':int(value.get('parent_id') or 0)}
    if not op.startswith('delete_'):v['name']=name(value.get('name'),100 if op.endswith('chapter') else 160)
    if op=='create_book':v['description']=str(value.get('description') or '').strip()[:1900]
    v['meeting_chapter']=value.get('meeting_chapter',op=='create_chapter') is True
    if (op=='create_chapter' and v['parent_id']<=0) or (op.startswith(('delete_','rename_')) and v['id']<=0):
        raise ValueError('Выберите книгу или главу.')
    async with web.session() as client:
        config=bs.connection();inv=await policy.inventory(client,config)
        row,parent=await validate(client,config,inv,v)
    v['before']=fingerprint(row) if row else None;v['old_name']=row['name'] if row else ''
    v['book_id']=parent;v['register_name']=op.endswith('chapter') and (v['meeting_chapter'] or policy.norm(v['old_name']) in {policy.norm(n) for n in inv['rules']['meeting_chapter_names']})
    token=secrets.token_hex(16)
    with commands.connect() as db:
        if op.startswith('create_'):
            pending=db.execute("SELECT payload FROM book_management_ops WHERE state IN ('running','attention','mapping_pending')").fetchall()
            if any(policy.norm(json.loads(r['payload']).get('name'))==policy.norm(v['name']) and json.loads(r['payload'])['operation']==op and json.loads(r['payload']).get('parent_id')==v['parent_id'] for r in pending):
                raise ValueError('Прежнее создание этого элемента не подтверждено. Сначала проверьте результат; повторное создание заблокировано.')
        db.execute('INSERT INTO book_management_ops VALUES(?,?,?,?,?,NULL)',(token,str(author),json.dumps(v),int(time.time()),'preview'))
    return {'token':token,'title':LABELS[op],'name':v.get('name') or v['old_name'],'previous_name':v['old_name'],
            'delete':op.startswith('delete_'),'message':('Будет удалён только пустой элемент. Введите его название для подтверждения.' if op.startswith('delete_') else 'Изменение выполнится в BookStack после подтверждения.')}

async def registry(value,result):
    op=value['operation']
    if op=='create_book':
        async with web.session() as client:
            inv=await policy.inventory(client,bs.connection())
            if result['id'] in inv['blocked']:raise ValueError('Книга оказалась в архиве. Добавление в рабочий каталог запрещено.')
        await policy.update_allowances(add_books=[result['id']])
    elif op=='delete_book':await policy.update_allowances(remove_books=[value['id']])
    elif value['register_name'] and not op.startswith('delete_'):
        await policy.update_allowances(chapter_names=[value['name']])

def save(token,state,result):
    with commands.connect() as db:db.execute('UPDATE book_management_ops SET state=?,result=? WHERE id=?',(state,json.dumps(result),token))

async def pending(author):
    await access.require_admin(author);initialize()
    with commands.connect() as db:
        rows=db.execute("SELECT * FROM book_management_ops WHERE actor=? AND state IN ('mapping_pending','attention','running') ORDER BY created DESC LIMIT 30",(str(author),)).fetchall()
    return {'operations':[{'token':r['id'],'state':r['state'],'title':LABELS[json.loads(r['payload'])['operation']],
             'name':json.loads(r['payload']).get('name') or json.loads(r['payload'])['old_name'],
             'result':json.loads(r['result']) if r['result'] else {}} for r in rows]}

async def confirm(author,value):
    await access.require_admin(author);initialize();token=str(value.get('token') or '')
    async with _lock:
        with commands.connect() as db:row=db.execute('SELECT * FROM book_management_ops WHERE id=? AND actor=?',(token,str(author))).fetchone()
        if not row:raise ValueError('Подтверждение не найдено.')
        v=json.loads(row['payload'])
        if row['state']=='done':return json.loads(row['result'])
        if row['state']=='mapping_pending':
            result=json.loads(row['result']);await registry(v,result);result.update(ok=True,message=result['success_message']);save(token,'done',result);return result
        if row['state']!='preview' or row['created']<time.time()-900:raise ValueError('Подтверждение истекло или результат операции требует проверки. Откройте BookStack перед повтором.')
        if v['operation'].startswith('delete_') and value.get('typed_name')!=v['old_name']:
            raise ValueError('Для удаления введите точное название выбранного элемента.')
        config=bs.connection();op=v['operation'];kind='chapter' if op.endswith('chapter') else 'book'
        async with web.session() as client:
            inv=await policy.inventory(client,config);fresh,parent=await validate(client,config,inv,v)
            if (fingerprint(fresh) if fresh else None)!=v['before']:raise ValueError('Содержимое или название изменилось. Откройте новый предпросмотр.')
            with commands.connect() as db:
                if db.execute("UPDATE book_management_ops SET state='running' WHERE id=? AND state='preview'",(token,)).rowcount!=1:raise ValueError('Подтверждение уже используется.')
            try:
                path=('books' if kind=='book' else 'chapters')
                if op.startswith('create_'):
                    payload={'name':v['name']}
                    if kind=='book':payload['description']=v['description']
                    else:payload['book_id']=parent
                    remote=await bs.request(client,config,'POST',path,payload=payload)
                elif op.startswith('rename_'):remote=await bs.request(client,config,'PUT',path+'/'+str(v['id']),payload={'name':v['name']})
                else:
                    await bs.request(client,config,'DELETE',path+'/'+str(v['id']));remote={'id':v['id'],'name':v['old_name']}
                if type(remote.get('id')) is not int or remote['id']<=0 or remote.get('name')!=(v.get('name') or v['old_name']):
                    raise ValueError('BookStack не подтвердил изменение.')
                if kind=='chapter' and not op.startswith('delete_') and remote.get('book_id')!=parent:
                    raise ValueError('BookStack не подтвердил книгу главы.')
            except BaseException as error:
                rejected=isinstance(error,bs.RequestRejected) and 400<=error.status<500 and error.status!=408
                save(token,'rejected' if rejected else 'attention',{'error':'Изменение не подтверждено. Проверьте BookStack перед повтором.'})
                if isinstance(error,bs.RequestRejected) and error.status==403:
                    raise ValueError('BookStack запретил действие: у служебной учётной записи недостаточно прав на создание, изменение или удаление этого элемента.') from None
                raise
        message=LABELS[op]+': «'+remote['name']+'» — выполнено.'
        result={'ok':True,'id':remote['id'],'name':remote['name'],'kind':kind,'book_id':parent,
                'message':message,'success_message':message,
                'url':None if op.startswith('delete_') else bs.BASE+'/'+('books' if kind=='book' else 'chapters')+'/'+quote(str(remote.get('slug') or ''),safe='')}
        save(token,'mapping_pending',result)
        try:await registry(v,result)
        except Exception as error:
            status=getattr(error,'status',None)
            logging.getLogger(__name__).warning('BookStack catalogue update failed: operation=%s type=%s status=%s',op,type(error).__name__,status)
            reason={412:'Nextcloud отклонил версию файла настроек.',403:'Nextcloud запретил изменение файла настроек.',404:'Файл настроек каталога не найден.'}.get(status,'Не удалось сохранить список книг в Nextcloud.')
            result.update(ok=False,registry_error={'type':type(error).__name__,'status':status},message='Изменение в BookStack уже выполнено. '+reason+' Нажмите «Завершить обновление каталога»; повторного создания не будет.')
            save(token,'mapping_pending',result);return result
        save(token,'done',result);return result
