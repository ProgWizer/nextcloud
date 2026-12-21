"""Direct read shares for a private Bitrix24 meeting."""
import os
import asyncio
import json
import re
from urllib.parse import quote

import identity
import nextcloud_objects as nc
import workflow_store as store

LEGACY_ROOT = "Закрытые встречи Битрикс24"
ROOT = "Транскрибатор_тест/" + LEGACY_ROOT
_lock = asyncio.Lock()


def private_folder(folder):
    from meeting_storage import new_root_for

    folder = str(folder or "")
    if folder.startswith((ROOT + "/", LEGACY_ROOT + "/")):
        return True
    root=new_root_for(folder)
    if not root or len(folder[len(root)+1:].split('/')) < 3:
        return False
    meeting = root+'/'+ '/'.join(folder[len(root)+1:].split('/')[:3])
    with store._connect() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='bitrix_recording_events'").fetchone():
            return False
        return bool(db.execute("""SELECT 1 FROM materials m
            JOIN bitrix_recording_events e ON e.material_id=m.id WHERE m.storage_folder=?
            LIMIT 1""", (meeting,)).fetchone())


def meeting_project(folder):
    from meeting_storage import new_root_for

    import app_settings
    for root in (*app_settings.recording_roots(), ROOT, LEGACY_ROOT):
        if folder.startswith(root + "/"):
            return folder[len(root) + 1:].split("/", 1)[0]
    return ""


def participants(material_id):
    with store._connect() as db:
        table = db.execute("SELECT 1 FROM sqlite_master WHERE name='bitrix_recording_events'").fetchone()
        if not table or not any(row["name"] == "attendees_json" for row in db.execute("PRAGMA table_info(bitrix_recording_events)")):
            return None
        row = db.execute("SELECT attendees_json FROM bitrix_recording_events WHERE material_id=?",
                         (material_id,)).fetchone()
    return json.loads(row[0]) if row and row[0] is not None else None


def mapping_path():
    return store.database_path().with_name("bitrix-accounts.json")


ACCOUNT_FOLDER = "Транскрибатор_настройки/Доступы"
ACCOUNT_FILE = "Аккаунты.md"


def admin_uids(server):
    from admin_login import admins

    administrator_ids = admins()
    with store._connect() as db:
        result = {row["uid"] for row in db.execute(
            "SELECT telegram_id,uid FROM identities WHERE server=? AND status='active'",
            (server,)) if row["telegram_id"] in administrator_ids}
    import access_groups
    return result | access_groups.settings_admins(server)


def load_legacy_mapping():
    path = mapping_path()
    try:
        with path.open("rb") as file:
            raw = file.read(65537)
    except FileNotFoundError:
        return {}
    if len(raw) > 65536:
        raise ValueError("Bitrix account map exceeds size limit")
    mapping = json.loads(raw)
    if not isinstance(mapping, dict) or any(
            not re.fullmatch(r"[1-9][0-9]{0,17}", key) or not isinstance(uid, str)
            or not uid or len(uid) > 128 or any(c.isspace() or c in "/\\\x00" for c in uid)
            for key, uid in mapping.items()):
        raise ValueError("Invalid confirmed Bitrix account map")
    return mapping


def parse_account_mapping(text):
    mapping = {}
    for line in text.splitlines():
        if not re.match(r"^[ \t]*[-*+]\s+", line):
            continue
        match = re.fullmatch(
            r"[ \t]*[-*+]\s+(?:https://" + re.escape(os.getenv("BITRIX_HOST","example.bitrix24.ru")) + r"/company/personal/user/)?"
            r"([1-9][0-9]{0,17})/?\s*[→=]\s*([^\s/\\`<>\x00]{1,128})\s*", line)
        if not match:
            raise ValueError("Некорректная строка в справочнике аккаунтов.")
        bitrix_id, uid = match.groups()
        if bitrix_id in mapping or uid in mapping.values():
            raise ValueError("В справочнике аккаунтов повторяется учётная запись.")
        mapping[bitrix_id] = uid
    return mapping


async def read_admin_setting(folder, filename, *, limit):
    from project_file_access import _SHARES

    with identity.service_scope():
        service = identity.credentials()
        permitted = admin_uids(service.base.rstrip("/"))
        folder_parts = folder.split("/")
        protected = {"/" + "/".join(folder_parts[:i]) for i in range(1, len(folder_parts) + 1)}
        protected.add(f"/{folder}/{filename}")
        shares = await nc._json("GET", _SHARES)
        if not isinstance(shares, list) or any(
                str(share.get("path", "")).rstrip("/") in protected and
                (str(share.get("share_type", share.get("shareType"))) != "0"
                 or share.get("share_with", share.get("shareWith")) not in permitted)
                for share in shares):
            raise ValueError("Доступ к настройкам бота не подтверждён.")
        path = f"/remote.php/dav/files/{quote(service.uid, safe='')}/{nc._safe_path(folder, filename)}"
        status, raw = await nc._request("GET", path, expected=(200, 404), response_limit=limit)
    return raw.decode("utf-8-sig") if status == 200 else None


async def load_mapping():
    text = await read_admin_setting(ACCOUNT_FOLDER, ACCOUNT_FILE, limit=65536)
    if text is None:
        raise ValueError("Справочник аккаунтов не найден в Nextcloud.")
    return parse_account_mapping(text)


