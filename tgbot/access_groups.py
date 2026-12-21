"""File-defined groups of existing accounts; no native Nextcloud groups."""
import asyncio
import hashlib
import json
import logging
import os
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib.parse import quote, urlencode

import identity
import nextcloud_objects as nc
import workflow_store as store

SETTINGS_ROOT = 'Транскрибатор_настройки'
FOLDER = SETTINGS_ROOT + '/Доступы'
FILE = 'Доступы.md'
FIELDS = {'участники', 'разделы', 'материалы', 'итоги', 'wiki', 'настройки', 'bookstack'}
_lock = asyncio.Lock()
_shares_lock = asyncio.Lock()


def initialize():
    with store._connect() as db:
        db.executescript('''
            CREATE TABLE IF NOT EXISTS access_group_policy (
                server TEXT PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL,
                checked_at INTEGER NOT NULL, last_error TEXT NOT NULL DEFAULT '');
            CREATE TABLE IF NOT EXISTS access_group_shares (
                server TEXT NOT NULL, path TEXT NOT NULL, uid TEXT NOT NULL,
                share_id INTEGER NOT NULL, original_permissions INTEGER,
                granted_permissions INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY(server,path,uid));
            CREATE TABLE IF NOT EXISTS access_group_wiki (
                server TEXT NOT NULL, collective_id INTEGER NOT NULL, uid TEXT NOT NULL,
                PRIMARY KEY(server,collective_id,uid));
            CREATE TABLE IF NOT EXISTS access_group_retry (
                server TEXT PRIMARY KEY, retry_at INTEGER NOT NULL);
        ''')
        if 'granted_permissions' not in {r[1] for r in db.execute('PRAGMA table_info(access_group_shares)')}:
            db.execute('ALTER TABLE access_group_shares ADD COLUMN granted_permissions INTEGER NOT NULL DEFAULT 1')


def current(server=None):
    server = (server or os.getenv('NEXTCLOUD_BASE_URL') or os.getenv('NEXTCLOUD_PUBLIC_URL') or '').rstrip('/')
    if not server:
        return None
    with store._connect() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='access_group_policy'").fetchone():
            return None
        row = db.execute('SELECT payload FROM access_group_policy WHERE server=?', (server,)).fetchone()
    return json.loads(row[0]) if row else None


def parse(text):
    """Strict, readable Markdown blocks. Prose outside blocks is documentation."""
    if len(text.encode('utf-8')) > 65536:
        raise ValueError('Файл «Доступы.md» слишком большой.')
    groups, group = [], None
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith('>'):
            continue
        heading = re.fullmatch(r'## Группа:\s*(.+)', line)
        if heading:
            name = heading[1].strip()
            if not re.fullmatch(r'[\w -]{1,64}', name) or name.casefold() in {g['name'].casefold() for g in groups}:
                raise ValueError(f'Строка {number}: некорректное или повторное название группы.')
            group = {'name': name, 'fields': {}}
            groups.append(group)
            continue
        if line.startswith('#'):
            group = None
            continue
        if group is None:
            continue
        key, sep, value = line.partition(':')
        key, value = key.casefold().strip(), value.strip()
        if not sep or key not in FIELDS or key in group['fields']:
            raise ValueError(f'Строка {number}: неизвестное или повторное поле.')
        group['fields'][key] = value
    if not groups or len(groups) > 64:
        raise ValueError('Укажите от 1 до 64 групп.')
    result = []
    for group in groups:
        f = group['fields']
        if set(f) != FIELDS:
            raise ValueError(f'Группа «{group["name"]}»: нужны все семь полей.')
        members = [] if f['участники'] in {'—', '-', 'нет'} else [v.strip() for v in f['участники'].split(';')]
        for member in members:
            if not re.fullmatch(r'(?:nextcloud:[^\s/\\:;<>\x00-\x1f]{1,128}|bitrix:[1-9][0-9]{0,17})', member):
                raise ValueError(f'Группа «{group["name"]}»: используйте nextcloud:логин или bitrix:ID.')
        scopes = [v.strip() for v in f['разделы'].split(';')]
        if (not scopes or any(not v or len(v)>160 or re.search(r'[/\\\x00-\x1f]', v) or v in {'.','..'} for v in scopes)
                or '*' in scopes and scopes != ['*'] or len(members)>256):
            raise ValueError(f'Группа «{group["name"]}»: проверьте разделы и участников.')
        options = {'материалы': {'чтение': True, 'нет': False},
                   'итоги': {'редактирование': True, 'нет': False},
                   'wiki': {'доступ': True, 'нет': False},
                   'настройки': {'да': True, 'нет': False}, 'bookstack': {'да': True, 'нет': False}}
        rights = {}
        for key, values in options.items():
            if f[key].casefold() not in values:
                raise ValueError(f'Группа «{group["name"]}»: допустимое поле «{key}»: {", ".join(values)}.')
            rights[key] = values[f[key].casefold()]
        if rights['настройки'] and scopes != ['*']:
            raise ValueError('Доступ к настройкам задаётся только для разделов «*».')
        if rights['настройки'] and (not rights['материалы'] or not rights['wiki']):
            raise ValueError('Администратору настроек нужны чтение материалов и доступ к Wiki.')
        if rights['итоги'] and not rights['материалы']:
            raise ValueError('Для редактирования итогов включите чтение материалов.')
        result.append({'name': group['name'], 'members': sorted(set(members)), 'scopes': scopes, 'rights': rights})
    return result


