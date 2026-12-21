"""Read-only projection of persisted website commands, never a replay endpoint."""
import asyncio
import json
import time
import math
from aiohttp import web
import web_commands as commands

LABELS={'book_manage_confirm':'Изменение книг и глав BookStack','book_rules_save':'Изменение правил публикации','task_remote_confirm':'Изменение задачи Битрикс24','task_sync':'Обновление статусов Битрикс24','task_import':'Составление задач по протоколу','task_save':'Сохранить поручение','task_remove':'Убрать поручение','task_restore':'Восстановить поручение','task_confirm':'Создать задачи в Битрикс24','regenerate':'Переделать протокол','save':'Сохранить правки протокола','participants':'Изменить участников',
 'move':'Перенести встречу','create_project':'Создать папку','delete_folder':'Убрать пустую папку',
 'template_choose':'Выбрать шаблон','template_save':'Изменить промпт','confirm':'Отправить протокол',
 'book_confirm':'Опубликовать в BookStack','book_create_chapter':'Создать главу BookStack',
 'url':'Запустить запись по ссылке','upload':'Загрузить запись','stop':'Запросить остановку записи'}

LABELS.update({'stage_retry':'Повтор обработки','voice_restart':'Запуск определения спикеров','template_create':'Создан шаблон','template_delete':'Удалён шаблон','template_rename':'Переименован шаблон','settings_save':'Изменены настройки сайта'})

def obj(raw):
    try:v=json.loads(raw or '{}');return v if isinstance(v,dict) else {}
    except (ValueError,TypeError):return {}

def actor_value(name=None,system=False):
    if system:return {'name':'Транскрибатор','kind':'system'}
    if isinstance(name,str) and name.strip():return {'name':name.strip()[:160],'kind':'user'}
    return {'name':'Автор не сохранён','kind':'unknown'}


