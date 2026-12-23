"""Shared website authorization. No remote identities inferred from names/email."""
import contextvars
from contextlib import contextmanager
import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
from pathlib import Path
import web_commands as c

current = contextvars.ContextVar('web_principal', default=None)


class Denied(ValueError):
    pass


def enabled():
    mode = os.getenv('WEB_AUTH_MODE', 'shared')
    if mode not in {'shared', 'oidc'}:
        raise RuntimeError('Invalid WEB_AUTH_MODE')
    return mode == 'oidc'


def initialize():
    with c.connect() as db:
        db.executescript('''
        CREATE TABLE IF NOT EXISTS web_users(id TEXT PRIMARY KEY,issuer TEXT NOT NULL,subject TEXT NOT NULL,
          name TEXT NOT NULL,groups_json TEXT NOT NULL,checked INTEGER NOT NULL,disabled INTEGER NOT NULL DEFAULT 0,
          bitrix_id TEXT,nextcloud_uid TEXT,UNIQUE(issuer,subject));
        CREATE UNIQUE INDEX IF NOT EXISTS web_bitrix_link ON web_users(bitrix_id) WHERE bitrix_id IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS web_nextcloud_link ON web_users(nextcloud_uid) WHERE nextcloud_uid IS NOT NULL;
        CREATE TABLE IF NOT EXISTS web_sessions(token_hash TEXT PRIMARY KEY,user_id TEXT NOT NULL,
          expires INTEGER NOT NULL,checked INTEGER NOT NULL,access_token TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS web_oidc_pending(state_hash TEXT PRIMARY KEY,browser_hash TEXT NOT NULL,
          nonce TEXT NOT NULL,verifier TEXT NOT NULL,created INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS web_grants(subject TEXT NOT NULL,scope TEXT NOT NULL,target TEXT NOT NULL,
          level TEXT NOT NULL,PRIMARY KEY(subject,scope,target));
        CREATE TABLE IF NOT EXISTS web_meeting_owners(material TEXT PRIMARY KEY,owner TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS web_selected_members(material TEXT PRIMARY KEY,ids TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS web_verified_mail(user_id TEXT PRIMARY KEY,mail_hash TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS web_auto_links(user_id TEXT PRIMARY KEY,bitrix_id TEXT UNIQUE,nextcloud_uid TEXT UNIQUE);
        CREATE TABLE IF NOT EXISTS web_privacy_start(id INTEGER PRIMARY KEY CHECK(id=1),started INTEGER NOT NULL);
        INSERT OR IGNORE INTO web_privacy_start VALUES(1,CAST(strftime('%s','now') AS INTEGER));
        CREATE TABLE IF NOT EXISTS web_project_modes(project TEXT PRIMARY KEY,mode TEXT NOT NULL CHECK(mode IN ('private','team','shared')));
        CREATE TABLE IF NOT EXISTS web_project_index(id TEXT PRIMARY KEY,title TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS web_command_owners(command_id TEXT PRIMARY KEY,session_hash TEXT NOT NULL,user_id TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS web_token_owners(token TEXT PRIMARY KEY,user_id TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS web_access_audit(id INTEGER PRIMARY KEY,created INTEGER NOT NULL,
          actor TEXT NOT NULL,target TEXT NOT NULL,kind TEXT NOT NULL,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS web_oidc_binding(id INTEGER PRIMARY KEY CHECK(id=1),binding TEXT NOT NULL);
        ''')


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def roles(user):
    groups = set(json.loads(user['groups_json']))
    mapping = {'admin': os.getenv('OIDC_ADMIN_GROUP', 'clerk-admin'),
               'editor': os.getenv('OIDC_EDITOR_GROUP', 'clerk-editor'),
               'viewer': os.getenv('OIDC_VIEWER_GROUP', 'clerk-viewer')}
    return {role for role, group in mapping.items() if group in groups}


def is_admin(user):
    return 'admin' in roles(user)


def verified_mail(value):
    if not isinstance(value,str):return None
    addr=value.strip().casefold()
    return digest(addr) if re.fullmatch(r'[^@\s]+@[^@\s]+[.][^@\s]+',addr) else None


