"""Administrator-managed account links and explicit grants; roles come from OIDC."""
import json
import os
import re
import time
from aiohttp import web
import web_access as access
import web_commands as c


def admin(request):
    if not access.is_admin(request['principal']):raise web.HTTPForbidden(text='Нужна роль администратора.')


async def listing(request):
    admin(request)
    with c.connect() as db:
        users=[dict(r) for r in db.execute('SELECT id,name,issuer,subject,groups_json,disabled,bitrix_id,nextcloud_uid FROM web_users ORDER BY name,id')]
        grants=[dict(r) for r in db.execute('SELECT * FROM web_grants ORDER BY subject,scope,target')]
        projects=[dict(r) for r in db.execute('SELECT * FROM web_project_index ORDER BY title')]
    import site_identity
    for user in users:
        user['site_status']=site_identity.directory_status(user)
        user['auto_linked']=bool(access.linked_user(user).get('bitrix_id') and not user.get('bitrix_id'))
        user['roles']=sorted(access.roles(user));user['groups']=json.loads(user.pop('groups_json'))
    from server import rows
    meetings=[{'id':m['id'],'title':m['title']} for m in rows()]
    with c.connect() as db:
        directory=None
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='web_directory'").fetchone():
            row=db.execute('SELECT refreshed,entries FROM web_directory WHERE id=1').fetchone()
            if row:
                directory={'refreshed':row[0],'entries':json.loads(row[1])}
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='staff_snapshot'").fetchone():
                    snapshot=db.execute('SELECT data FROM staff_snapshot WHERE id=1').fetchone()
                    if snapshot:directory.update(json.loads(snapshot[0]))
                for entry in directory['entries']:
                    entry['linked']=any(access.linked_user(u).get('bitrix_id')==entry['bid'] and access.linked_user(u).get('nextcloud_uid')==entry['uid'] and not u['disabled'] for u in users)
        modes=dict(db.execute('SELECT project,mode FROM web_project_modes'))
        history=[dict(r) for r in db.execute('SELECT a.created,u.name,a.kind,a.target,a.value FROM web_access_audit a LEFT JOIN web_users u ON u.id=a.actor ORDER BY a.id DESC LIMIT 25')]
    for project in projects:project['mode']=modes.get(project['id'],'private')
    return web.json_response({'directory':directory,'history':history,'users':users,'grants':grants,'projects':projects,'meetings':meetings})