def section(material):
    import meeting_storage
    folder = str(material.get('storage_folder') or '').strip('/')
    import app_settings
    for root in (*app_settings.recording_roots(), meeting_storage.RECORDINGS_ROOT):
        if folder.startswith(root+'/'):
            parts = folder[len(root)+1:].split('/')
            return parts[1] if parts[0]=='Проекты' and len(parts)>1 else parts[0]
    details = meeting_storage.project_details_for(material['id']) if material.get('id') else None
    return str(details.get('project_name') or 'Входящие') if details else 'Входящие'


def members(right, material=None, *, policy=None, server=None):
    p = policy if policy is not None else current(server)
    if not p:
        return set()
    scope = section(material).casefold() if material is not None else None
    if scope=='входящие': scope='встречи'
    return {uid for group in p['groups'] if group['rights'][right]
            and ('*' in group['scopes'] or scope is not None and scope in {('встречи' if s.casefold()=='входящие' else s.casefold()) for s in group['scopes']})
            for uid in group['uids']}


def all_members(policy):
    return {uid for g in policy['groups'] for uid in g['uids']}


def settings_admins(server):
    return members('настройки', server=server)


def sharing_retry_at(server):
    with store._connect() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='access_group_retry'").fetchone():
            return 0
        row=db.execute('SELECT retry_at FROM access_group_retry WHERE server=?',(server.rstrip('/'),)).fetchone()
    return int(row[0]) if row else 0


def defer_sharing(server, seconds=600):
    initialize()
    with store._connect() as db:
        db.execute('INSERT INTO access_group_retry VALUES(?,?) ON CONFLICT(server) DO UPDATE SET retry_at=MAX(retry_at,excluded.retry_at)',
                   (server.rstrip('/'),int(time.time())+max(1,min(int(seconds),3600))))


def author_uid(author, policy):
    return policy['accounts'].get(str(author))