def reconcile_links(directory):
    # Only complete, administrator-maintained Bitrix ↔ Nextcloud pairs.
    with c.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        users=[dict(x) for x in db.execute("""SELECT u.*,m.mail_hash FROM web_users u
            LEFT JOIN web_verified_mail m ON m.user_id=u.id""")]
        old={r[0]:(r[1],r[2]) for r in db.execute('SELECT * FROM web_auto_links')}
        links={}
        for u in users:
            if u['disabled'] or not roles(u) or u['bitrix_id'] or u['nextcloud_uid'] or not u['mail_hash']:continue
            if sum(x['mail_hash']==u['mail_hash'] for x in users)!=1:continue
            matches=[(b,n) for b,n,h in directory if h==u['mail_hash']]
            if len(matches)!=1:continue
            b,n=matches[0]
            if not n or n.casefold()=='meeting_bot' or b in (os.getenv('WEB_BITRIX_AUTHOR','103'),):continue
            if sum(uid.casefold()==n.casefold() for _,uid,_ in directory)!=1:continue
            if any(x['bitrix_id']==b or (x['nextcloud_uid'] or '').casefold()==n.casefold() for x in users):continue
            links[u['id']]=(b,n)
        if old!=links:
            db.execute('DELETE FROM web_auto_links')
            db.executemany('INSERT INTO web_auto_links VALUES(?,?,?)',[(k,*v) for k,v in links.items()])
            for key in old.keys()|links.keys():
                if old.get(key)!=links.get(key):
                    db.execute('INSERT INTO web_access_audit(created,actor,target,kind,value) VALUES(?,?,?,?,?)',
                        (int(time.time()),'system',key,'auto_link',json.dumps({'linked':key in links})))


def linked_user(user):
    if user.get('bitrix_id') or user.get('nextcloud_uid'):return user
    with c.connect() as db:
        row=db.execute('SELECT bitrix_id,nextcloud_uid FROM web_auto_links WHERE user_id=?',(user['id'],)).fetchone()
    return dict(user,**dict(row)) if row else user


def upsert_user(issuer, claims, *, session_mail_hash=None):
    subject = claims.get('sub')
    groups = claims.get('groups', [])
    if not isinstance(subject, str) or not subject or len(subject) > 512:
        raise Denied('Не получен идентификатор пользователя.')
    if not isinstance(groups, list) or len(groups) > 1000 or any(not isinstance(g, str) or len(g) > 256 for g in groups):
        raise Denied('Некорректные группы пользователя.')
    name = str(claims.get('name') or claims.get('preferred_username') or 'Сотрудник')[:160]
    with c.connect() as db:
        db.execute('INSERT INTO web_users(id,issuer,subject,name,groups_json,checked) VALUES(?,?,?,?,?,?) '
                   'ON CONFLICT(issuer,subject) DO UPDATE SET name=excluded.name,groups_json=excluded.groups_json,checked=excluded.checked',
                   (secrets.token_hex(16), issuer, subject, name, json.dumps(groups), int(time.time())))
        u=dict(db.execute('SELECT * FROM web_users WHERE issuer=? AND subject=?', (issuer, subject)).fetchone())
        mail=verified_mail(claims.get('email')) if claims.get('email_verified') is True else None
        if 'email' not in claims and 'email_verified' not in claims and session_mail_hash:
            mail=session_mail_hash
        previous=db.execute('SELECT mail_hash FROM web_verified_mail WHERE user_id=?',(u['id'],)).fetchone()
        if not mail or not previous or previous[0]!=mail:
            db.execute('DELETE FROM web_auto_links WHERE user_id=? OR user_id IN (SELECT user_id FROM web_verified_mail WHERE mail_hash=?)',(u['id'],mail))
            db.execute('DELETE FROM web_verified_mail WHERE user_id=?',(u['id'],))
            if mail:db.execute('INSERT INTO web_verified_mail VALUES(?,?)',(u['id'],mail))
        return u