async def update(request):
    admin(request)
    from actions import csrf
    csrf(request)
    if request.content_length and request.content_length>16000:raise web.HTTPBadRequest(text='Слишком большой запрос.')
    value=await request.json()
    if not isinstance(value,dict):raise web.HTTPBadRequest(text='Некорректные данные.')
    ident=value.get('user_id')
    with c.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        if value.get('kind')=='staff':
            bid,uid=value.get('bid'),value.get('uid')
            row=db.execute('SELECT refreshed,entries,data FROM web_directory JOIN staff_snapshot USING(id) WHERE id=1').fetchone()
            if not row or time.time()-row[0]>600:
                raise web.HTTPConflict(text='Справочник устарел. Дождитесь сверки.')
            entries=json.loads(row[1])
            snapshot=json.loads(row[2])
            person=next((x for x in snapshot['people'] if x['bid']==bid),None)
            if not person or (uid is not None and not any(x['uid']==uid for x in snapshot['cloud'])):
                raise web.HTTPBadRequest(text='Выберите сотрудника и получателя из списка.')
            old=next((x['uid'] for x in entries if x['bid']==bid),None)
            if 'uid' not in value or old!=value.get('before') or old==uid:
                raise web.HTTPConflict(text='Обновите справочник и проверьте связь.')
            if uid and (any(x['uid'].casefold()==uid.casefold() for x in entries)
                        or db.execute('SELECT 1 FROM staff_links WHERE uid=? AND bid<>?',(uid,bid)).fetchone()):
                raise web.HTTPConflict(text='Получатель уже связан с другим сотрудником.')
            if uid and any((str(i)==bid and n and n.casefold()!=uid.casefold()) or
                           (n and n.casefold()==uid.casefold() and str(i)!=bid)
                           for i,n in db.execute('SELECT bitrix_id,nextcloud_uid FROM web_users')):
                raise web.HTTPConflict(text='Проверьте ручную связь в профиле сайта.')
            db.execute('INSERT INTO staff_links VALUES(?,?) ON CONFLICT(bid) DO UPDATE SET uid=excluded.uid',(bid,uid))
            entries=[x for x in entries if x['bid']!=bid]
            if uid:entries.append(dict(person,uid=uid,source='Вручную'))
            db.execute('UPDATE web_directory SET entries=? WHERE id=1',(json.dumps(entries),))
            db.execute('DELETE FROM web_auto_links WHERE bitrix_id=? OR nextcloud_uid=?',(bid,uid))
            db.execute('INSERT INTO web_access_audit(created,actor,target,kind,value) VALUES(?,?,?,?,?)',
                       (int(time.time()),request['principal']['id'],bid,'staff',json.dumps(dict(name=person['name'],before=old,uid=uid))))
            return web.json_response({'ok':True})
        if value.get('kind')=='mode':
            target=value.get('target')
            mode=value.get('mode')
            if mode not in ('private','team','shared') or not db.execute('SELECT 1 FROM web_project_index WHERE id=?',(target,)).fetchone():
                raise web.HTTPBadRequest(text='Выберите проект и режим.')
            old=db.execute('SELECT mode FROM web_project_modes WHERE project=?',(target,)).fetchone()
            before=old[0] if old else 'private'
            if before!=value.get('before'):raise web.HTTPConflict(text='Режим уже изменился. Обновите страницу.')
            db.execute('INSERT OR REPLACE INTO web_project_modes VALUES(?,?)',(target,mode))
            db.execute('INSERT INTO web_access_audit(created,actor,target,kind,value) VALUES(?,?,?,?,?)',
                       (int(time.time()),request['principal']['id'],target,'mode',json.dumps({'before':before,'mode':mode})))
            return web.json_response({'ok':True})
        if not db.execute('SELECT 1 FROM web_users WHERE id=?',(ident,)).fetchone():raise web.HTTPNotFound()
        if value.get('kind')=='links':
            db.execute("DELETE FROM web_auto_links WHERE user_id=? OR bitrix_id=? OR nextcloud_uid=? COLLATE NOCASE",
                       (ident,value.get('bitrix_id'),value.get('nextcloud_uid')))
            bitrix=value.get('bitrix_id') or None;uid=value.get('nextcloud_uid') or None
            if bitrix and (not isinstance(bitrix,str) or not re.fullmatch('[1-9][0-9]{0,17}',bitrix) or bitrix==os.getenv('WEB_BITRIX_AUTHOR')):
                raise web.HTTPBadRequest(text='Укажите личный ID Битрикс24, не ID служебного аккаунта бота.')
            if uid and (not isinstance(uid,str) or not re.fullmatch(r'[^\s/\\:<>\x00-\x1f]{1,128}',uid)):
                raise web.HTTPBadRequest(text='Некорректный UID Nextcloud.')
            disabled=value.get('disabled',False)
            if type(disabled) is not bool:raise web.HTTPBadRequest(text='Некорректный статус аккаунта.')
            if disabled and ident==request['principal']['id']:raise web.HTTPBadRequest(text='Нельзя отключить свой аккаунт.')
            import sqlite3
            try:db.execute('UPDATE web_users SET bitrix_id=?,nextcloud_uid=?,disabled=? WHERE id=?',(bitrix,uid,int(disabled),ident))
            except sqlite3.IntegrityError:raise web.HTTPConflict(text='Этот внешний аккаунт уже связан с другим пользователем.')
            if disabled:db.execute('DELETE FROM web_sessions WHERE user_id=?',(ident,))
        elif value.get('kind')=='grant':
            scope,target,level=value.get('scope'),str(value.get('target','')),value.get('level')
            if scope not in {'material','project'} or level not in {'view','edit','remove'}:raise web.HTTPBadRequest(text='Выберите область и право.')
            if scope=='material' and not access.material(target):raise web.HTTPNotFound()
            if scope=='project' and not db.execute('SELECT 1 FROM web_project_index WHERE id=?',(target,)).fetchone():raise web.HTTPNotFound()
            subject='user:'+ident
            if level=='remove':db.execute('DELETE FROM web_grants WHERE subject=? AND scope=? AND target=?',(subject,scope,target))
            else:db.execute('INSERT OR REPLACE INTO web_grants VALUES(?,?,?,?)',(subject,scope,target,level))
        else:raise web.HTTPBadRequest(text='Неизвестная настройка доступа.')
        db.execute('INSERT INTO web_access_audit(created,actor,target,kind,value) VALUES(?,?,?,?,?)',
                   (int(time.time()),request['principal']['id'],ident,value['kind'],json.dumps(value,ensure_ascii=False)))
    return web.json_response({'ok':True,'message':'Настройка доступа сохранена.'})


def routes(app):
    app.router.add_get('/api/access',listing)
    app.router.add_post('/api/access',update)
    async def screen(request):
        admin(request)
        from server import STATIC
        return web.FileResponse(STATIC/'access.html')
    app.router.add_get('/access',screen)