async def refresh():
    """Keep last known valid policy on parse, identity or remote errors."""
    import bitrix_access
    import bitrix_schedule
    initialize()
    with identity.service_scope():
        service = identity.credentials()
    server = service.base.rstrip('/')
    async with _lock:
        previous = current(server)
        try:
            text = await bitrix_access.read_admin_setting(FOLDER, FILE, limit=65536)
            if text is None:
                if previous:
                    raise ValueError('Файл «Доступы.md» отсутствует; сохранены последние рабочие права.')
                return None
            groups = parse(text)
            accounts = await bitrix_access.load_mapping()
            if bitrix_schedule.enabled():
                profile = bitrix_schedule._profile()
                if str(profile.get('server', server)).rstrip('/') == server:
                    accounts[str(bitrix_schedule.OWNER)] = profile['uid']
            for g in groups:
                uids = set()
                for reference in g.pop('members'):
                    kind, name = reference.split(':', 1)
                    uid = name if kind == 'nextcloud' else accounts.get(name)
                    if not uid:
                        raise ValueError(f'Группа «{g["name"]}»: для bitrix:{name} нет связки в «Аккаунты.md».')
                    uids.add(uid)
                g['uids'] = sorted(uids)
            payload = {'groups': groups, 'accounts': accounts}
            digest = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            with store._connect() as db:
                old = db.execute('SELECT digest FROM access_group_policy WHERE server=?', (server,)).fetchone()
            if not old or old[0] != digest:
                # Verify exact existing accounts. Creating a logical group never
                # creates users, guesses names or creates native NC groups.
                for uid in sorted(all_members(payload) - {service.uid}):
                    query = urlencode({'search': uid, 'itemType': 'file', 'shareType': 0, 'format': 'json'})
                    with identity.service_scope():
                        data = await nc._json('GET', '/ocs/v2.php/apps/files_sharing/api/v1/sharees?'+query)
                    exact = data.get('exact', {}).get('users', []) if isinstance(data, dict) else []
                    if not any(str(u.get('value', {}).get('shareWith')) == uid for u in exact):
                        raise ValueError(f'Аккаунт Nextcloud «{uid}» не найден однозначно.')
            with store._connect() as db:
                db.execute('''INSERT INTO access_group_policy VALUES(?,?,?,?, '')
                    ON CONFLICT(server) DO UPDATE SET payload=excluded.payload,digest=excluded.digest,
                    checked_at=excluded.checked_at,last_error='' ''',
                    (server, json.dumps(payload, ensure_ascii=False), digest, int(time.time())))
            return payload
        except Exception as error:
            hint = str(error)[:500] if isinstance(error, ValueError) else type(error).__name__
            logging.warning('Access groups configuration retained: %s', hint)
            with store._connect() as db:
                db.execute('UPDATE access_group_policy SET last_error=?,checked_at=? WHERE server=?',
                           (hint, int(time.time()), server))
            return previous


async def sync_shares(path, desired):
    """Own only created grants or added permission bits, preserving manual shares."""
    from project_file_access import _SHARES
    with identity.service_scope():
        service = identity.credentials()
    server = service.base.rstrip('/')
    desired = {uid: int(level) for uid, level in desired.items() if uid != service.uid}
    async with _shares_lock:
        with identity.service_scope():
            data = await nc._json('GET', _SHARES)
        if not isinstance(data, list):
            raise ValueError('Не удалось проверить текущие права Nextcloud.')
        shares = {str(s.get('share_with', s.get('shareWith'))): s for s in data
                  if str(s.get('path','')).rstrip('/') == '/'+path.strip('/')
                  and str(s.get('share_type', s.get('shareType'))) == '0'}
        with store._connect() as db:
            # Native share IDs survive a folder MOVE. Follow the same grant,
            # rather than losing ownership when a meeting changes project.
            for uid, share in shares.items():
                db.execute('UPDATE access_group_shares SET path=? WHERE server=? AND uid=? AND share_id=? AND path!=?',
                           (path,server,uid,int(share['id']),path))
            owned = {r['uid']:dict(r) for r in db.execute('SELECT * FROM access_group_shares WHERE server=? AND path=?', (server,path))}
        for uid in sorted(set(owned) | set(desired)):
            existing, managed = shares.get(uid), owned.get(uid)
            if managed and (not existing or int(existing['id']) != managed['share_id']):
                with store._connect() as db:
                    db.execute('DELETE FROM access_group_shares WHERE server=? AND path=? AND uid=?',(server,path,uid))
                managed = None
            if managed and existing and int(existing['permissions']) != managed['granted_permissions']:
                # Someone changed this share outside the synchronizer. Treat it
                # as manual from now on; never undo that administrator change.
                with store._connect() as db:
                    db.execute('DELETE FROM access_group_shares WHERE server=? AND path=? AND uid=?',(server,path,uid))
                managed = None
            if uid not in desired:
                if managed and existing:
                    endpoint = _SHARES.split('?')[0]+'/'+str(managed['share_id'])+'?format=json'
                    with identity.service_scope():
                        if managed['original_permissions'] is None:
                            await nc._request('DELETE',endpoint,expected=(200,204,404))
                        else:
                            await nc._json('PUT',endpoint,json_data={'permissions':managed['original_permissions']})
                    with store._connect() as db:
                        db.execute('DELETE FROM access_group_shares WHERE server=? AND path=? AND uid=?',(server,path,uid))
                continue
            original = managed['original_permissions'] if managed else int(existing['permissions']) if existing else None
            target = int(original or 0) | desired[uid]
            if existing and int(existing['permissions']) == target:
                continue
            with identity.service_scope():
                if existing:
                    share_id = int(existing['id'])
                    await nc._json('PUT',_SHARES.split('?')[0]+'/'+str(share_id)+'?format=json',json_data={'permissions':target})
                else:
                    created = await nc._json('POST',_SHARES,json_data={'path':'/'+path.strip('/'),'shareType':0,'shareWith':uid,'permissions':target,'sendMail':'false'})
                    share_id = int(created['id'])
            with store._connect() as db:
                db.execute('INSERT OR REPLACE INTO access_group_shares VALUES(?,?,?,?,?,?)',(server,path,uid,share_id,original,target))