def session(token):
    if not token:
        raise Denied('Войдите через authentik.')
    with c.connect() as db:
        row = db.execute('SELECT u.*,s.token_hash,s.expires,s.checked AS session_checked,s.access_token '
                         'FROM web_sessions s JOIN web_users u ON u.id=s.user_id '
                         'WHERE s.token_hash=? AND s.expires>? AND u.disabled=0', (digest(token), int(time.time()))).fetchone()
    if not row:
        raise Denied('Сессия завершена. Войдите снова.')
    return dict(row)


def worker_user(command_id):
    with c.connect() as db:
        row = db.execute('SELECT u.*,s.token_hash,s.expires,s.checked AS session_checked '
                         'FROM web_command_owners o JOIN web_sessions s ON s.token_hash=o.session_hash '
                         'JOIN web_users u ON u.id=o.user_id AND s.user_id=u.id '
                         'WHERE o.command_id=? AND s.expires>? AND u.disabled=0', (command_id, int(time.time()))).fetchone()
    if not row or row['session_checked'] < time.time()-300:
        raise Denied('Права или сессия устарели. Войдите на сайт и повторите действие.')
    return dict(row)


@contextmanager
def source():
    p = Path(os.getenv('REVIEW_DB_PATH', '/state/reviews.sqlite3')).resolve()
    db = sqlite3.connect(p.as_uri()+'?mode=ro', uri=True, timeout=3)
    db.row_factory = sqlite3.Row
    try:yield db
    finally:db.close()


def material(ident):
    with source() as db:
        row = db.execute("SELECT * FROM materials WHERE id=? AND kind='meeting'", (ident,)).fetchone()
    return dict(row) if row else None


def grants(user, scope, target, edit=False):
    subjects = ['user:'+user['id']] + ['group:'+g for g in json.loads(user['groups_json'])]
    with c.connect() as db:
        rows = db.execute('SELECT subject,level FROM web_grants WHERE scope=? AND target=?', (scope, str(target))).fetchall()
    return any(r['subject'] in subjects and (r['level']=='edit' or not edit and r['level']=='view') for r in rows)


def project_id(item):
    root = 'Транскрибатор_тест/Записи и встречи/'
    folder = str(item.get('storage_folder') or '')
    if not folder.startswith(root):
        return None
    name = folder[len(root):].split('/')[0]
    with c.connect() as db:
        row = db.execute('SELECT id FROM web_project_index WHERE title=?', (name,)).fetchone()
    return row[0] if row else None


def sync_site_staff(staff):
    # The site needs no cloud credentials or share-recipient lookup.
    from collections import Counter
    counts=Counter(m for _,m in staff.values())
    now=int(time.time())
    with c.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS web_site_staff(bid TEXT PRIMARY KEY,mail_hash TEXT UNIQUE, refreshed INTEGER)')
        db.execute('DELETE FROM web_site_staff')
        db.executemany('INSERT INTO web_site_staff VALUES(?,?,?)',[
            (b,verified_mail(m),now) for b,(_,m) in staff.items()
            if counts[m]==1 and m.endswith('@'+os.getenv('STAFF_MAIL_DOMAIN','example.invalid').lower()) and verified_mail(m)
            and b not in (os.getenv('WEB_BITRIX_AUTHOR','103'),)])


def site_user(user):
    if user.get('bitrix_id'):
        return user
    with c.connect() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='web_site_staff'").fetchone():
            return user
        match=db.execute("""SELECT s.bid FROM web_site_staff s
            JOIN web_verified_mail m ON m.mail_hash=s.mail_hash
            WHERE m.user_id=? AND s.refreshed BETWEEN ? AND ?
            AND (SELECT count(*) FROM web_verified_mail v WHERE v.mail_hash=m.mail_hash)=1
            AND NOT EXISTS(SELECT 1 FROM web_users u WHERE u.bitrix_id=s.bid AND u.id<>m.user_id)
            AND NOT EXISTS(SELECT 1 FROM web_auto_links a WHERE a.bitrix_id=s.bid AND a.user_id<>m.user_id)
            AND NOT EXISTS(SELECT 1 FROM web_auto_links a WHERE a.user_id=m.user_id AND a.bitrix_id<>s.bid)
            """,(user['id'],int(time.time())-900,int(time.time()))).fetchone()
    return dict(user,bitrix_id=match[0]) if match else user


