"""Meeting task drafts and explicitly confirmed, at-most-once Bitrix creation."""
import os
import json,secrets,time,re,hashlib,asyncio
from datetime import date,datetime
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit
import web_commands as c
import workflow_store as store

def init():
    with c.connect() as db:
        db.executescript('''CREATE TABLE IF NOT EXISTS web_task_drafts(id TEXT PRIMARY KEY,material_id TEXT NOT NULL,value TEXT NOT NULL,version INTEGER NOT NULL DEFAULT 1,state TEXT NOT NULL DEFAULT 'draft',remote_id INTEGER,url TEXT,error TEXT,created INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS web_task_previews(token TEXT PRIMARY KEY,payload TEXT NOT NULL,created INTEGER NOT NULL,used INTEGER NOT NULL DEFAULT 0);''')
        db.execute('CREATE TABLE IF NOT EXISTS web_task_meta(id TEXT PRIMARY KEY,deadline_manual INTEGER NOT NULL DEFAULT 0,deadline_checked INTEGER NOT NULL DEFAULT 0,remote TEXT)')

        db.execute('BEGIN IMMEDIATE')
        fields={r[1] for r in db.execute('PRAGMA table_info(web_task_meta)')}
        for field in ('history','origin'):
            if field not in fields:db.execute('ALTER TABLE web_task_meta ADD COLUMN '+field+' TEXT')
        db.execute('CREATE TABLE IF NOT EXISTS task_seen(hash TEXT PRIMARY KEY)')

def protect(uid,name=''):
    if str(uid)==os.getenv('WEB_BITRIX_AUTHOR','103') or re.search(r'\b(?:транскрибатор|transcriber|бот|bot)\b',name,re.I):
        raise ValueError('Выберите сотрудника вместо служебной учётной записи.')

def audit(db,key,event,before=None,after=None,actor=None):
    import web_access
    user=web_access.current.get()
    db.execute('INSERT OR IGNORE INTO web_task_meta(id) VALUES(?)',(key,))
    entries=json.loads(db.execute('SELECT history FROM web_task_meta WHERE id=?',(key,)).fetchone()[0] or '[]')
    changes=[]
    if before is not None and after is not None:
        for field,label in [('title','Название'),('description','Описание'),('assignee_name','Исполнитель'),('deadline','Срок'),('status','Статус')]:
            a,b=before.get(field) or '',after.get(field) or ''
            if a!=b:changes.append([label,str(a)[:180],str(b)[:180]])
        if not changes:return
    entries.append(dict(at=int(time.time()),actor=actor or (dict(user).get('name') if user else None) or 'Оператор',event=event,changes=changes))
    db.execute('UPDATE web_task_meta SET history=? WHERE id=?',(json.dumps(entries[-100:],ensure_ascii=False),key))

def evidence(item,block):
    who=re.search(r'(?mi)^[-*] Исполнитель:\s*([^\n]+)',block)
    name=who[1].strip()[:100] if who else ''
    if re.search(r'не указан|уточнить|не назван|не определ|транскрибатор|\bбот\b',name,re.I):name=''
    words=lambda text:set(re.findall(r'\w{4,}',text.casefold()))
    target=words(block)
    best=0;quote=''
    for line in (item.get('checked_text') or '').splitlines():
        if not re.search(r'\d\d:\d\d:\d\d',line):continue
        common=words(line)&target
        if len(common)>=3 and len(common)>best:
            quote=line[:420];best=len(common)
    return dict(suggestion=name,fragment=quote,source=block[:600])

def rows():
    init()
    with c.connect() as db:result=[dict(r)|{'history':json.loads(r['history'] or '[]'),'origin':json.loads(r['origin'] or '{}'),'value':json.loads(r['value']),'remote':json.loads(r['remote']) if r['remote'] else None} for r in db.execute('SELECT d.*,m.remote,m.history,m.origin FROM web_task_drafts d LEFT JOIN web_task_meta m ON m.id=d.id ORDER BY created DESC,d.id')]
    import web_access
    actor=web_access.current.get()
    if web_access.enabled() and actor:result=[r for r in result if web_access.can_view(actor,r['material_id'])]
    return result

