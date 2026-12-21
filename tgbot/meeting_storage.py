"""Stable Nextcloud locations for newly processed meeting materials.

Existing materials move only through an explicit migration or confirmed
project selection. New locations are reserved in SQLite before any WebDAV
write, so a retry uses exactly the same destination. Source files are retained.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from urllib.parse import quote
from urllib.parse import unquote, urlsplit
import xml.etree.ElementTree as ET

import workflow_store as store

_ID = re.compile(r"[A-Za-z0-9_-]{1,96}\Z")
_BAD_COMPONENT = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]')
RECORDINGS_ROOT = "Транскрибатор_тест/Записи и расшифровки"
NEW_RECORDINGS_ROOT = "Транскрибатор_тест/Записи и встречи"


def recordings_root():
    import app_settings
    return app_settings.path('recordings')
def new_root_for(folder):
    import app_settings
    return app_settings.root_for_folder(folder)
def relative_folder(folder):
    root=new_root_for(folder)
    if root:return folder[len(root)+1:]
    if str(folder).startswith(RECORDINGS_ROOT+'/'):return folder[len(RECORDINGS_ROOT)+1:]
    return ''


def department_storage(folder):
    return bool(new_root_for(folder)) or str(folder or "").startswith(RECORDINGS_ROOT + "/")


def recording_department(folder):
    return relative_folder(folder).split('/')[0]


def can_choose_recording_project(item):
    folder = item.get("storage_folder") or ""
    return (item["kind"] == "meeting" and bool(item.get("recording_name"))
            and department_storage(folder)
            and re.fullmatch(r"[^/]+/\d{2}-\d{2}-\d{4}/[^/]+", relative_folder(folder)) is not None)


async def recording_projects(item=None):
    import project_folders, identity, access_groups, project_file_access
    actor=identity.credentials()
    projects=await project_folders.catalogue()
    if actor.uid in access_groups.settings_admins(actor.base):
        return projects
    return [p for p in projects if await project_file_access.shared_with(project_folders.root()+'/'+p['title'],actor.uid)]


async def move_recording_to_project(material_id, user_id, folder_id, *, publication_author=None):
    from protocol_storage import material_lock, sync_one

    async with material_lock(material_id):
        project = await _move_recording_to_project(material_id, user_id, folder_id)
    await sync_one(material_id, user_id)
    import folder_wiki
    # BookStack follows a project explicitly selected by the owner, preserving the page ID.
    import bookstack_publish
    import logging
    try:
        await folder_wiki.synchronize_one(store.get_material(material_id, user_id))
    except Exception as error:
        logging.warning("Project Wiki move deferred (%s)", type(error).__name__)
    try:
        await bookstack_publish.move_published(material_id, store.get_material(material_id, user_id),author=publication_author)
    except Exception as error:
        logging.warning("BookStack project move deferred (%s); publish again to reconcile", type(error).__name__)
    return project


async def rename_recording_folder(material_id,user_id,title):
    """Rename a finished meeting's folder using native MOVE, preserving file IDs."""
    from protocol_storage import material_lock
    async with material_lock(material_id):
        material=store.get_material(material_id,user_id)
        if not material or not material.get('storage_folder') or not material.get('recording_name'):
            return
        source=material['storage_folder']
        if not new_root_for(source):
            return
        with store._connect() as db:
            busy=db.execute("SELECT 1 FROM media_jobs WHERE material_id=? AND state IN ('queued','running')",(material_id,)).fetchone()
        if busy or material.get('generation_state')=='generating':
            raise ValueError('Сначала дождитесь завершения обработки, затем измените название.')
        clock=re.search(r' — (\d{2}:\d{2})(?: — \d+)?$',source.rsplit('/',1)[-1])
        if not clock:
            raise ValueError('Не удалось определить время записи для переименования папки.')
        destination=source.rsplit('/',1)[0]+'/'+_safe_component(title)+' — '+clock[1]
        await _move_folder(material_id,user_id,source,destination,keep_share=True)