def meeting_mode(item):
    if 'created_at' not in item:
        item=material(item['id']) or item
    with c.connect() as db:
        start = db.execute('SELECT started FROM web_privacy_start WHERE id=1').fetchone()
        if start and int(item.get('created_at') or 0) < start[0]:
            return 'legacy'
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='web_roster_start'").fetchone():
            boundary=db.execute('SELECT started FROM web_roster_start WHERE id=1').fetchone()
            if boundary and int(item.get('created_at') or 0)>=boundary[0]:
                return 'roster'
        project = project_id(item)
        row = db.execute('SELECT mode FROM web_project_modes WHERE project=?', (project,)).fetchone()
        return row[0] if row else 'private'


def membership(ident):
    with source() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='bitrix_recording_events'").fetchone():
            return None, set()
        row = db.execute('SELECT * FROM bitrix_recording_events WHERE material_id=?', (ident,)).fetchone()
    if not row:
        return None, set()
    try:
        ids = json.loads(row['attendees_json'] or '[]')
    except (ValueError,TypeError):
        ids = []
    return dict(row).get('creator_id'), {str(x) for x in ids} if isinstance(ids,list) else set()


def selected_event(item, mode):
    creator, invited = membership(item['id'])
    if mode=='legacy':
        return creator, invited
    with c.connect() as db:
        row=db.execute('SELECT ids FROM web_selected_members WHERE material=?',(item['id'],)).fetchone()
    return creator, set(json.loads(row[0])) if row else set()


def meeting_owner(user, creator, ident):
    with c.connect() as db:
        owner=db.execute('SELECT owner FROM web_meeting_owners WHERE material=?',(ident,)).fetchone()
    if owner and owner[0]==user['id'] and not user.get('disabled') and roles(user):
        return True
    if not creator or user.get('disabled') or not roles(user):
        return False
    return (str(creator) == 'oidc:'+user['id'] or
            bool(user.get('bitrix_id') and str(creator)==user['bitrix_id']
                 and str(creator) not in (os.getenv('WEB_BITRIX_AUTHOR','103'),)))


def permitted(user, item, mode, event, edit=False):
    if user.get('disabled') or not roles(user):
        return False
    if is_admin(user):
        return True
    if mode=='roster':
        user=site_user(user)
    elif mode!='legacy':
        user=linked_user(user)
    creator, participants = event
    if mode != 'legacy' and meeting_owner(user,creator,item['id']):
        return True
    if edit and 'editor' not in roles(user):
        return False
    if mode=='roster':
        if not user.get('bitrix_id') or user['bitrix_id'] not in participants:
            return False
        return not edit or grants(user,'material',item['id'],True)
    if grants(user,'material',item['id'],edit):
        return True
    if mode in ('team','legacy') and grants(user,'project',project_id(item),edit):
        return True
    if not edit and mode=='shared':
        return True
    return bool(not edit and user.get('bitrix_id') and os.getenv('WEB_PARTICIPANT_VIEW','true')=='true'
                and user['bitrix_id'] in participants)


def cloud_readers(item):
    # Use the same grants as the site. Never guess a UID from a display name.
    mode = meeting_mode(item)
    if mode == 'legacy':
        raise Denied('Встреча ещё не переведена на новые права.')
    event = selected_event(item,mode)
    with c.connect() as db:
        users = [dict(r) for r in db.execute('SELECT * FROM web_users WHERE disabled=0')]
    return {u['nextcloud_uid'] for u in map(linked_user,users) if u['nextcloud_uid'] and permitted(u,item,mode,event)}


def archived_on_site(item):
    # Only the site uses this boundary. Cloud ACLs keep their existing rules.
    with c.connect() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='web_roster_start'").fetchone():
            return False
        row=db.execute('SELECT started FROM web_roster_start WHERE id=1').fetchone()
    return bool(row and int(item.get('created_at') or 0)<row[0])