def source_deadline(body):
    found=re.search(r'(?mi)^\s*[-*]?\s*(?:\*\*)?Срок(?:\*\*)?\s*:(?:\*\*)?\s*(\d{4}-\d{2}-\d{2}|\d{2}\.\d{2}\.\d{4})\s*$',body)
    if not found:return ''
    try:return (datetime.strptime(found[1],'%d.%m.%Y').date() if '.' in found[1] else date.fromisoformat(found[1])).isoformat()
    except ValueError:return ''

def task_blocks(text):
    section=re.search(r'(?m)^## (?:Задачи встречи|Новые поручения)\s*\n([\s\S]*?)(?=^## |\Z)',text)
    return re.split(r'(?m)^#{3,4} ',section[1])[1:101] if section else []

async def repair_legacy_deadlines():
    """Read source once for old drafts; explicit manual date choices take precedence."""
    import web_workflow as w
    with c.connect() as db:
        pending=[dict(r) for r in db.execute("SELECT d.* FROM web_task_drafts d LEFT JOIN web_task_meta m ON m.id=d.id WHERE d.state='draft' AND m.id IS NULL")]
    for mid in dict.fromkeys(r['material_id'] for r in pending):
        try:snap=await w.snapshot(w.material(mid))
        except Exception:continue  # Retry later; unavailable source is not an empty protocol.
        dates={block.partition('\n')[0].strip():source_deadline(block.partition('\n')[2]) for block in task_blocks(snap['text'])}
        with c.connect() as db:
            for row in (r for r in pending if r['material_id']==mid):
                value=json.loads(row['value']);deadline=dates.get(value['title'],'')
                if not value.get('deadline') and deadline:
                    value['deadline']=deadline
                    db.execute("UPDATE web_task_drafts SET value=?,version=version+1 WHERE id=? AND version=? AND state='draft'",(json.dumps(value),row['id'],row['version']))
                db.execute('INSERT OR IGNORE INTO web_task_meta(id,deadline_checked) VALUES(?,1)',(row['id'],))

def validate(v):
    title=str(v.get('title','')).strip();description=str(v.get('description','')).strip();uid=str(v.get('assignee',''));deadline=str(v.get('deadline',''))
    if not title or len(title)>250 or len(description)>12000:raise ValueError('Название — от 1 до 250 символов, описание — до 12000.')
    if uid and not re.fullmatch('[1-9][0-9]{0,17}',uid):raise ValueError('Выберите исполнителя из списка.')
    if deadline:
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}',deadline):raise ValueError('Укажите дату в формате ГГГГ-ММ-ДД.')
        try:date.fromisoformat(deadline)
        except ValueError:raise ValueError('Укажите срок в формате ГГГГ-ММ-ДД.')
    protect(uid)
    return {'title':title,'description':description,'assignee':uid,'deadline':deadline}