async def _move_recording_to_project(material_id, user_id, folder_id):
    import identity
    import project_file_access

    item = store.get_material(material_id, user_id)
    if not item or not can_choose_recording_project(item):
        raise ValueError("Эту запись уже перенесли или её файл ещё не готов.")
    project = next((row for row in await recording_projects(item) if row["id"] == folder_id), None)
    if not project:
        raise ValueError("Папка проекта недоступна. Обновите список.")
    uid = identity.credentials().uid
    source = item["storage_folder"]
    if not await project_file_access.shared_with(source, uid):
        raise ValueError("Откройте материалы под учётной записью, которой доступна запись.")
    with store._connect() as db:
        if db.execute("SELECT 1 FROM media_jobs WHERE material_id=? AND state IN ('queued','running')",
                      (material_id,)).fetchone():
            raise ValueError("Сначала дождитесь завершения обработки записи.")
    _, date, name = relative_folder(source).split('/')
    root = recordings_root()
    destination = f"{root}/{_safe_component(project['title'])}/{date}/{name.removesuffix(' МСК')}"
    if new_root_for(destination):
        from bitrix_access import verify_private_root

        await verify_private_root(destination.rsplit("/", 1)[0])
    await _move_folder(material_id, user_id, source, destination, keep_share=bool(new_root_for(destination)))
    if new_root_for(destination):
        with store._connect() as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='telemost_jobs'").fetchone():
                db.execute("UPDATE telemost_jobs SET board_id=?,project=?,last_notice=NULL WHERE material_id=? AND user_id=?",
                           (0, project["title"], material_id, user_id))
    from project_wiki import wake
    wake()
    return project["title"]


def recording_folder_name(label):
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2}) (\d{2})-(\d{2}) — (.+)", label)
    if not match:
        raise ValueError("Invalid recording folder label")
    date, hours, minutes, title = match.groups()
    date = datetime.strptime(date, "%Y-%m-%d").strftime("%d-%m-%Y")
    return date, f"{title} — {hours} ч {minutes} мин"


def new_recording_folder_name(label):
    date, name = recording_folder_name(label)
    title, _, clock = name.rpartition(" — ")
    title = re.sub(r"^(?:Телемост|Zoom|Talk) — ", "", title)
    return date, title + " — " + clock.replace(" ч ", ":").removesuffix(" мин")


def artifact_folder(folder, name):
    if department_storage(folder) and not re.fullmatch(r"\d{2}-\d{2}-\d{4}", folder.split("/")[-2]):
        return folder
    if name in {"Протокол.md", "Краткие итоги.md", "Задачи встречи.md"}:
        return f"{folder}/Протоколы"
    if name.startswith("Запись."):
        return f"{folder}/Записи"
    if name.startswith(("Расшифровка.", "Проверенная расшифровка")):
        return f"{folder}/Расшифровки"
    return folder


def inbox_share_folder(folder):
    parent, sep, _ = folder.rpartition("/Встречи/")
    return parent if sep and re.search(r"/Входящие/[^/]+/Входящие$", parent) else folder


def inbox_owner_key(server, uid):
    return hashlib.sha256(f"{server.rstrip('/')}\n{uid}".encode()).hexdigest()[:24]


