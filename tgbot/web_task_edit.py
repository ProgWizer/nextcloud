"""Confirmed editing of tasks created by this application; no remote task discovery."""
import hashlib,json,secrets,time
from datetime import datetime
from zoneinfo import ZoneInfo
import web_commands as c
import web_tasks as t

def init():
    with c.connect() as db:db.execute('CREATE TABLE IF NOT EXISTS web_task_edits(token TEXT PRIMARY KEY,task_id TEXT,payload TEXT,created INTEGER,state TEXT)')

def fingerprint(remote):
    return hashlib.sha256(json.dumps(remote,sort_keys=True,ensure_ascii=False).encode()).hexdigest()

async def read(row):
    import web_workflow as w
    response=await w.bitrix('tasks.task.get',{'taskId':row['remote_id'],'select':['ID','TITLE','DESCRIPTION','RESPONSIBLE_ID','DEADLINE','STATUS','GROUP_ID']})
    r=response.get('task',{})
    if str(r.get('id'))!=str(row['remote_id']) or 'title' not in r or 'description' not in r or not str(r.get('responsibleId','')).isdigit():
        raise ValueError('Не удалось получить полную задачу. Попробуйте открыть её в Битрикс24.')
    return {k:r.get(k) or '' for k in ['id','title','description','responsibleId','deadline','status','groupId']}

def value(remote):
    deadline=remote['deadline']
    day=datetime.fromisoformat(deadline.replace('Z','+00:00')).astimezone(ZoneInfo('Europe/Moscow')).date().isoformat() if deadline else ''
    return {'title':remote['title'],'description':remote['description'],'assignee':str(remote['responsibleId']),'deadline':day}

async def execute(action,v):
    import web_workflow as w
    init();ident=v.get('id')
    if action=='task_remote_confirm':
        with c.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            p=db.execute("SELECT * FROM web_task_edits WHERE token=? AND state='preview' AND created>?",(v.get('token'),int(time.time())-900)).fetchone()
            if not p:raise ValueError('Откройте редактор и подтвердите изменения заново.')
            p=dict(p);ident=p['task_id'];plan=json.loads(p['payload'])
            if db.execute("SELECT 1 FROM web_task_edits WHERE task_id=? AND token<>? AND state IN ('checking','sending','unknown')",(ident,p['token'])).fetchone():
                raise ValueError('Другое изменение ещё не подтверждено.')
            db.execute("UPDATE web_task_edits SET state='checking' WHERE token=?",(p['token'],))
    row=next((r for r in t.rows() if r['id']==ident),None)
    if not row or row['state']!='created' or not row['remote_id']:raise ValueError('Эта задача не была создана сайтом или её создание ещё не подтверждено.')
    try:remote=await read(row)
    except Exception:
        if action=='task_remote_confirm':
            with c.connect() as db:db.execute("UPDATE web_task_edits SET state='conflict' WHERE token=?",(p['token'],))
        raise
    if action=='task_remote_read':
        # A read can reconcile an uncertain edit, but never repeats the update.
        with c.connect() as db:
            for pending in db.execute("SELECT * FROM web_task_edits WHERE task_id=? AND state IN ('sending','unknown')",(ident,)).fetchall():
                target=json.loads(pending['payload'])['value']
                if value(remote)=={k:target[k] for k in value(remote)}:
                    t.audit(db,ident,'Подтверждено при сверке',row['value'],target,actor='Битрикс24')
                    db.execute("UPDATE web_task_edits SET state='done' WHERE token=?",(pending['token'],))
        val=value(remote);val['assignee_name']=(await w.names([val['assignee']]))[val['assignee']]
        return {'value':val,'fingerprint':fingerprint(remote),'group_id':str(remote['groupId'] or '0')}
    if action=='task_remote_preview':
        if fingerprint(remote)!=v.get('fingerprint'):raise ValueError('Задача изменилась в Битрикс24. Закройте редактор и откройте свежую версию.')
        val=t.validate(v)
        if not val['assignee']:raise ValueError('Выберите исполнителя.')
        val['assignee_name']=(await w.names([val['assignee']]))[val['assignee']]
        with c.connect() as db:
            if db.execute("SELECT 1 FROM web_task_edits WHERE task_id=? AND state IN ('checking','sending','unknown')",(ident,)).fetchone():
                raise ValueError('Результат предыдущего изменения не подтверждён. Проверьте задачу в Битрикс24; автоматический повтор заблокирован.')
            token=secrets.token_hex(16)
            db.execute('INSERT INTO web_task_edits VALUES(?,?,?,?,?)',(token,ident,json.dumps({'value':val,'fingerprint':fingerprint(remote)}),int(time.time()),'preview'))
        return {'token':token,'value':val}
    if action=='task_remote_confirm':
        if fingerprint(remote)!=plan['fingerprint']:
            with c.connect() as db:db.execute("UPDATE web_task_edits SET state='conflict' WHERE token=?",(p['token'],))
            raise ValueError('Задача изменилась после предпросмотра. Нужен новый редактор.')
        before=value(remote);target=plan['value'];fields={}
        t.protect(target['assignee'],target.get('assignee_name',''))
        for key,field in [('title','TITLE'),('description','DESCRIPTION'),('assignee','RESPONSIBLE_ID'),('deadline','DEADLINE')]:
            if before[key]!=target[key]:fields[field]=(int(target[key]) if key=='assignee' else (target[key]+'T18:00:00+03:00' if target[key] else '') if key=='deadline' else target[key])
        with c.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT 1 FROM web_task_edits WHERE task_id=? AND token<>? AND state IN ('sending','unknown')",(ident,p['token'])).fetchone():
                db.execute("UPDATE web_task_edits SET state='conflict' WHERE token=?",(p['token'],));raise ValueError('Другое изменение ещё не подтверждено.')
            db.execute("UPDATE web_task_edits SET state='sending' WHERE token=?",(p['token'],))
        try:
            if fields:await w.bitrix('tasks.task.update',{'taskId':row['remote_id'],'fields':fields})
            actual=await read(row)
            if value(actual)!={k:target[k] for k in value(actual)}:raise ValueError('Изменения не подтверждены')
        except Exception:
            with c.connect() as db:db.execute("UPDATE web_task_edits SET state='unknown' WHERE token=?",(p['token'],))
            raise ValueError('Сохранение в Битрикс24 не подтверждено. Откройте задачу и проверьте результат; автоматически повторять изменение не будем.')
        cache={'status':str(actual['status']),'deadline':actual['deadline'],'assignee':str(actual['responsibleId']),'group_id':str(actual['groupId'] or '0'),'checked':int(time.time())}
        with c.connect() as db:
            db.execute('UPDATE web_task_drafts SET value=?,version=version+1 WHERE id=?',(json.dumps(target),ident))
            db.execute('INSERT OR IGNORE INTO web_task_meta(id) VALUES(?)',(ident,))
            db.execute('UPDATE web_task_meta SET remote=? WHERE id=?',(json.dumps(cache),ident))
            t.audit(db,ident,'Изменено в Битрикс24',dict(before,assignee_name=row['value'].get('assignee_name')),target)
            db.execute("UPDATE web_task_edits SET state='done' WHERE token=?",(p['token'],))
        return {'message':'Изменения сохранены в Битрикс24.'}
    raise ValueError('Неизвестное действие редактора задач.')