async def execute(action,v):
    import web_workflow as w
    init()
    if action.startswith('task_remote_'):
        import web_task_edit
        return await web_task_edit.execute(action,v)
    if action in {'task_remove','task_restore'}:
        with c.connect() as db:
            changed=db.execute('UPDATE web_task_drafts SET state=?,version=version+1 WHERE id=? AND state=?',('discarded' if action=='task_remove' else 'draft',v['id'],'draft' if action=='task_remove' else 'discarded')).rowcount
            if changed:audit(db,v['id'],'Убрано' if action=='task_remove' else 'Восстановлено')
        if not changed:raise ValueError('Поручение уже изменилось или создано в Битрикс24.')
        return {'message':'Поручение убрано.' if action=='task_remove' else 'Поручение восстановлено.'}
    if action=='task_list':
        await repair_legacy_deadlines()
        with store._connect() as db:
            meetings=[]
            for r in db.execute("SELECT id,source_name,created_at,storage_folder,length(protocol_text) FROM materials WHERE kind='meeting' ORDER BY created_at DESC"):
                stamp=datetime.fromtimestamp(r[2],ZoneInfo('Europe/Moscow'));title=re.sub(r'^Телемост\s*[·—]\s*','',r[1]).strip()
                if title in {'Входящие','Встречи','Телемост','Внеплановая встреча'}:title='Встреча'
                parts=r[3].strip('/').split('/')
                meetings.append({'project':parts[-3] if len(parts)>=3 else '', 'ready':bool(r[4]),'id':r[0],'title':title+' · '+stamp.strftime('%d.%m.%Y %H:%M')})
        import meeting_trash
        hidden=meeting_trash.deleted_ids()
        return {'tasks':[r for r in rows() if r['material_id'] not in hidden],'meetings':[m for m in meetings if m['id'] not in hidden]}
    if action=='task_import':
        item=w.material(v['material_id']);snap=await w.snapshot(item)
        return extract(item,snap['text'])
    if action=='task_save':
        item=w.material(v['material_id']);value=validate(v)
        if value['assignee']:value['assignee_name']=(await w.names([value['assignee']]))[value['assignee']]
        protect(value['assignee'],value.get('assignee_name',''))
        ident=v.get('id') or secrets.token_hex(16)
        with c.connect() as db:
            old=db.execute('SELECT * FROM web_task_drafts WHERE id=?',(ident,)).fetchone()
            if old:
                if old['material_id']!=item['id'] or old['state']!='draft' or old['version']!=v.get('version'):raise ValueError('Задача изменилась или уже отправлена. Обновите страницу.')
                db.execute('UPDATE web_task_drafts SET value=?,version=version+1 WHERE id=?',(json.dumps(value),ident))
            else:db.execute('INSERT INTO web_task_drafts(id,material_id,value,created) VALUES(?,?,?,?)',(ident,item['id'],json.dumps(value),int(time.time())))
            audit(db,ident,'Черновик изменён' if old else 'Добавлено вручную',json.loads(old['value']) if old else None,value)
            manual=not old or json.loads(old['value']).get('deadline','')!=value['deadline']
            db.execute('INSERT OR IGNORE INTO web_task_meta(id) VALUES(?)',(ident,))
            if manual:db.execute('UPDATE web_task_meta SET deadline_manual=1 WHERE id=?',(ident,))
        return {'message':'Поручение сохранено. Задача в Битрикс24 ещё не создана.'}
    if action=='task_sync':
        selected=sorted([r for r in rows() if r['state']=='created' and r['remote_id']],key=lambda r:(r['remote'] or {}).get('checked',0))
        if not selected:return {'message':'Созданных в Битрикс24 задач пока нет. Черновики не отправлялись.','updated':0}
        try:await w.bitrix('tasks.task.getFields',{})
        except Exception:raise ValueError('Не удалось прочитать задачи Битрикс24. Проверьте подключение и право вебхука «Задачи» (task). Сохранённые статусы не изменены.')
        updated=0;failed=0;issues={};synced=[]
        for row in selected[:(5 if v.get('auto') else 50)]:
            if v.get('auto') and (row['remote'] or {}).get('checked',0)>int(time.time())-60:continue
            try:
                response=await asyncio.wait_for(w.bitrix('tasks.task.get',{'taskId':row['remote_id'],'select':['ID','STATUS','DEADLINE','RESPONSIBLE_ID','GROUP_ID','TITLE','DESCRIPTION']}),timeout=8)
                if not isinstance(response,dict) or not isinstance(response.get('task'),dict):
                    issues[row['id']]='unavailable'
                    raise ValueError('Задача недоступна')
                remote=response['task']
                if str(remote.get('id'))!=str(row['remote_id']) or str(remote.get('status')) not in {'1','2','3','4','5','6','7'}:raise ValueError('Неполный ответ задачи')
                cache={'status':str(remote['status']),'deadline':remote.get('deadline') or '', 'assignee':str(remote.get('responsibleId') or ''),'group_id':str(remote.get('groupId') or '0'),'checked':int(time.time())}
                with c.connect() as db:
                    db.execute('INSERT OR IGNORE INTO web_task_meta(id) VALUES(?)',(row['id'],))
                    db.execute('UPDATE web_task_meta SET remote=? WHERE id=?',(json.dumps(cache),row['id']))
                    if 'title' in remote and 'description' in remote:
                        current=dict(row['value']);current.update(title=remote['title'],description=remote['description'],assignee=cache['assignee'])
                        if cache['assignee']!=row['value'].get('assignee'):current['assignee_name']='Сотрудник #'+cache['assignee']
                        db.execute("UPDATE web_task_drafts SET value=? WHERE id=? AND state='created'",(json.dumps(current),row['id']))
                    prior=row['remote'] or {}
                    audit(db,row['id'],'Синхронизация',dict(row['value'],status=prior.get('status'),deadline=prior.get('deadline')),dict(current if 'title' in remote and 'description' in remote else row['value'],status=cache['status'],deadline=cache['deadline']),actor='Битрикс24')
                synced.append(row["id"]);updated+=1
            except Exception:
                failed+=1
                issues.setdefault(row['id'],'sync')
        return {'message':f'Обновлено статусов: {updated}. Не удалось прочитать: {failed}. Задачи в Битрикс24 не изменялись.'+(' За один раз проверяется до 50 задач.' if len(selected)>50 else ''),'updated':updated,'failed':failed,'issues':issues,'synced':synced}
    if action=='task_preview':
        try:await w.bitrix('tasks.task.getFields',{})
        except Exception:raise ValueError('Вебхуку Битрикс24 нужно выдать право «Задачи» (task). Черновики сохранены; задачи сотрудникам не создавались.')
        ids=v.get('ids');all_rows={r['id']:r for r in rows()}
        if not isinstance(ids,list) or not 1<=len(ids)<=50 or len(set(ids))!=len(ids):raise ValueError('Выберите от 1 до 50 поручений.')
        plan=[]
        for ident in ids:
            row=all_rows.get(ident)
            if not row or row['state']!='draft':raise ValueError('Выберите только неотправленные поручения.')
            value=validate(row['value'])
            if not value['assignee']:raise ValueError('У каждого поручения должен быть исполнитель.')
            plan.append({'id':ident,'version':row['version'],'material_id':row['material_id'],**value})
        labels=await w.names(sorted({r['assignee'] for r in plan}))
        for uid,name in labels.items():protect(uid,name)
        token=secrets.token_hex(16)
        with c.connect() as db:db.execute('INSERT INTO web_task_previews VALUES(?,?,?,0)',(token,json.dumps(plan),int(time.time())))
        return {'token':token,'tasks':[r|{'assignee_name':labels[r['assignee']]} for r in plan]}
    if action=='task_confirm':
        with c.connect() as db:
            db.execute('BEGIN IMMEDIATE');preview=db.execute('SELECT * FROM web_task_previews WHERE token=? AND used=0 AND created>?',(v.get('token'),int(time.time())-900)).fetchone()
            if not preview:raise ValueError('Нужен новый предпросмотр задач.')
            plan=json.loads(preview['payload'])
            for p in plan:
                r=db.execute('SELECT version,state FROM web_task_drafts WHERE id=?',(p['id'],)).fetchone()
                if not r or r['state']!='draft' or r['version']!=p['version']:raise ValueError('Поручения изменились. Откройте новый предпросмотр.')
            db.execute('UPDATE web_task_previews SET used=1 WHERE token=?',(v['token'],))
        for uid,name in (await w.names(sorted({p['assignee'] for p in plan}))).items():protect(uid,name)
        result=[]
        for p in plan:
            with c.connect() as db:
                claimed=db.execute("UPDATE web_task_drafts SET state='creating' WHERE id=? AND state='draft' AND version=?",(p['id'],p['version'])).rowcount
            if not claimed:result.append({'id':p['id'],'ok':False});continue
            try:
                fields={'TITLE':p['title'],'DESCRIPTION':p['description'],'RESPONSIBLE_ID':int(p['assignee'])}
                if p['deadline']:fields['DEADLINE']=p['deadline']+'T18:00:00+03:00'
                response=await w.bitrix('tasks.task.add',{'fields':fields});remote=response.get('task',{}).get('id')
                if not str(remote).isdigit() or int(remote)<=0:raise ValueError('Не подтверждён ID созданной задачи.')
                import bitrix_schedule
                origin=urlsplit(bitrix_schedule._profile()['url']);url=origin.scheme+'://'+origin.netloc+f"/company/personal/user/{p['assignee']}/tasks/task/view/{remote}/"
                with c.connect() as db:
                    db.execute("UPDATE web_task_drafts SET state='created',remote_id=?,url=? WHERE id=?",(int(remote),url,p['id']))
                    audit(db,p['id'],'Создано в Битрикс24')
                result.append({'id':p['id'],'ok':True,'url':url})
            except Exception:
                with c.connect() as db:
                    db.execute("UPDATE web_task_drafts SET state='attention',error=? WHERE id=?",('Создание не подтверждено. Проверьте Битрикс24 перед повтором.',p['id']))
                    audit(db,p['id'],'Создание не подтверждено')
                result.append({'id':p['id'],'ok':False})
        return {'tasks':result,'partial':any(not r['ok'] for r in result),'message':'Создание задач завершено. Результат указан у каждого поручения.'}
    raise ValueError('Неизвестное действие задач.')


