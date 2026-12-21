"""Read-only activity overview. Filter material IDs before counting or returning."""
import json,math,os,sqlite3,time
from pathlib import Path
import web_access as access
import web_commands as commands

SERVICES={'core':'Обработка записей','telegram':'Telegram','summary':'Протоколы с сайта','automatic':'Автопротоколы'}


def technical(now):
    root=Path(os.getenv('SERVICE_STATUS_ROOT','/service-status'));services=[];host=None
    for role,label in SERVICES.items():
        item={'name':label,'state':'unknown','label':'Нет свежих данных'}
        try:
            p=root/role/'status.json'
            if p.is_symlink() or p.parent.is_symlink() or p.stat().st_size>65536:raise ValueError('Unsafe status file')
            value=json.loads(p.read_text());updated=float(value['updated']);age=now-updated
            if not math.isfinite(age) or age < -5 or age>30:raise ValueError('Stale status')
            workers=value['workers']
            if not isinstance(workers,dict) or not workers or len(workers)>30:raise ValueError('Invalid workers')
            healthy=all(isinstance(v,dict) and v.get('state')=='running' for v in workers.values())
            item.update(state='ready' if healthy else 'attention',label='Работает' if healthy else 'Есть остановленные задачи',updated=updated)
            for k in ['memory_bytes','memory_limit_bytes']:
                n=value.get(k)
                if isinstance(n,int) and not isinstance(n,bool) and 0<=n<=2**50:item[k]=n
            if role=='core':
                total,available=value.get('host_memory_total'),value.get('host_memory_available')
                if isinstance(total,int) and isinstance(available,int) and 0<=available<=total<=2**50 and total>0:
                    host={'total_bytes':total,'available_bytes':available,'low_memory':available/total<.1}
        except (OSError,ValueError,TypeError,KeyError,AttributeError):pass
        services.append(item)
    return {'services':services,'host_memory':host,
        'note':'Состояние процессов обновляется каждые 5 секунд. Доступность внешних систем проверяется при выполнении заданий.'}


def build(meetings,principal,activity,query=None):
    lookup={m['id']:m for m in meetings};allowed=set(lookup);active=[];queued=[];attention=[];covered=set()
    actors={x['id']:x.get('actor') for x in activity.get('pending',[])}
    def add(ident,kind,label,state,key):
        if ident not in allowed:return
        row={'id':key,'material_id':ident,'title':lookup[ident]['title'],'label':label,'kind':kind,'actor':{'name':'Транскрибатор','kind':'system'}}
        (queued if state=='queued' else active).append(row);covered.add(ident)
    path=Path(os.getenv('REVIEW_DB_PATH','/state/reviews.sqlite3')).resolve()
    with sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=3) as db:
        db.row_factory=sqlite3.Row;db.execute('PRAGMA query_only=ON')
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'telemost_jobs' in tables:
            for r in db.execute("SELECT material_id,state FROM telemost_jobs WHERE state IN ('queued','submitted')"):
                add(r['material_id'],'recording','Ожидает подключения' if r['state']=='queued' else 'Записываем встречу','queued' if r['state']=='queued' else 'running','record:'+str(r['material_id']))
        if 'media_jobs' in tables:
            for r in db.execute("SELECT material_id,state FROM media_jobs WHERE state IN ('queued','running')"):
                label=(lookup.get(r['material_id'],{}).get('processing') or {}).get('label') or 'Обрабатываем запись'
                add(r['material_id'],'processing','Ожидает обработки' if r['state']=='queued' else label,r['state'],'media:'+str(r['material_id']))
        if 'telegram_protocol_jobs' in tables:
            for r in db.execute("SELECT material_id,state FROM telegram_protocol_jobs WHERE state IN ('queued','running')"):
                add(r['material_id'],'summary','Ожидает подготовки протокола' if r['state']=='queued' else 'Готовим протокол',r['state'],'tg-summary:'+str(r['material_id']))
        if {'automatic_summary_materials','media_jobs'}<=tables:
            for r in db.execute("""SELECT m.id FROM automatic_summary_materials a JOIN materials m ON m.id=a.material_id
                JOIN media_jobs j ON j.material_id=m.id WHERE j.state='done' AND m.status='passed'
                AND m.generation_state='ready' AND m.cloud_saved=1 AND m.cloud_access=1 AND m.capture_partial=0
                AND m.policy_hash IS NOT NULL AND m.checked_text!='' AND m.protocol_text=''"""):
                add(r['id'],'summary','Ожидает автопротокола','queued','auto:'+str(r['id']))
    with commands.connect() as db:
        rows=db.execute("SELECT id,action,state,CASE WHEN json_valid(payload) THEN json_extract(payload,'$.material_id') END AS material_id FROM commands WHERE state IN ('queued','running')").fetchall()
    for r in rows:
        from activity import LABELS,actor_value
        if r['action'] not in LABELS:continue
        ident=r['material_id']
        if ident:
            if ident not in allowed:continue
            # Media and record jobs already represent these long intake commands.
            if r['action'] in {'url','upload','stop'} and ident in covered:continue
            from activity import LABELS
            add(ident,'summary' if r['action']=='regenerate' else 'action',LABELS.get(r['action'],'Выполняем действие'),r['state'],'web:'+r['id'])
            (queued if r['state']=='queued' else active)[-1]['actor']=actors.get(r['id']) or actor_value()
        elif principal and (access.is_admin(principal) or access.command_owner(r['id'],principal)):
            from activity import LABELS
            if r['action'] not in LABELS:continue
            (queued if r['state']=='queued' else active).append({'id':'web:'+r['id'],'material_id':None,'title':'Общее действие','label':LABELS[r['action']],'kind':'action','actor':actors.get(r['id']) or actor_value()})
    for ident,m in lookup.items():
        progress=m.get('processing') or {}
        if ident not in covered and (m.get('generation_state')=='generating' or progress.get('active')):
            add(ident,'summary' if m.get('generation_state')=='generating' else 'processing',progress.get('label') or 'Готовим протокол','running','material:'+ident)
        if m.get('state')=='attention' or progress.get('error'):
            attention.append({'id':'attention:'+ident,'material_id':ident,'title':m['title'],'label':progress.get('error') or m.get('error_detail') or m.get('state_label') or 'Откройте встречу и проверьте результат','kind':'attention'})
    seen={x['material_id'] for x in attention}
    for x in activity.get('pending',[]):
        if x['state']=='error' and (not x.get('material_id') or x['material_id'] not in seen):
            attention.append({'id':x['id'],'material_id':x.get('material_id'),'title':x['title'],'label':x.get('detail') or x['label'],'kind':'attention'});seen.add(x.get('material_id'))
    result={
        'counts':{'active':len(active),'queued':len(queued),'attention':len(attention)},'updated':int(time.time()),
        'label':'Есть действия, требующие внимания' if attention else 'Работа идёт' if active or queued else 'Нет активных операций'}
    from aiohttp import web
    query=query or {};result['pagination']={}
    for key,records in [('active',active),('queued',queued),('attention',attention)]:
        try:page=max(1,int(query.get(key+'_page',1)))
        except (ValueError,TypeError):raise web.HTTPBadRequest(text='Некорректная страница списка.')
        pages=max(1,math.ceil(len(records)/3));page=min(page,pages)
        result[key]=records[(page-1)*3:page*3]
        result['pagination'][key]={'page':page,'pages':pages,'total':len(records),'per_page':3}
    if principal and access.is_admin(principal):result['technical']=technical(time.time())
    return result