async def review_uid(creator, mapping=None):
    import bitrix_schedule as schedule

    if creator == str(schedule.OWNER):
        return schedule._profile()["uid"] if schedule.enabled() else None
    return (await load_mapping() if mapping is None else mapping).get(creator)


async def verify_private_root(parent=ROOT):
    from project_file_access import _SHARES

    with identity.service_scope():
        shares = await nc._json("GET", _SHARES)
    if not isinstance(shares, list):
        raise ValueError("Cannot verify Bitrix recording folder access")
    ancestors = {"/" + "/".join(parent.split("/")[:i]) for i in range(1, len(parent.split("/")) + 1)}
    if any(str(share.get("path", "")).rstrip("/") in ancestors for share in shares if isinstance(share, dict)):
        raise ValueError("A parent folder of the Bitrix recording is shared")


def directory_readers(item):
    """Only explicitly selected Bitrix accounts in the fresh admin directory."""
    import time, web_access
    _,selected=web_access.selected_event(item,'private')
    if not selected:return set()
    with web_access.c.connect() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='web_directory'").fetchone():return set()
        row=db.execute('SELECT refreshed,entries FROM web_directory WHERE id=1').fetchone()
        if not row or time.time()-row[0]>600:return set()
        known=list(db.execute("SELECT bitrix_id,nextcloud_uid FROM web_users UNION ALL SELECT bitrix_id,nextcloud_uid FROM web_auto_links"))
    entries=json.loads(row[1])
    readers=set()
    for entry in entries:
        bid,uid=entry['bid'],entry['uid']
        if bid not in selected or bid==os.getenv('WEB_BITRIX_AUTHOR','103') or uid.casefold()=='meeting_bot':continue
        if sum(x['uid'].casefold()==uid.casefold() for x in entries)!=1:continue
        if any(b==bid or (n or '').casefold()==uid.casefold() for b,n in known):continue
        readers.add(uid)
    return readers


async def sync(material, owner_uid):
    from project_file_access import _SHARES, _delete, _shares

    folder = material["storage_folder"]
    import web_access
    if web_access.enabled():
        material=store.get_material(material['id'],material['user_id']) or material
        if material.get('storage_folder')!=folder:
            raise ValueError('Папка встречи изменилась.')
    scoped = web_access.enabled() and web_access.meeting_mode(material)!='legacy'
    if scoped:
        import meeting_trash
        if material['id'] in meeting_trash.deleted_ids():return False
        import meeting_storage
        root=meeting_storage.new_root_for(folder)
        if not root or len(folder[len(root)+1:].split('/'))!=3:
            raise ValueError('Нужна отдельная папка встречи.')
        with store._connect() as db:
            if db.execute('SELECT count(*) FROM materials WHERE storage_folder=?',(folder,)).fetchone()[0]!=1:
                raise ValueError('Общая папка встречи.')
    if not scoped and not private_folder(folder):
        raise ValueError("Expected private Bitrix recording folder")
    attendees = participants(material["id"])
    if attendees is None and not scoped:
        return False
    mapping = {} if scoped else await load_mapping()
    desired = (web_access.cloud_readers(material) | directory_readers(material)) if scoped else {mapping[user] for user in attendees if user in mapping}
    server = identity.credentials().base.rstrip("/")
    if not scoped:
        desired.update(admin_uids(server))
        import access_groups
        desired.update(access_groups.members('материалы', material, server=server))
    with store._connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS bitrix_meeting_shares (
            material_id TEXT NOT NULL, uid TEXT NOT NULL, share_id INTEGER NOT NULL,
            PRIMARY KEY(material_id,uid))""")
    desired.discard("meeting_bot")
    async with _lock:
        await verify_private_root(folder.rsplit("/", 1)[0])
        with store._connect() as db:
            tracked = {row["uid"]: row["share_id"] for row in db.execute(
                "SELECT uid,share_id FROM bitrix_meeting_shares WHERE material_id=?", (material["id"],))}
            editor_table = db.execute("SELECT 1 FROM sqlite_master WHERE name='bitrix_review_editors'").fetchone()
            editor = db.execute("""SELECT e.uid,e.share_id,b.creator_id FROM bitrix_review_editors e
                JOIN bitrix_recording_events b ON e.material_id=b.material_id WHERE e.material_id=?""",
                (material["id"],)).fetchone() if editor_table else None
        if editor and not scoped and await review_uid(editor["creator_id"], mapping) != editor["uid"]:
            await _delete(editor["share_id"])
            with store._connect() as db:
                db.execute("DELETE FROM bitrix_review_editors WHERE material_id=? AND share_id=?",
                           (material["id"], editor["share_id"]))
        current = await _shares(folder)
        for uid, share_id in tracked.items():
            if uid not in desired:
                if uid in current and int(current[uid]["id"]) == share_id and (not scoped or int(current[uid].get('permissions',0))==1):
                    await _delete(share_id)
                with store._connect() as db:
                    db.execute("DELETE FROM bitrix_meeting_shares WHERE material_id=? AND uid=?",
                               (material["id"], uid))
        for uid in sorted(desired - current.keys()):
            with identity.service_scope():
                item = await nc._json("POST", _SHARES, json_data={
                    "path": "/" + folder, "shareType": 0, "shareWith": uid, "permissions": 1})
            with store._connect() as db:
                db.execute("INSERT OR REPLACE INTO bitrix_meeting_shares VALUES(?,?,?)",
                           (material["id"], uid, int(item["id"])))
        return owner_uid == "meeting_bot" or owner_uid in desired and owner_uid in await _shares(folder)