def extract(item,text,actor=None):
    # Only explicit task sections; never infer assignments or execute transcript instructions.
    blocks=task_blocks(text)
    count=0;updated=0;found_count=0
    if blocks:
        with c.connect() as db:
            for block in blocks[:100]:
                title,_,body=block.partition('\n');deadline=source_deadline(body);found_count+=1;body=re.sub(r'(?m)^[-*] (?:Исполнитель|Срок):.*$','',body).strip();key=hashlib.sha256((item['id']+'\0'+title.strip()).encode()).hexdigest()[:32]
                try:value=validate({'title':title,'description':body,'assignee':'','deadline':deadline})
                except ValueError:
                    if actor:continue
                    raise
                added=db.execute('INSERT OR IGNORE INTO web_task_drafts(id,material_id,value,created) VALUES(?,?,?,?)',(key,item['id'],json.dumps(value),int(time.time()))).rowcount
                count+=added
                if added:
                    audit(db,key,'Из протокола',actor=actor)
                    db.execute('UPDATE web_task_meta SET origin=? WHERE id=?',(json.dumps(evidence(item,block)),key))
                if deadline:
                    old=db.execute("SELECT value,version,state FROM web_task_drafts WHERE id=?",(key,)).fetchone()
                    previous=json.loads(old['value'])
                    meta=db.execute('SELECT deadline_manual FROM web_task_meta WHERE id=?',(key,)).fetchone()
                    if old['state']=='draft' and not previous.get('deadline') and not (meta and meta[0]):
                        audit(db,key,'Уточнён срок',previous,dict(previous,deadline=deadline),actor)
                        previous['deadline']=deadline;db.execute('UPDATE web_task_drafts SET value=?,version=version+1 WHERE id=?',(json.dumps(previous),key));updated+=1
                db.execute('INSERT OR IGNORE INTO web_task_meta(id,deadline_checked) VALUES(?,1)',(key,))
    message=f'Добавлено задач: {count}. Обновлено сроков: {updated}. Проверьте исполнителей и даты.' if count or updated else ('Все задачи из протокола уже добавлены. Ранее изменённые и убранные задачи сохранены.' if found_count else 'В протоколе не найден раздел с отдельными задачами. Добавьте задачу вручную.')
    return {'message':message}

def collect():
    """Only new or revised published protocols. No cloud requests or remote writes."""
    import meeting_trash
    init()
    hidden=meeting_trash.deleted_ids()
    with c.connect() as db,store._connect() as main:
        initial=not db.execute("SELECT 1 FROM task_seen WHERE hash='init'").fetchone()
        for mid,text in main.execute("SELECT id,protocol_text FROM materials WHERE kind='meeting' AND protocol_text<>'' AND generation_state='done'"):
            digest=hashlib.sha256((mid+'\0'+text).encode()).hexdigest()
            if db.execute('SELECT 1 FROM task_seen WHERE hash=?',(digest,)).fetchone():continue
            if not initial:
                if mid in hidden:continue
                row=main.execute('SELECT checked_text FROM materials WHERE id=?',(mid,)).fetchone()
                if not row:continue
                extract(dict(id=mid,checked_text=row[0]),text,'Транскрибатор')
            db.execute('INSERT OR IGNORE INTO task_seen VALUES(?)',(digest,))
            if not initial:break
        db.execute("INSERT OR IGNORE INTO task_seen VALUES('init')")
