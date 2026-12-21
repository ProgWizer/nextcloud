"""Lazy BookStack catalogue. All remote operations here are GET only."""
import bookstack_publish as bs
import bookstack_access as access
import web_bookstack as web
import bookstack_policy as policy
from urllib.parse import quote

def node(row,kind):
    ident=int(row['id'])
    if ident<=0:raise ValueError('BookStack вернул некорректный идентификатор.')
    path={'shelf':'shelves','book':'books','chapter':'chapters','page':'pages'}[kind]
    url=bs.BASE+('/link/'+str(ident) if kind=='page' else '/'+path+'/'+quote(str(row.get('slug') or ''),safe=''))
    return {'id':ident,'kind':kind,'name':str(row.get('name') or 'Без названия')[:500],'url':url,
            'book_id':ident if kind=='book' else row.get('book_id')}

async def tree(author,value):
    await access.require_admin(author)
    config=bs.connection()
    kind=value.get('kind','root')
    if kind not in {'root','shelf','book','chapter'}:raise ValueError('Неизвестный раздел BookStack.')
    async with web.session() as client:
        inv=await policy.inventory(client,config)
        eligible={c['book_id'] for c in inv['chapters']}
        shown=set(inv['books']) if value.get('show_empty') is True else eligible
        policy.allow_book(inv,config,config['book_id'])
        if kind=='root':
            original=await bs.request(client,config,'GET','books/'+str(config['book_id']))
            shelves=[s for s in inv['shelves'] if set(s['book_ids'])&shown]
            roots=[node(original,'book')]+([node(r,'book') for i,r in sorted(inv['books'].items(),key=lambda p:p[1]['name'].casefold())] if value.get('manage') is True else [])
            return {'shelves':[node(r,'shelf') for r in shelves],'books':roots,
                    'home':bs.BASE,'original_book_id':config['book_id']}
        ident=int(value.get('id',0))
        if ident<=0:raise ValueError('Выберите элемент дерева.')
        endpoint={'shelf':'shelves','book':'books','chapter':'chapters'}[kind]
        row=await bs.request(client,config,'GET',endpoint+'/'+str(ident))
        if kind=='shelf':
            if ident not in {s['id'] for s in inv['shelves']}:raise ValueError('Полка не разрешена для встреч.')
            children=[node(r,'book') for r in row.get('books',[]) if r['id'] in shown]
        elif kind=='chapter':
            if value.get('manage') is True:policy.allow_book(inv,config,int(row['book_id']))
            else:policy.allow_place(inv,config,int(row['book_id']),row)
            children=[node(dict(r,book_id=row['book_id']),'page') for r in row.get('pages',[])]
        else:
            policy.allow_book(inv,config,ident)
            children=[]
            for r in row.get('contents',[]):
                if r.get('type') not in {'page','chapter'}:continue
                if value.get('manage') is not True and ident!=config['book_id'] and (r['type']!='chapter' or policy.norm(r['name']) not in {policy.norm(n) for n in inv['rules']['meeting_chapter_names']}):continue
                children.append(node(dict(r,book_id=ident),r['type']))
        return {'item':node(row,kind),'children':children}
