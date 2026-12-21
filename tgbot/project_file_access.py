"""Synchronize read-only Nextcloud shares with current Deck board members."""

from __future__ import annotations

import asyncio
import logging
import time

import identity
import meeting_storage
import nextcloud_objects as nc
import workflow_store as store

_lock = asyncio.Lock()
_SHARES = '/ocs/v2.php/apps/files_sharing/api/v1/shares?format=json'


def initialize() -> None:
    with store._connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS meeting_project_access (
            server TEXT NOT NULL, board_id INTEGER NOT NULL, folder TEXT NOT NULL,
            actor_user_id INTEGER NOT NULL, checked_at INTEGER NOT NULL,
            PRIMARY KEY(server,board_id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS meeting_project_shares (
            server TEXT NOT NULL, board_id INTEGER NOT NULL, folder TEXT NOT NULL,
            uid TEXT NOT NULL, share_id INTEGER NOT NULL, actor_user_id INTEGER NOT NULL,
            checked_at INTEGER NOT NULL,
            PRIMARY KEY(server,board_id,uid))""")


def _exact_shares(items, folder):
    target = '/' + folder.strip('/')
    return {str(item.get('share_with', item.get('shareWith'))): item
            for item in items if isinstance(item, dict)
            and str(item.get('path', '')).rstrip('/') == target
            and int(item.get('share_type', item.get('shareType', -1))) == 0
            and int(item.get('permissions', 0)) & 1
            and str(item.get('share_with', item.get('shareWith')) or '')}


async def _shares(folder):
    meeting_storage.require_service_account()
    with identity.service_scope():
        found = await nc._json('GET', _SHARES)
    if not isinstance(found, list):
        raise nc.NextcloudError('Nextcloud did not return a share list')
    return _exact_shares(found, folder)


async def _delete(share_id):
    meeting_storage.require_service_account()
    with identity.service_scope():
        await nc._request('DELETE', _SHARES.split('?')[0] + '/' + str(int(share_id)) + '?format=json',
                          expected=(200, 204, 404))


async def share_inbox(folder: str, uid: str) -> bool:
    """Give the submitting Nextcloud account read access to its inbox item."""
    if not uid or uid == 'meeting_bot':
        return True
    parent = meeting_storage.inbox_share_folder(folder)
    if parent != folder and not _inbox_belongs_to(parent, uid):
        return False
    folder = parent
    async with _lock:
        if uid in await _shares(folder):
            return True
        with identity.service_scope():
            result = await nc._json('POST', _SHARES,
                json_data={'path': '/' + folder.strip('/'), 'shareType': 0,
                           'shareWith': uid, 'permissions': 1})
        return isinstance(result, dict) and bool(result.get('id')) and uid in await _shares(folder)


async def shared_with(folder: str, uid: str) -> bool:
    if uid == 'meeting_bot':
        return True
    parent = meeting_storage.inbox_share_folder(folder)
    if parent != folder and not _inbox_belongs_to(parent, uid):
        return False
    return uid in await _shares(parent)


async def recording_access(folder, uid, *, grant=False):
    from bitrix_access import private_folder

    if meeting_storage.new_root_for(folder):
        if grant and not private_folder(folder):
            return await share_inbox(folder, uid)
        return await shared_with(folder, uid)
    department = meeting_storage.recording_department(folder)
    if department == "Входящие":
        return await (share_inbox(folder, uid) if grant else shared_with(folder, uid))
    return await shared_with(f"{meeting_storage.RECORDINGS_ROOT}/{department}", uid)


def _inbox_belongs_to(parent, uid):
    with identity.service_scope():
        server = identity.credentials().base
    return meeting_storage.owns_inbox_name(server, uid, parent.split("/")[-2])


async def revoke_managed(server: str, board_id: int) -> None:
    """Fail closed when no recorded actor can still verify this Deck project."""
    async with _lock:
        with store._connect() as db:
            shares = [dict(row) for row in db.execute(
                'SELECT uid,share_id FROM meeting_project_shares WHERE server=? AND board_id=?',
                (server.rstrip('/'), int(board_id)))]
        for share in shares:
            await _delete(share['share_id'])
            with store._connect() as db:
                db.execute('DELETE FROM meeting_project_shares WHERE server=? AND board_id=? AND uid=?',
                           (server.rstrip('/'), int(board_id), share['uid']))


async def sync(server: str, board_id: int, folder: str, actor_user_id: int) -> bool:
    """Share project files only with the currently readable Deck board users.

    A failed board read makes no new grants. Previously managed grants are
    revoked on the next successful reconciliation.
    """
    board_id = int(board_id)
    with store._connect() as db:
        db.execute("""INSERT INTO meeting_project_access VALUES(?,?,?,?,?)
            ON CONFLICT(server,board_id) DO UPDATE SET folder=excluded.folder,
            actor_user_id=excluded.actor_user_id,checked_at=excluded.checked_at""",
            (server.rstrip('/'), board_id, folder, actor_user_id, int(time.time())))
    with identity.acting_as(actor_user_id):
        actor = identity.credentials()
        if actor.base.rstrip('/') != server.rstrip('/'):
            raise ValueError('Nextcloud server changed')
        boards = await nc.list_boards(include_readonly=True)
        if not any(int(board['id']) == board_id for board in boards):
            raise ValueError('Project access was revoked')
        members = {str(person['uid']) for person in await nc.list_board_users(board_id)
                   if isinstance(person, dict) and person.get('uid')}
    if not members:
        raise ValueError('Project has no verified members')
    members.discard('meeting_bot')
    async with _lock:
        existing = await _shares(folder)
        with store._connect() as db:
            managed = {row['uid']: dict(row) for row in db.execute(
                'SELECT * FROM meeting_project_shares WHERE server=? AND board_id=?',
                (server.rstrip('/'), board_id))}
        for uid in sorted(members):
            share = existing.get(uid)
            created = False
            if not share:
                try:
                    with identity.service_scope():
                        share = await nc._json('POST', _SHARES,
                            json_data={'path': '/' + folder.strip('/'), 'shareType': 0,
                                       'shareWith': uid, 'permissions': 1})
                    created = True
                except Exception:
                    share = (await _shares(folder)).get(uid)
                    if not share:
                        raise
            if not isinstance(share, dict) or not share.get('id'):
                raise nc.NextcloudError('Share was not confirmed')
            if uid not in await _shares(folder):
                raise nc.NextcloudError('Share was not readable after creation')
            if created or uid in managed:
                with store._connect() as db:
                    db.execute("""INSERT INTO meeting_project_shares VALUES(?,?,?,?,?,?,?)
                        ON CONFLICT(server,board_id,uid) DO UPDATE SET
                        folder=excluded.folder,share_id=excluded.share_id,
                        actor_user_id=excluded.actor_user_id,checked_at=excluded.checked_at""",
                        (server.rstrip('/'), board_id, folder, uid, int(share['id']),
                         actor_user_id, int(time.time())))
        for uid, row in managed.items():
            if uid in members:
                continue
            await _delete(row['share_id'])
            with store._connect() as db:
                db.execute('DELETE FROM meeting_project_shares WHERE server=? AND board_id=? AND uid=?',
                           (server.rstrip('/'), board_id, uid))
    return True


async def refresh_links():
    import web_access, web_workflow, bitrix_access
    if not web_access.enabled():return
    import time
    with web_access.c.connect() as db:
        db.execute('CREATE TABLE IF NOT EXISTS web_directory(id INTEGER PRIMARY KEY, refreshed INTEGER, entries TEXT)')
        last=db.execute('SELECT refreshed FROM web_directory WHERE id=1').fetchone()
        if last and time.time()-last[0]<60:return
    import staff_directory
    staff=await staff_directory.employees(web_workflow)
    web_access.sync_site_staff(staff)
    with identity.service_scope():
        mapping=await bitrix_access.load_mapping()
        await staff_directory.refresh(web_workflow,web_access,mapping,staff)


async def serve(allowed_users) -> None:
    import bitrix_access
    while True:
        import access_groups, calendar_roster
        await asyncio.to_thread(calendar_roster.flush)
        try:
            await refresh_links()
        except Exception as exc:
            logging.warning('Account lookup unavailable (%s)',type(exc).__name__)
        try:
            await access_groups.reconcile(allowed_users)
        except Exception as exc:
            logging.warning('Logical access groups sync deferred (%s)', type(exc).__name__)
        with store._connect() as db:
            groups = [dict(row) for row in db.execute("""SELECT server,board_id,folder,actor_user_id
                FROM meeting_project_access""")]
            pending = [dict(row) for row in db.execute("""SELECT m.id,m.user_id
                FROM materials m JOIN media_jobs j ON j.material_id=m.id
                WHERE m.storage_folder!='' AND m.recording_name!='' AND j.state='done'
                ORDER BY m.updated_at DESC LIMIT 100""")]
            import app_settings
            roots=[meeting_storage.RECORDINGS_ROOT,*app_settings.recording_roots()]
            conditions=" OR ".join("instr(storage_folder,?)=1" for _ in roots)
            inbox=[dict(row) for row in db.execute("SELECT id,user_id,storage_folder FROM materials WHERE (storage_folder LIKE '%/Входящие/Встречи/%' OR "+conditions+") AND cloud_saved=1 AND cloud_access=0 ORDER BY updated_at DESC LIMIT 100",tuple(r+'/' for r in roots))]
            private = [dict(row) for row in db.execute("""SELECT m.id,m.user_id,m.storage_folder,m.cloud_access
                FROM materials m JOIN bitrix_recording_events e ON e.material_id=m.id
                WHERE m.cloud_saved=1 AND m.storage_folder!=''""")] if db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='bitrix_recording_events'").fetchone() else []
        import protocol_storage
        await protocol_storage.sync_pending(allowed_users)
        for material in private:
            if material["user_id"] not in allowed_users() or not bitrix_access.private_folder(material["storage_folder"]):
                continue
            try:
                with identity.acting_as(material["user_id"]):
                    granted = int(await bitrix_access.sync(material, identity.credentials().uid))
                    if granted != material["cloud_access"]:
                        store.update_material(material["id"], material["user_id"], cloud_access=granted)
            except Exception as exc:
                logging.warning("Bitrix meeting access sync deferred (%s)", type(exc).__name__)
        import web_access
        for row in inbox:
            if web_access.enabled() and web_access.meeting_mode(row)!='legacy':
                continue
            if row['user_id'] not in allowed_users():
                continue
            try:
                with identity.acting_as(row['user_id']):
                    uid = identity.credentials().uid
                    folder = row['storage_folder']
                    granted = (await recording_access(folder, uid, grant=True)
                               if meeting_storage.department_storage(folder) else await share_inbox(folder, uid))
                    if granted:
                        store.update_material(row['id'], row['user_id'], cloud_access=1)
            except Exception as exc:
                logging.warning('Inbox file access deferred (%s)', type(exc).__name__)
        for row in pending:
            if row['user_id'] not in allowed_users():
                continue
            board_id = meeting_storage.project_for(row['id'])
            material = store.get_material(row['id'], row['user_id']) or {}
            source = str(material.get('storage_folder') or '')
            if not board_id:
                if (meeting_storage.is_inbox_folder(source)
                        and source != meeting_storage.folder(row['id'])):
                    try:
                        await meeting_storage.normalize_inbox(row['id'], row['user_id'])
                    except Exception as exc:
                        logging.warning('Pending inbox folder rename deferred (%s)', type(exc).__name__)
                continue
            destination = meeting_storage.folder_for_project(row['id'], board_id)
            known_paths = {meeting_storage.folder(row['id']), meeting_storage.legacy_folder(row['id']),
                           meeting_storage.legacy_folder(row['id'], board_id)}
            if not destination or source == destination or (source not in known_paths and
                    source.rsplit("/", 1)[0] != meeting_storage.legacy_folder(row['id']).rsplit("/", 1)[0]):
                continue
            try:
                with identity.acting_as(row['user_id']):
                    await meeting_storage.finalize_project(row['id'], row['user_id'])
            except Exception as exc:
                logging.warning('Pending project file move deferred (%s)', type(exc).__name__)
        for group in groups:
            try:
                if group['actor_user_id'] not in allowed_users():
                    await revoke_managed(group['server'], group['board_id'])
                else:
                    await sync(**group)
            except (identity.IdentityError, ValueError):
                try:
                    await revoke_managed(group['server'], group['board_id'])
                except Exception as exc:
                    logging.warning('Project file access revocation deferred (%s)', type(exc).__name__)
            except Exception as exc:
                logging.warning('Project file access sync deferred (%s)', type(exc).__name__)
        await asyncio.sleep(60)