def personal_grant(user,item,edit):
    with c.connect() as db:
        direct=db.execute("SELECT level FROM web_grants WHERE subject=? AND scope='material' AND target=?",
                          ('user:'+user['id'],item['id'])).fetchone()
    return bool(direct and direct[0] in (('edit',) if edit else ('view','edit')))


def archive_visible(user,item,edit):
    if not roles(user) or edit and 'editor' not in roles(user):
        return False
    if personal_grant(user,item,edit):
        return True
    if edit:
        return False
    bid=site_user(user).get('bitrix_id')
    return bool(bid and bid in selected_event(item,'private')[1])


def can_view(user, ident, edit=False):
    import meeting_trash
    if user.get('disabled') or str(ident) in meeting_trash.deleted_ids():
        return False
    if is_admin(user):
        return True
    item = material(ident)
    if not item:return False
    if archived_on_site(item):return archive_visible(user,item,edit)
    mode=meeting_mode(item)
    # Personal exceptions apply only to site reads, never to cloud shares or edits.
    if mode=='roster' and not edit and roles(user) and personal_grant(user,item,False):
        return True
    return permitted(user,item,mode,selected_event(item,mode),edit)


def visible(user, items):
    return [m for m in items if can_view(user, m['id'])]


def task_material(ident):
    with c.connect() as db:
        row = db.execute('SELECT material_id FROM web_task_drafts WHERE id=?', (ident,)).fetchone()
    if not row:
        raise Denied('Задача недоступна.')
    return row[0]


READ_MATERIAL = {'editor', 'version', 'book_state'}
EDIT_MATERIAL = {'save', 'template_choose', 'regenerate', 'preview', 'confirm', 'book_preview', 'book_confirm', 'stop', 'move', 'task_import', 'task_save'}
ADMIN = {'participants', 'template_read', 'template_save', 'book_rules_read', 'book_rules_save', 'book_rules_test',
         'book_manage_preview', 'book_manage_confirm', 'book_manage_pending', 'book_create_chapter', 'create_project', 'delete_folder'}
READ_GLOBAL = {'projects', 'folders', 'templates', 'task_list', 'task_sync'}
ADMIN.update({'stage_retry','voice_restart','template_create','template_delete','template_rename','settings_read','settings_save'})
EDIT_GLOBAL = {'people', 'url', 'upload', 'book_tree', 'book_catalog'}


def authorize(user, action, value):
    if user.get('disabled') or not roles(user):
        raise Denied('Для аккаунта не назначен доступ к транскрибатору.')
    if value.get('material_id'):
        import meeting_trash
        try:meeting_trash.require_available(value['material_id'])
        except ValueError as e:raise Denied(str(e))
    # Preview ownership applies even to another administrator.
    if action in {'confirm', 'book_confirm', 'book_manage_confirm', 'task_confirm', 'task_remote_confirm'}:
        with c.connect() as db:
            row = db.execute('SELECT user_id FROM web_token_owners WHERE token=?', (str(value.get('token', '')),)).fetchone()
        if not row or row[0] != user['id']:
            raise Denied('Откройте собственный предпросмотр перед подтверждением.')
    if action=='participants' and value.get('material_id') and not is_admin(user):
        item=material(value['material_id'])
        if item and not archived_on_site(item) and meeting_mode(item)!='legacy' and meeting_owner(site_user(user) if meeting_mode(item)=='roster' else linked_user(user),membership(item['id'])[0],item['id']):
            return
    if action in ADMIN:
        if not is_admin(user): raise Denied('Это действие доступно администратору.')
        return
    if action in READ_GLOBAL:
        return
    if action in EDIT_GLOBAL:
        if not is_admin(user) and 'editor' not in roles(user): raise Denied('Для действия нужна роль редактора.')
        return
    ids = set()
    edit = action not in READ_MATERIAL and action != 'task_remote_read'
    if value.get('material_id'):
        ids.add(str(value['material_id']))
    if action in {'task_remove', 'task_restore', 'task_remote_read', 'task_remote_preview'} or action == 'task_save' and value.get('id'):
        ids.add(task_material(value.get('id')))
        if action == 'task_save' and len(ids) != 1: raise Denied('Нельзя перенести задачу в другую встречу.')
    elif action == 'task_preview':
        if not isinstance(value.get('ids'), list) or not 1 <= len(value['ids']) <= 50: raise Denied('Выберите задачи.')
        ids.update(task_material(i) for i in value['ids'])
    elif action in {'task_confirm', 'task_remote_confirm'}:
        with c.connect() as db:
            table, field = ('web_task_previews', 'token') if action=='task_confirm' else ('web_task_edits', 'token')
            row = db.execute('SELECT * FROM '+table+' WHERE '+field+'=?', (value.get('token'),)).fetchone()
        if not row: raise Denied('Нужен новый предпросмотр.')
        if action == 'task_confirm': ids.update(p['material_id'] for p in json.loads(row['payload']))
        else: ids.add(task_material(row['task_id']))
    elif action not in READ_MATERIAL | EDIT_MATERIAL:
        raise Denied('Неизвестное или недоступное действие.')
    if not ids or any(not can_view(user, ident, edit) for ident in ids):
        raise Denied('Нет доступа к этой встрече или действию.')
    if action == 'move' and not is_admin(user) and not grants(user, 'project', value.get('project_id'), True):
        raise Denied('Нет права перенести встречу в выбранный проект.')


