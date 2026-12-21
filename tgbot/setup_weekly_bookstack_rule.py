"""Run inside the deployed bot after backup; --apply writes settings, never publishes."""
import asyncio,json,os,sys,time
from pathlib import Path
import identity,nextcloud_objects as nc,project_folders as folders
import bookstack_publish as bs,bookstack_policy as policy,bookstack_rules as rules,web_bookstack as web

async def main():
    config=bs.connection()
    async with web.session() as client:
        shelves=await web.listing(client,config,'shelves')
        shelf=[s for s in shelves if policy.norm(s['name']).replace('-',' ')=='бизнес процессы компании']
        if len(shelf)!=1:raise ValueError('Нужна одна доступная полка «Бизнес процессы компании».')
        shelf=shelf[0];members=await bs.request(client,config,'GET',f"shelves/{shelf['id']}")
        all_books=await web.listing(client,config,'books')
        books=[b for b in all_books if policy.norm(b['name'])=='планы работ']
        if len(books)>1:raise ValueError('Найдено несколько книг «Планы работ». Выберите ID вручную.')
        book=books[0] if books else None
        chapters=await web.listing(client,config,'chapters',**{'filter[book_id]':book['id']}) if book else []
        matching=[c for c in chapters if policy.norm(c['name'])=='еженедельные статусы']
        if len(matching)>1:raise ValueError('Найдено несколько глав «Еженедельные статусы». Выберите ID вручную.')
        with identity.service_scope():status,raw,headers=await nc._request('GET',folders.path(policy.FOLDER+'/'+policy.FILE),expected=(200,),include_headers=True,response_limit=20000)
        setting=policy.parse(raw);etag=next((v for k,v in headers.items() if k.lower()=='etag'),None)
        if not etag:raise ValueError('Не подтверждена версия настроек.')
        # Inspect archive using old policy before expanding destinations.
        inv=await policy.inventory(client,config,chapters=False)
        if (book and book['id'] in inv['blocked']) or shelf['id'] in setting['archive_shelf_ids']:raise ValueError('Целевая книга архивная или скрыта. Настройка отменена.')
        old=await rules.read()
        if any(r['id']=='weekly-status' and r['enabled'] for r in old['data']['rules']):
            print(json.dumps({'already_configured':True,'rule':[r for r in old['data']['rules'] if r['id']=='weekly-status']},ensure_ascii=False));return
        print(json.dumps({'shelf':{'id':shelf['id'],'name':shelf['name']},'book':{'id':book['id'],'name':book['name']} if book else 'will_create: Планы работ','chapter':matching[0]['id'] if matching else 'will_create','will_publish':False},ensure_ascii=False))
        if '--apply' not in sys.argv:return
        backup=Path('/state/bookstack')/('routing-before-'+str(int(time.time())));backup.mkdir(mode=0o700)
        for name,content in [('Назначения.json',raw),('Правила публикации.json',old['text'].encode()),('shelf.json',json.dumps(members,ensure_ascii=False).encode())]:
            target=backup/name;target.write_bytes(content);target.chmod(0o600)
        if not book:
            if '--create-missing' not in sys.argv:raise ValueError('Подтвердите создание книги флагом --create-missing.')
            intent=Path('/state/bookstack/weekly-routing-book.json')
            if intent.exists():raise ValueError('Предыдущий запрос создания книги не подтверждён. Проверьте BookStack перед повтором.')
            with intent.open('x',encoding='utf-8') as f:json.dump({'state':'creating','name':'Планы работ'},f,ensure_ascii=False)
            intent.chmod(0o600)
            book=await bs.request(client,config,'POST','books',payload={'name':'Планы работ','description':'Протоколы встреч и планы работы команд.'})
            if type(book.get('id')) is not int or policy.norm(book.get('name'))!='планы работ':raise ValueError('Не подтверждено создание книги.')
            intent.write_text(json.dumps({'state':'created','book_id':book['id']},ensure_ascii=False),encoding='utf-8')
        if book['id'] not in [b['id'] for b in members['books']]:
            fresh=await bs.request(client,config,'GET',f"shelves/{shelf['id']}")
            if fresh.get('updated_at')!=members.get('updated_at'):raise ValueError('Состав полки изменился. Повторите проверку; книга сохранена.')
            await bs.request(client,config,'PUT',f"shelves/{shelf['id']}",payload={'books':[b['id'] for b in fresh['books']]+[book['id']]})
            verified=await bs.request(client,config,'GET',f"shelves/{shelf['id']}")
            if not set([b['id'] for b in fresh['books']]+[book['id']]).issubset({b['id'] for b in verified['books']}):raise ValueError('BookStack не подтвердил добавление книги на полку.')
        chapter=matching[0]['id'] if matching else await bs.project_chapter(client,config|{'book_id':book['id'],'project_name':'Еженедельные статусы'})
        if shelf['id'] not in setting['allowed_shelf_ids']:setting['allowed_shelf_ids'].append(shelf['id'])
        if 'Еженедельные статусы' not in setting['meeting_chapter_names']:setting['meeting_chapter_names'].append('Еженедельные статусы')
        if setting.get('only_book_ids') and book['id'] not in setting['only_book_ids']:setting['only_book_ids'].append(book['id'])
        with identity.service_scope():await nc._request('PUT',folders.path(policy.FOLDER+'/'+policy.FILE),data=json.dumps(setting,ensure_ascii=False,indent=2).encode(),extra_headers={'If-Match':etag,'Content-Type':'application/json'},expected=(204,201))
        entry={'id':'weekly-status','name':'Еженедельные статусы','enabled':True,'title_contains':['Еженедельная статусная встреча'],'shelf_id':shelf['id'],'book_id':book['id'],'chapter_id':chapter,'mode':'full','title_template':'{date} — {team}'}
        old['data']['rules']=[r for r in old['data']['rules'] if r['id']!='weekly-status']+[entry]
        await rules.write({'text':json.dumps(old['data'],ensure_ascii=False,indent=2),'version':old['version']})
        guide=Path('/app/BOOKSTACK_ROUTING.md')
        if guide.exists():
            with identity.service_scope():await nc._request('PUT',folders.path(policy.FOLDER+'/Инструкция по правилам.md'),data=guide.read_bytes(),extra_headers={'If-None-Match':'*','Content-Type':'text/markdown; charset=utf-8'},expected=(201,204,412))
        print(json.dumps({'configured':entry,'backup':str(backup),'published':False},ensure_ascii=False))

if __name__=='__main__':asyncio.run(main())