def data(meetings,query,principal=None,*,include_pending=False):
    lookup={m['id']:m for m in meetings};items=[]
    with commands.connect() as db:
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        actors={r[0]:r[1] for r in db.execute('SELECT o.command_id,u.name FROM web_command_owners o LEFT JOIN web_users u ON u.id=o.user_id')} if {'web_command_owners','web_users'}<=tables else {}
        preview_actors={r[0]:r[1] for r in db.execute('SELECT o.token,u.name FROM web_token_owners o LEFT JOIN web_users u ON u.id=o.user_id')} if {'web_token_owners','web_users'}<=tables else {}
        import web_access as access
        is_admin=bool(principal and access.is_admin(principal))
        users={r[0]:r[1] for r in db.execute('SELECT id,name FROM web_users')} if 'web_users' in tables else {}
        audits=db.execute("SELECT id,actor,target,kind,value,created FROM web_access_audit WHERE kind IN ('links','grant','meeting_trash','meeting_restore') ORDER BY created DESC,id DESC LIMIT 2000").fetchall() if 'web_access_audit' in tables else []
        trash_titles={r[0]:r[1] for r in db.execute('SELECT material_id,title FROM web_meeting_trash')} if is_admin and 'web_meeting_trash' in tables else {}
        project_titles={r[0]:r[1] for r in db.execute('SELECT id,title FROM web_project_index')} if is_admin and 'web_project_index' in tables else {}
        versions={}
        if 'site_settings_history' in tables and principal is not None:
            import web_access
            if web_access.is_admin(principal):
                versions={r[0]:obj(r[1]) for r in db.execute('SELECT version,value FROM site_settings_history ORDER BY id DESC LIMIT 2000')}
        marks=','.join('?' for _ in LABELS)
        rows=db.execute('SELECT action,payload,state,result,created,id FROM commands WHERE action IN ('+marks+') ORDER BY created DESC,rowid DESC LIMIT 2001',tuple(LABELS)).fetchall()
        previews=db.execute('SELECT id,material_id,payload,created,used FROM previews ORDER BY created DESC,rowid DESC LIMIT 2000').fetchall()
    for row in rows[:2000]:
        payload,result=obj(row['payload']),obj(row['result'])
        if row['action']=='task_sync' and payload.get('auto'):continue
        ident=payload.get('material_id') or result.get('material_id');meeting=lookup.get(ident,{})
        if principal is not None:
            import web_access as access
            if ident and ident not in lookup:continue
            if not ident and not access.is_admin(principal) and not access.command_owner(row['id'],principal):continue
        status={'queued':'queued','running':'running','done':'done'}.get(row['state'],'error')
        detail=result.get('error') if status=='error' else result.get('message','')
        changes=[]
        if status=='done' and row['action']=='settings_save':
            before=versions.get(payload.get('version'),{}) if isinstance(payload.get('version'),str) else {}
            after=result.get('settings') or {}
            for section in ('recording','processing','paths','interface','speakers'):
                default={'interface':{'page_size':10,'first_tab':'auto'},'speakers':{'automatic':True,'tenths':True,'suggestions':True}}.get(section,{})
                if before:
                    for key,old in before.get(section,default).items():
                        new=after.get(section,{}).get(key)
                        if new is not None and old!=new:changes.append([section,key,old,new])
            detail='Восстановлена версия настроек.' if payload.get('restore') else '' if changes else 'Настройки сохранены.'
        if status=='done' and row['action']=='stage_retry':
            stage=(payload.get('retry') or {}).get('stage')
            detail={'recognition':'Распознавание','checking':'Проверка текста','saving':'Сохранение файлов'}.get(stage,'Обработка')+' · задание поставлено в очередь.'
        if row['action'] in {'url','upload'} and row['state']=='done' and meeting.get('state') in {'recording','processing','attention'}:
            status='error' if meeting['state']=='attention' else 'running';detail=meeting.get('state_label')
        if result.get('delivery',{}).get('uncertain') or result.get('partial'):
            status='error';detail='Не удалось подтвердить выполнение части операций. Откройте встречу и проверьте результат перед повтором.'
        if row['action'] in {'template_choose','template_save','template_create','template_delete','template_rename'} and isinstance(payload.get('name'),str):
            detail='Шаблон: '+payload['name'][:120]+('. '+str(detail) if detail else '')
        title=meeting.get('title') or (payload.get('title') if row['action'] in {'create_project','delete_folder'} else None) or (payload.get('name') if row['action'] in {'template_save','template_create','template_delete','template_rename'} else None) or payload.get('book_name') or 'Общее действие'
        if status=='done' and row['action']=='template_choose' and result.get('previous'):
            changes=[['template','choice',result['previous'],result['selected']]]
            detail=''
        if row['action']=='settings_save':title='Настройки сайта'
        items.append({'changes':changes,'id':row['id'],'actor':actor_value(actors.get(row['id'])),'action':row['action'],'label':({'stage_retry':'Обработка поставлена в очередь','voice_restart':'Определение спикеров поставлено в очередь','regenerate':('Протокол создан' if payload.get('create') else 'Протокол пересоздан'),'save':'Правки протокола сохранены','participants':'Участники встречи изменены','move':'Встреча перенесена','create_project':'Папка создана','template_choose':'Шаблон выбран','template_save':'Промпт сохранён','confirm':'Результат рассылки протокола','book_confirm':'Результат публикации в BookStack','stop':'Остановка записи запрошена'}.get(row['action'],LABELS[row['action']]) if status=='done' else LABELS[row['action']]), 'title':str(title)[:240],
                      'material_id':ident if ident in lookup else None,'state':status,'created':row['created'],'detail':str(detail or '')[:400]})
    seen=set();now=int(time.time())
    for row in previews:
        value=obj(row['payload']);kind='book' if value.get('kind')=='bookstack' else 'send';ident=row['material_id'];key=(ident,kind)
        if key in seen:continue
        seen.add(key)
        if row['used'] or ident not in lookup or (kind=='send' and not value.get('plan')):continue
        items.append({'id':'preview:'+ident+':'+kind,'actor':actor_value(preview_actors.get(row['id'])),'action':'preview','label':'Открыт предпросмотр публикации' if kind=='book' else 'Открыт предпросмотр рассылки',
                      'title':lookup[ident]['title'],'material_id':ident,'state':'unconfirmed','created':row['created'],
                      'detail':'Публикация не запускалась.' if kind=='book' else 'Сообщения не отправлялись.'})
    for meeting in meetings:
        progress=meeting.get('processing') or {}
        if not progress.get('active'):continue
        if any(x['material_id']==meeting['id'] and x['state'] in {'queued','running'} for x in items):continue
        items.append({'id':'processing:'+meeting['id'],'actor':actor_value(system=True),'action':'processing','label':progress['label'],'title':meeting['title'],'material_id':meeting['id'],'state':'running','created':progress.get('started') or meeting.get('created_at',now),'detail':progress.get('timing_detail') or 'Готовые материалы доступны в карточке. Повторный запуск не требуется.'})
    for row in audits:
        kind=row['kind'];value=obj(row['value']);ident=None
        if kind in {'links','grant'}:
            if not is_admin:continue
            title='Доступ сотрудника: '+str(users.get(row['target']) or 'Имя не сохранено')[:160]
            label='Связи аккаунтов изменены' if kind=='links' else 'Права доступа изменены'
            if kind=='links':detail='Вход на сайт заблокирован.' if value.get('disabled') is True else 'Связи аккаунтов и состояние входа обновлены.'
            else:
                level={'view':'Просмотр','edit':'Редактирование','remove':'Доступ удалён'}.get(value.get('level'),'Изменение доступа')
                target=value.get('target');scope=value.get('scope')
                destination=(lookup.get(target,{}) or {}).get('title') if scope=='material' else project_titles.get(target)
                detail=level+' · '+('Встреча' if scope=='material' else 'Папка')+(' «'+str(destination)[:200]+'»' if destination else '')
                ident=target if scope=='material' and target in lookup else None
        else:
            ident=row['target']
            if ident not in lookup and not is_admin:continue
            title=lookup.get(ident,{}).get('title') or trash_titles.get(ident) or 'Встреча (название не сохранено)'
            label='Встреча восстановлена' if kind=='meeting_restore' else 'Встреча перемещена в корзину'
            detail='';ident=ident if ident in lookup else None
        items.append({'id':'audit:'+str(row['id']),'actor':actor_value(users.get(row['actor'])),'action':kind,
            'label':label,'title':title,'material_id':ident,'state':'done','created':row['created'],'detail':detail})
    for x in items:
        if x['action']=='regenerate' and x['state'] in {'queued','running'}:
            progress=(lookup.get(x['material_id'],{}).get('processing') or {})
            x['detail']=progress.get('label') or 'Ожидает запуска'
    items.sort(key=lambda x:x['created'],reverse=True)
    pending=[];latest=set()
    for x in items:
        key=(x['action'],x['material_id'] or x['title'],x['id'].rsplit(':',1)[-1] if x['action']=='preview' else '')
        if x['state'] in {'queued','running'} or (key not in latest and x['state']=='error'):pending.append(x)
        latest.add(key)
    state=query.get('state','');q=query.get('q','').strip().casefold()[:200]
    if state not in {'','running','error','unconfirmed','done'}:raise web.HTTPBadRequest(text='Неизвестный фильтр истории.')
    days=query.get('days','')
    if days not in {'','1','7','30'}:raise web.HTTPBadRequest(text='Неизвестный период.')
    filtered=[x for x in items if (not days or x['created']>=now-int(days)*86400) and (not state or (x['state'] in {'queued','running'} if state=='running' else x['state']==state)) and (not q or q in (x['title']+' '+x['label']+' '+x.get('actor',{}).get('name','')).casefold())]
    try:page=max(1,int(query.get('page',1)))
    except (ValueError,TypeError):raise web.HTTPBadRequest(text='Некорректная страница.')
    pages=max(1,math.ceil(len(filtered)/20));page=min(page,pages)
    result={'items':filtered[(page-1)*20:page*20],'pending':pending[:20],'pending_total':len(pending),
            'total':len(filtered),'pages':pages,'page':page,'truncated':len(rows)>2000,'updated':now}
    if include_pending:result['_pending_all']=pending
    return result

def routes(app,read_meetings):
    async def listing(request):
        def read():
            import web_access as access
            user=request.get('principal') if access.enabled() else None
            meetings=access.visible(user,read_meetings()) if user else read_meetings()
            result=data(meetings,request.query,user,include_pending=True)
            pending=result.pop('_pending_all')
            import status_overview
            result['overview']=status_overview.build(meetings,user,dict(result,pending=pending),request.query)
            return result
        return web.json_response(await asyncio.to_thread(read),headers={'Cache-Control':'no-store, private','Vary':'Cookie, Authorization'})
    app.router.add_get('/api/activity',listing)