def filter_result(user, action, result, persist=True):
    if action == 'projects':
        if persist:
            with c.connect() as db:
                db.execute('DELETE FROM web_project_index')
                db.executemany('INSERT INTO web_project_index(id,title) VALUES(?,?)', [(str(p['id']), p['title']) for p in result['projects']])
        result['projects'] = [p for p in result['projects'] if is_admin(user) or grants(user, 'project', p['id'])]
    elif action == 'folders':
        if persist:
            with c.connect() as db:
                db.execute('DELETE FROM web_project_index')
                db.executemany('INSERT INTO web_project_index(id,title) VALUES(?,?)',[(str(p['id']),p['title']) for p in result['folders']])
        result['folders']=[p for p in result['folders'] if is_admin(user) or grants(user,'project',p['id'])]
    elif action == 'task_list':
        result['tasks'] = [r for r in result['tasks'] if can_view(user, r['material_id'])]
        result['meetings'] = [r for r in result['meetings'] if can_view(user, r['id'])]
    if persist and result.get('token'):
        with c.connect() as db:
            db.execute('INSERT INTO web_token_owners(token,user_id) VALUES(?,?)', (result['token'], user['id']))
    if persist and action in {'url', 'upload'} and result.get('material_id'):
        with c.connect() as db:
            db.execute('INSERT OR IGNORE INTO web_meeting_owners VALUES(?,?)',(result['material_id'],user['id']))
            db.execute('INSERT OR REPLACE INTO web_grants VALUES(?,?,?,?)', ('user:'+user['id'], 'material', result['material_id'], 'edit'))
    return result


def authorized_result(ident, user):
    if not command_owner(ident,user):raise Denied('Действие недоступно.')
    with c.connect() as db:
        row=db.execute('SELECT action,payload FROM commands WHERE id=?',(ident,)).fetchone()
    authorize(user,row['action'],json.loads(row['payload']))
    result=c.result(ident)
    if result and result['state']=='done' and isinstance(result['result'],dict):
        value=result['result']
        if value.get('material_id') and not can_view(user,value['material_id']):raise Denied('Действие недоступно.')
        result['result']=filter_result(user,row['action'],value,persist=False)
    return result


def command_owner(ident, user):
    with c.connect() as db:
        row = db.execute('SELECT user_id FROM web_command_owners WHERE command_id=?', (ident,)).fetchone()
    return bool(row and row[0] == user['id'])


def finish_authorized(command, result):
    user = current.get()
    return filter_result(user, command['action'], result) if enabled() and user else result