async def sync_material(material, policy):
    import bitrix_access
    import meeting_storage
    folder = material.get('storage_folder')
    if not folder:
        return
    import web_access
    if web_access.enabled() and web_access.meeting_mode(material)!='legacy':
        import meeting_trash
        if material['id'] not in meeting_trash.deleted_ids():
            with identity.service_scope():
                await bitrix_access.sync(material,identity.credentials().uid)
        return
    attendees = bitrix_access.participants(material['id'])
    if attendees is None:
        await sync_shares(folder, {uid:1 for uid in members('материалы',material,policy=policy)})
    else:
        from project_file_access import _shares
        with identity.service_scope():
            service = identity.credentials()
        desired = {policy['accounts'][str(b)] for b in attendees if str(b) in policy['accounts']}
        desired |= bitrix_access.admin_uids(service.base.rstrip('/')) | members('материалы',material,policy=policy)
        desired.discard(service.uid)
        current_shares = await _shares(folder)
        with store._connect() as db:
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='bitrix_meeting_shares'").fetchone()
            tracked = {r[0] for r in db.execute('SELECT uid FROM bitrix_meeting_shares WHERE material_id=?',(material['id'],))} if exists else set()
        if not desired <= current_shares.keys() or not tracked <= desired:
            with identity.service_scope():
                await bitrix_access.sync(material,service.uid)
    # Edits apply to the review document, not the raw recording/transcript.
    import bitrix_notifications
    with store._connect() as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='meeting_protocol_files'").fetchone()
        protocol = db.execute('SELECT folder FROM meeting_protocol_files WHERE material_id=? AND status=\'saved\'', (material['id'],)).fetchone() if exists else None
    if protocol:
        path = protocol['folder']+'/'+bitrix_notifications.EDITOR_FILE
        with identity.service_scope():
            props = await nc._file_properties(protocol['folder'],bitrix_notifications.EDITOR_FILE)
        if props:
            await sync_shares(path,{uid:3 for uid in members('итоги',material,policy=policy)})


def wiki_owned(server, collective_id):
    initialize()
    with store._connect() as db:
        return {r[0] for r in db.execute('SELECT uid FROM access_group_wiki WHERE server=? AND collective_id=?',(server,int(collective_id)))}


def collective_readers(server, collective_id, *, item=None, policy=None):
    p = policy if policy is not None else current(server)
    if p is None:
        return set(), []
    with store._connect() as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='folder_meeting_wiki'").fetchone()
        rows = [dict(r) for r in db.execute('''SELECT m.* FROM materials m JOIN folder_meeting_wiki w
            ON m.id=w.material_id WHERE w.server=? AND w.collective_id=?''',(server,int(collective_id)))] if exists else []
    if item:
        rows.append(item)
    if not rows:
        return members('wiki', policy=p), []
    return set.intersection(*(members('wiki',m,policy=p) for m in rows)), rows


async def wiki_members(collective, item, key, current_members, folder_members):
    """Return expected members; revoke only policy-owned additions, not manual ones."""
    import bitrix_access
    p = current(key[0])
    if p is None:
        return current_members | folder_members | bitrix_access.admin_uids(key[0])
    old = wiki_owned(key[0],collective['id'])
    # A file-only grant must not silently turn into Wiki membership.
    baseline = (current_members-old) | (folder_members-all_members(p)-old) | bitrix_access.admin_uids(key[0])
    desired, rows = collective_readers(key[0],collective['id'],item=item,policy=p)
    for m in rows:
        people = bitrix_access.participants(m['id'])
        baseline.update(p['accounts'][str(b)] for b in (people or []) if str(b) in p['accounts'])
        binding = identity.binding(m['user_id'])
        if binding and binding.get('status')=='active' and binding['server'].rstrip('/')==key[0]:
            baseline.add(binding['uid'])
    expected = baseline | desired
    owned = (old | (desired-current_members))-baseline
    with store._connect() as db:
        db.execute('DELETE FROM access_group_wiki WHERE server=? AND collective_id=?',(key[0],int(collective['id'])))
        db.executemany('INSERT INTO access_group_wiki VALUES(?,?,?)',[(key[0],int(collective['id']),u) for u in owned])
    return expected