def initialize() -> None:
    with store._connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS meeting_project_folders (
            server TEXT NOT NULL, board_id INTEGER NOT NULL, folder_name TEXT NOT NULL,
            title TEXT NOT NULL, created_at INTEGER NOT NULL,
            PRIMARY KEY(server,board_id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS meeting_storage_names (
            material_id TEXT PRIMARY KEY, folder_name TEXT NOT NULL, created_at INTEGER NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS meeting_inbox_owners (
            server TEXT NOT NULL, uid TEXT NOT NULL, folder_name TEXT NOT NULL,
            PRIMARY KEY(server,uid))""")


def _safe_component(value: str) -> str:
    name = unicodedata.normalize("NFC", str(value or ""))
    name = _BAD_COMPONENT.sub(" ", name)
    name = re.sub(r"\s+", " ", name).strip(" .") or "Без названия"
    while len(name.encode("utf-8")) > 180:
        name = name[:-1].rstrip(" .")
    return name or "Без названия"


def inbox_owner_name(actor):
    initialize()
    server = actor["server"].rstrip("/")
    uid = actor["uid"]
    base = _safe_component(actor["display_name"] or uid)
    if re.fullmatch(r"[0-9a-f]{24}", base, flags=re.IGNORECASE):
        base = "Личные материалы"
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute("SELECT server, uid, folder_name FROM meeting_inbox_owners").fetchall()
        for row in rows:
            if (row["server"], row["uid"]) == (server, uid):
                return row["folder_name"]
        used = {row["folder_name"].casefold() for row in rows}
        name = base
        number = 2
        while name.casefold() in used:
            name = f"{base} ({number})"
            number += 1
        db.execute("INSERT INTO meeting_inbox_owners VALUES(?,?,?)", (server, uid, name))
        return name


def owns_inbox_name(server, uid, name):
    if name == inbox_owner_key(server, uid):
        return True
    initialize()
    with store._connect() as db:
        return bool(db.execute(
            "SELECT 1 FROM meeting_inbox_owners WHERE server=? AND uid=? AND folder_name=?",
            (server.rstrip("/"), uid, name),
        ).fetchone())


async def rename_owner_inbox(actor, *, apply=False):
    """Rename a verified owner's inbox in place, preserving Nextcloud file IDs and shares."""
    import identity
    import nextcloud_objects as nc
    from project_file_access import _shares

    require_service_account()
    root = os.getenv("MEETING_STORAGE_ROOT", "Встречи проектов").strip(" /\\")
    source = f"{root}/Входящие/{inbox_owner_key(actor['server'], actor['uid'])}"
    destination = f"{root}/Входящие/{inbox_owner_name(actor)}"
    with identity.service_scope():
        credential = identity.credentials()
        if credential.base.rstrip("/") != actor["server"].rstrip("/"):
            raise ValueError("Nextcloud server changed")
        base = f"/remote.php/dav/files/{quote(credential.uid, safe='')}/"
        source_path = base + nc._safe_path(source)
        destination_path = base + nc._safe_path(destination)
        old_status, _ = await nc._request("PROPFIND", source_path, extra_headers={"Depth": "0"},
                                          expected=(207, 404))
        new_status, _ = await nc._request("PROPFIND", destination_path, extra_headers={"Depth": "0"},
                                          expected=(207, 404))
        if old_status == new_status == 207:
            raise ValueError("Both inbox folders exist")
        if old_status == new_status == 404 or not apply:
            return source, destination
        verified_path = source if old_status == 207 else destination
        if actor["uid"] not in await _shares(f"{verified_path}/Входящие"):
            raise ValueError("Inbox owner share could not be verified")
        if old_status == 207:
            await nc._request("MOVE", source_path, extra_headers={
                "Destination": credential.base.rstrip("/") + destination_path, "Overwrite": "F",
            }, expected=(201,))
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        for table, column in (("materials", "storage_folder"), ("meeting_protocol_files", "folder")):
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                db.execute(f"UPDATE {table} SET {column}=? || substr({column}, ?) WHERE instr({column}, ?)=1",
                           (destination, len(source) + 1, source + "/"))
    return source, destination


async def migrate_named_inboxes(*, apply=False):
    """Find legacy inboxes using shares whose recipient matches the old path hash."""
    import identity
    import nextcloud_objects as nc
    from project_file_access import _SHARES

    require_service_account()
    root = os.getenv("MEETING_STORAGE_ROOT", "Встречи проектов").strip(" /\\")
    pattern = re.compile(rf"/{re.escape(root)}/Входящие/([0-9a-f]{{24}})/Входящие/?")
    with identity.service_scope():
        server = identity.credentials().base
        shares = await nc._json("GET", _SHARES)
    if not isinstance(shares, list):
        raise ValueError("Nextcloud did not return a share list")
    owners = {}
    for share in shares:
        uid = share.get("share_with")
        match = pattern.fullmatch(share.get("path", ""))
        if uid and match and int(share["share_type"]) == 0 and match[1] == inbox_owner_key(server, uid):
            owners[uid] = share.get("share_with_displayname") or uid
    initialize()
    with store._connect() as db:
        for row in db.execute("SELECT uid, folder_name FROM meeting_inbox_owners WHERE server=?",
                              (server.rstrip("/"),)):
            owners.setdefault(row["uid"], row["folder_name"])
    result = []
    for uid, name in sorted(owners.items()):
        result.append(await rename_owner_inbox(
            {"server": server, "uid": uid, "display_name": name}, apply=apply))
    return result


def _meeting_folder_base(material_id: str) -> str:
    with store._connect() as db:
        material = db.execute("SELECT source_name,recording_name,created_at FROM materials WHERE id=?",
                              (material_id,)).fetchone()
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        job = db.execute("SELECT stamp,recording_target,original_filename FROM media_jobs WHERE material_id=?",
                         (material_id,)).fetchone() if "media_jobs" in tables else None
        telemost_job = db.execute("SELECT created FROM telemost_jobs WHERE material_id=?",
                                  (material_id,)).fetchone() if "telemost_jobs" in tables else None
        session = None
        if {"conference_imports", "conference_sessions"} <= tables:
            session = db.execute("""SELECT s.call_start FROM conference_imports i
                JOIN conference_sessions s ON s.id=i.session_id WHERE i.material_id=?""",
                                 (material_id,)).fetchone()
    if not material:
        raise ValueError("Unknown meeting")

    source_name = str(material["source_name"] or "")
    stamp = str(job["stamp"] or "") if job else ""
    target = str(job["recording_target"] or "") if job else ""
    zone_name = os.getenv("MEETING_TIMEZONE", "Europe/Moscow")
    try:
        zone = ZoneInfo(zone_name)
    except Exception:
        zone = timezone.utc
    call_start = int(session["call_start"] or 0) if session else 0
    recording = re.match(r"^(\d{4}-\d{2}-\d{2})_(\d{2}-\d{2}-\d{2})", stamp)
    if not recording:
        recording = re.match(r"^(\d{4}-\d{2}-\d{2})_(\d{2}-\d{2}-\d{2})", target)
    if not recording:
        recording = re.match(r"^(\d{4}-\d{2}-\d{2})_(\d{2}-\d{2}-\d{2})",
                             str(material["recording_name"] or ""))
    if call_start > 0:
        moment = datetime.fromtimestamp(call_start, zone)
    elif recording and not source_name.casefold().startswith("телемост") and "telemost" not in target.casefold():
        moment = None
        date, clock = recording.groups()
    else:
        created_at = int((telemost_job["created"] if telemost_job else material["created_at"]) or 0)
        created_at = created_at or int(datetime.now(timezone.utc).timestamp())
        moment = datetime.fromtimestamp(created_at, zone)
    if moment is not None:
        date, clock = moment.strftime("%Y-%m-%d"), moment.strftime("%H-%M-%S")

    # Folder labels must be human-readable. The generated recording filename
    # contains provider/session tokens, so prefer the original meeting title.
    title = source_name
    title = os.path.basename(title.replace("\\", "/"))
    stem, suffix = os.path.splitext(title)
    if suffix.casefold() in {".aac", ".flac", ".m4a", ".m4v", ".mkv", ".mov", ".mp3", ".mp4", ".oga",
                             ".ogg", ".opus", ".wav", ".webm", ".wma", ".avi"}:
        title = stem
    title = title.strip(" .")
    title = re.sub(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_", "", title)
    title = re.sub(r"^[0-9a-f]{6,16}_", "", title, flags=re.IGNORECASE)
    title = re.sub(r"^(?:Телемост|Zoom|Talk)\s*[·:—-]\s*", "", title, flags=re.IGNORECASE).strip()
    telemost = source_name.casefold().startswith("телемост") or "telemost" in target.casefold()
    if re.fullmatch(r"(?:телемост|telemost|zoom|talk|входящие|без названия|без темы|запись|"
                    r"audio|video|recording|voice[-_ ]message|video[-_ ]note)", title, re.I):
        title = ""
    if telemost:
        return _safe_component(f"{date} {clock[:5]} — Телемост" + (f" — {title}" if title else ""))
    if source_name.casefold().startswith("talk"):
        return _safe_component(f"{date} {clock[:5]} — Talk" + (f" — {title}" if title else ""))
    if source_name.casefold().startswith("zoom") or "zoom" in target.casefold():
        return _safe_component(f"{date} {clock[:5]} — Zoom" + (f" — {title}" if title else ""))
    if not title:
        extension = os.path.splitext(str(job["original_filename"] if job else source_name))[1].casefold()
        original = str(job["original_filename"] if job else source_name)
        title = ("Голосовое сообщение" if re.fullmatch(r"voice-message\.[a-z0-9]+", original, re.I)
                 else "Аудиофайл" if extension in {".aac", ".flac", ".m4a", ".mp3", ".oga", ".ogg", ".opus", ".wav", ".wma"}
                 else "Видеофайл" if extension in {".m4v", ".mkv", ".mov", ".mp4", ".webm", ".avi"} else "Запись встречи")
    return _safe_component(f"{date} {clock[:5]} — {title}")


def _meeting_folder_name(material_id: str) -> str:
    base = _meeting_folder_base(material_id)
    initialize()
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT folder_name FROM meeting_storage_names WHERE material_id=?",
                         (material_id,)).fetchone()
        if row:
            return str(row["folder_name"])
        used = {str(row[0]).casefold() for row in db.execute(
            "SELECT folder_name FROM meeting_storage_names")}
        candidate = base
        suffix = 2
        while candidate.casefold() in used:
            candidate = _safe_component(f"{base} ({suffix})")
            suffix += 1
        db.execute("INSERT INTO meeting_storage_names VALUES(?,?,strftime('%s','now'))",
                   (material_id, candidate))
        return candidate


def folder(material_id: str, board_id: int = 0, project_name: str | None = None) -> str:
    if not _ID.fullmatch(material_id):
        raise ValueError("Invalid material ID")
    board_id = int(board_id)
    if board_id < 0:
        raise ValueError("Invalid project ID")
    root = os.getenv("MEETING_STORAGE_ROOT", "Встречи проектов").strip(" /\\")
    if not root or any(part in {".", ".."} for part in root.replace("\\", "/").split("/")):
        raise ValueError("Invalid storage root")
    if board_id:
        if not project_name:
            raise ValueError("Deck project name is required")
        group = f"Проекты/{_safe_component(project_name)}"
    else:
        with store._connect() as db:
            owner = db.execute("SELECT user_id FROM materials WHERE id=?", (material_id,)).fetchone()
        if not owner:
            raise ValueError("Unknown meeting")
        from identity import binding

        actor = binding(int(owner["user_id"]))
        group = (f"Входящие/{inbox_owner_name(actor)}/Входящие"
                 if actor and actor['status'] == 'active' else "Входящие")
    return f"{root}/{group}/Встречи/{_meeting_folder_name(material_id)}"


def project_details_for(material_id: str) -> dict | None:
    """Return the explicit conference project or a confirmed voice-task board."""
    with store._connect() as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'bitrix_meeting_projects' in tables:
            chosen=db.execute('SELECT board_id,project_name,server FROM bitrix_meeting_projects WHERE material_id=?',(material_id,)).fetchone()
            if chosen:
                return dict(chosen)
        for table in ("telemost_jobs", "zoom_jobs"):
            if table in tables:
                row = db.execute(f"SELECT board_id,project AS project_name,server FROM {table} WHERE material_id=?",
                                 (material_id,)).fetchone()
                if row:
                    return {"board_id": max(0, int(row["board_id"] or 0)),
                            "project_name": str(row["project_name"] or "").strip(),
                            "server": str(row["server"] or "").rstrip("/")}
        # Voice-card recordings start in Inbox because no task board is known at
        # upload time. Once a task is published, use its saved board only when
        # the task URL belongs to the user's current Nextcloud identity.
        candidates = []
        if "identities" in tables and "items" in tables and "drafts" in tables:
            rows = db.execute("""SELECT i.payload_json,i.resource_url,x.server
                FROM materials m JOIN drafts d ON d.id=m.draft_id
                JOIN items i ON i.draft_id=d.id AND i.kind='task' AND i.status='done'
                JOIN identities x ON x.telegram_id=d.user_id AND x.status='active'
                WHERE m.id=? AND m.user_id=d.user_id AND m.kind='voice_card'""",
                              (material_id,)).fetchall()
            for row in rows:
                server = str(row["server"] or "").rstrip("/")
                resource_url = str(row["resource_url"] or "")
                if not server or not resource_url.startswith(server + "/apps/deck/"):
                    continue
                try:
                    payload = json.loads(row["payload_json"] or "{}")
                    board_id = int(payload.get("board_id") or 0)
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                project_name = str(payload.get("board_name") or payload.get("board_title") or "").strip()
                if board_id > 0 and project_name:
                    candidates.append((server, board_id, project_name))
        unique = set(candidates)
        if len(unique) == 1:
            server, board_id, project_name = unique.pop()
            return {"board_id": board_id, "project_name": project_name, "server": server}
        if unique:
            return None
        if {"conference_imports", "conference_sessions"} <= tables:
            columns = {row[1] for row in db.execute("PRAGMA table_info(conference_imports)")}
            title = "i.project_name" if "project_name" in columns else "''"
            row = db.execute(f"""SELECT s.board_id,{title} AS project_name,i.server FROM conference_imports i
                JOIN conference_sessions s ON s.id=i.session_id
                WHERE i.material_id=?""", (material_id,)).fetchone()
            if row:
                return {"board_id": max(0, int(row["board_id"] or 0)),
                        "project_name": str(row["project_name"] or "").strip(),
                        "server": str(row["server"] or "").rstrip("/")}
    return None


def project_for(material_id: str) -> int:
    details = project_details_for(material_id)
    return max(0, int(details["board_id"] or 0)) if details else 0


def _project_folder_name(server: str, board_id: int, title: str) -> str:
    initialize()
    server = str(server or "").rstrip("/")
    title = str(title or "").strip()
    if not title:
        raise ValueError("Deck project name is required")
    base = _safe_component(title)
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT folder_name FROM meeting_project_folders WHERE server=? AND board_id=?",
                         (server, int(board_id))).fetchone()
        if row:
            return str(row["folder_name"])
        used = {str(row[0]).casefold() for row in db.execute(
            "SELECT folder_name FROM meeting_project_folders WHERE server=?", (server,))}
        candidate = base
        suffix = 2
        while candidate.casefold() in used:
            candidate = _safe_component(f"{base} ({suffix})")
            suffix += 1
        db.execute("INSERT INTO meeting_project_folders VALUES(?,?,?,?,strftime('%s','now'))",
                   (server, int(board_id), candidate, title))
        return candidate


def folder_for_project(material_id: str, board_id: int | None = None) -> str | None:
    details = project_details_for(material_id)
    if not details:
        return None
    actual_id = int(details["board_id"] or 0)
    if not actual_id or (board_id is not None and actual_id != int(board_id)):
        return None
    title = details["project_name"]
    if not title:
        return None
    name = _project_folder_name(details["server"], actual_id, title)
    return folder(material_id, actual_id, name)


def folder_for_material(material_id: str) -> str:
    return folder_for_project(material_id) or folder(material_id)


def legacy_folder(material_id: str, board_id: int = 0) -> str:
    """Old path format used the internal material ID as the folder name."""
    current = folder_for_project(material_id, board_id) if board_id else folder(material_id, 0)
    if not current:
        return ""
    parent = current.rsplit("/", 1)[0]
    if not board_id:
        parent = re.sub(r"/Входящие/[^/]+/Входящие/Встречи$", "/Входящие/Встречи", parent)
    return parent + "/" + material_id


def is_inbox_folder(value: str) -> bool:
    parts = str(value or "").strip(" /\\").replace("\\", "/").split("/")
    return any(parts[index:index + 2] == ["Входящие", "Встречи"]
               for index in range(max(0, len(parts) - 1)))


async def reserve_recording(material_id, user_id):
    import identity, project_folders, bitrix_access
    item=store.get_material(material_id,user_id)
    if not item or item['kind']!='meeting' or item['storage_folder'] or any(item[k] for k in ('recording_name','transcript_name','checked_name')):
        return reserve(material_id,user_id)
    with store._connect() as db:
        run=db.execute('SELECT project FROM telemost_jobs WHERE material_id=?',(material_id,)).fetchone()
        event=db.execute('SELECT project_hint FROM bitrix_recording_events WHERE material_id=?',(material_id,)).fetchone()
    hint=(event[0] if event and event[0] else run[0] if run else '')
    available=await project_folders.catalogue()
    selected=next((p for p in available if p['title'].casefold()==hint.casefold()),None)
    project=selected['title'] if selected and selected['title']!='Входящие' else project_folders.DEFAULT
    date,name=new_recording_folder_name(_meeting_folder_base(material_id))
    parent=f'{recordings_root()}/{project}/{date}'
    await bitrix_access.verify_private_root(parent)
    return reserve(material_id,user_id,target=f'{parent}/{name}')


def bitrix_event_project(material_id):
    with store._connect() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='bitrix_recording_events'").fetchone():
            return None
        row = db.execute("SELECT project_hint FROM bitrix_recording_events WHERE material_id=?",
                         (material_id,)).fetchone()
        return row["project_hint"] if row else None


def reserve(material_id: str, user_id: int, *, target=None) -> str:
    """Return the persisted folder; never move a legacy material implicitly."""
    with store._connect() as db:
        row = db.execute("SELECT storage_folder,recording_name,transcript_name,checked_name "
                         "FROM materials WHERE id=? AND user_id=?", (material_id, user_id)).fetchone()
        if row is None:
            raise ValueError("Unknown material")
        if row["storage_folder"]:
            return row["storage_folder"]
        if any(row[key] for key in ("recording_name", "transcript_name", "checked_name")):
            return ""
    target = target or folder_for_material(material_id)
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT storage_folder,recording_name,transcript_name,checked_name "
                         "FROM materials WHERE id=? AND user_id=?", (material_id, user_id)).fetchone()
        if row is None:
            raise ValueError("Unknown material")
        if row["storage_folder"]:
            return row["storage_folder"]
        if any(row[key] for key in ("recording_name", "transcript_name", "checked_name")):
            return ""
        if new_root_for(target):
            parent = target.rsplit("/", 1)[0] + "/"
            used = {str(row[0]).casefold() for row in db.execute(
                "SELECT storage_folder FROM materials WHERE instr(storage_folder,?)=1", (parent,))}
            base = target
            number = 2
            while target.casefold() in used:
                target = f"{base} — {number}"
                number += 1
        db.execute("UPDATE materials SET storage_folder=? WHERE id=? AND user_id=? AND storage_folder=''",
                   (target, material_id, user_id))
        return target


def require_service_account() -> None:
    configured = os.getenv("NEXTCLOUD_USER", "").strip()
    if configured != "meeting_bot":
        raise RuntimeError("NEXTCLOUD_USER must be meeting_bot for project storage")


async def _move_folder(material_id: str, user_id: int, source: str, destination: str, *,
                       keep_share=False) -> bool:
    import identity
    import nextcloud_objects as nc

    if source == destination:
        return True
    require_service_account()
    from project_file_access import _shares, _delete
    if not keep_share:
        with identity.acting_as(user_id):
            owner_uid = identity.credentials().uid
    with identity.service_scope():
        credential = identity.credentials()
        base = f"{credential.base}/remote.php/dav/files/{quote(credential.uid, safe='')}"
        def dav_path(value):
            return f"/remote.php/dav/files/{quote(credential.uid, safe='')}/{nc._safe_path(value)}"
        async def exists(value):
            status, _ = await nc._request('PROPFIND', dav_path(value),
                data=b'<d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/></d:prop></d:propfind>',
                extra_headers={'Depth': '0', 'Content-Type': 'application/xml'}, expected=(207, 404))
            return status == 207
        if not await exists(source):
            if not await exists(destination):
                raise ValueError('Neither source nor destination exists')
            moved = True
        else:
            if await exists(destination):
                raise ValueError('Destination already exists')
            moved = False
    with identity.service_scope():
        parent = destination.rsplit('/', 1)[0]
        current = ''
        for component in parent.split('/'):
            current += '/' + component
            await nc._request('MKCOL', dav_path(current), expected=(201, 405))
        if not moved:
            try:
                await nc._request('MOVE', dav_path(source),
                    extra_headers={'Destination': base + '/' + nc._safe_path(destination), 'Overwrite': 'F'},
                    expected=(201,))
            except Exception:
                if await exists(source) or not await exists(destination):
                    raise
    if not keep_share:
        previous = (await _shares(destination)).get(owner_uid)
        if previous and previous.get('id'):
            await _delete(previous['id'])
    with store._connect() as db:
        changed = db.execute('UPDATE materials SET storage_folder=? WHERE id=? AND user_id=? AND storage_folder=?',
                             (destination, material_id, user_id, source)).rowcount
        if changed:
            db.execute("""UPDATE meeting_protocol_files SET folder=? || substr(folder, ?)
                          WHERE material_id=? AND user_id=? AND (folder=? OR instr(folder,?)=1)""",
                       (destination, len(source)+1, material_id, user_id, source, source + "/"))
    return True


async def normalize_inbox(material_id: str, user_id: int) -> bool:
    """Rename an older ID-based inbox folder and keep it private to its owner."""
    import identity
    import project_file_access

    with store._connect() as db:
        row = db.execute("SELECT storage_folder FROM materials WHERE id=? AND user_id=?",
                         (material_id, user_id)).fetchone()
    if not row or not row["storage_folder"]:
        return False
    source = str(row["storage_folder"])
    destination = folder(material_id)
    if source != destination:
        if source != legacy_folder(material_id) or not is_inbox_folder(source):
            return False
        if not await _move_folder(material_id, user_id, source, destination):
            return False
    with identity.acting_as(user_id):
        owner_uid = identity.credentials().uid
    return await project_file_access.share_inbox(destination, owner_uid)


async def relocate(material_id: str, user_id: int, board_id: int) -> bool:
    """Move one named meeting folder into its selected project."""
    destination = folder_for_project(material_id, board_id)
    if not destination:
        return False
    with store._connect() as db:
        row = db.execute("SELECT storage_folder FROM materials WHERE id=? AND user_id=?",
                         (material_id, user_id)).fetchone()
    if not row or not row["storage_folder"]:
        return False  # Legacy material: never infer or move its old files.
    source = str(row["storage_folder"])
    if source == destination:
        return True
    allowed = {folder(material_id), folder(material_id, 0), legacy_folder(material_id),
               legacy_folder(material_id, board_id)}
    old_inbox_parent = legacy_folder(material_id).rsplit("/", 1)[0]
    if source.rsplit("/", 1)[0] == old_inbox_parent:
        allowed.add(source)
    if source not in allowed:
        return False
    return await _move_folder(material_id, user_id, source, destination)


async def finalize_project(material_id: str, user_id: int) -> bool:
    """Apply a late project choice after processing and refresh its shares."""
    import identity
    import project_file_access

    board_id = project_for(material_id)
    if not board_id:
        return False
    with store._connect() as db:
        row = db.execute("SELECT storage_folder,recording_name FROM materials WHERE id=? AND user_id=?",
                         (material_id, user_id)).fetchone()
    if not row or not row['storage_folder'] or not row['recording_name']:
        return False
    destination = folder_for_project(material_id, board_id)
    if not destination:
        return False
    if not await relocate(material_id, user_id, board_id):
        return False
    actor = identity.credentials()
    target = destination.rsplit('/Встречи/', 1)[0]
    return await project_file_access.sync(actor.base, board_id, target, user_id)