async def reconcile(allowed_users):
    """Called by the existing access worker; no chat messages or publications."""
    p = await refresh()
    if p is None:
        return
    settings = {uid:7 for uid in members('настройки',policy=p)}
    errors = []
    try:
        await sync_shares(SETTINGS_ROOT,settings)
    except nc.NextcloudError as error:
        if error.status != 429:
            raise
        errors.append('Очередь применения прав: Nextcloud временно ограничил выдачу новых разрешений.')
    with store._connect() as db:
        rows = [dict(r) for r in db.execute("SELECT * FROM materials WHERE kind='meeting' AND storage_folder!='' AND recording_name!=''")]
    for m in rows:
        try:
            await sync_material(m,p)
        except Exception as error:
            logging.warning('Logical group file access deferred (%s)',type(error).__name__)
            if getattr(error,'status',None)==429:
                errors.append('Очередь применения прав: Nextcloud временно ограничил выдачу новых разрешений.')
            elif getattr(error,'status',None)==404:
                label = ' '.join(str(m.get('source_name') or m['id']).split())[:120]
                errors.append('Прежняя папка архивной записи не найдена: '+label+'. Проверьте путь этой карточки; заново папку бот не создаёт.')
            else:
                label = ' '.join(str(m.get('source_name') or m['id']).split())[:120]
                errors.append('Не удалось обновить папку или итоги: '+label)
    await write_status(p,errors)


async def write_status(policy, errors):
    """A small admin-visible report; never send notifications to employees."""
    with identity.service_scope():
        service = identity.credentials()
        with store._connect() as db:
            row = db.execute('SELECT last_error,checked_at FROM access_group_policy WHERE server=?',
                             (service.base.rstrip('/'),)).fetchone()
        title = '# Состояние прав транскрибатора\n'
        lines = [title, 'Этот файл обновляет бот при изменении состояния. Правила меняйте в «Доступы.md».', '',
                 'Обновлено: '+datetime.now(ZoneInfo('Europe/Moscow')).strftime('%d.%m.%Y %H:%M МСК'), '',
                 'Рабочие группы: '+', '.join(g['name'] for g in policy['groups']),
                 'Уникальных аккаунтов в группах: '+str(len(all_members(policy))), '']
        if row and row['last_error']:
            lines += ['Ошибка в новой настройке. Действуют последние рабочие права.',row['last_error']]
        elif errors:
            lines += ['Настройка прочитана; применение части прав будет повторено.']+sorted(set(errors))
            retry_at=sharing_retry_at(service.base)
            if retry_at>time.time():
                lines += ['Новые разрешения будут запрошены не раньше '+datetime.fromtimestamp(retry_at,ZoneInfo('Europe/Moscow')).strftime('%d.%m.%Y %H:%M МСК')+'. Уже выданные права действуют.']
        else:
            lines += ['Настройка прочитана. Проверка дополнительных прав выполнена.',
                      'Ранее выданные вручную права и доступ участников сохраняются.']
        path = '/remote.php/dav/files/'+quote(service.uid,safe='')+'/'+nc._safe_path(FOLDER,'Состояние доступа.md')
        status, old, headers = await nc._request('GET',path,expected=(200,404),extra_headers={'Accept-Encoding':'identity'},include_headers=True,response_limit=65536)
        if status == 200 and not old.decode('utf-8-sig').startswith(title):
            return  # Do not overwrite an unrelated administrator document.
        new=('\n'.join(lines)+'\n').encode('utf-8')
        if status==200 and status_content(old)==status_content(new):
            return
        etag = next((v for k,v in headers.items() if k.lower()=='etag'),None)
        if status==200 and not etag:
            return
        condition = {'If-Match':etag} if status==200 else {'If-None-Match':'*'}
        await nc._request('PUT',path,data=new,
                          extra_headers={**condition,'Content-Type':'text/markdown; charset=utf-8'},expected=(200,201,204,412))


def status_content(raw):
    text=raw.decode('utf-8-sig')
    return re.sub(r'(?m)^(?:Последняя проверка|Обновлено):[^\n]*\n?', '', text).strip()
