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

import workflow_store as store

_ID = re.compile(r"[A-Za-z0-9_-]{1,96}\Z")
_BAD_COMPONENT = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]')


def artifact_folder(folder, name):
    if name == "Протокол.md":
        return f"{folder}/Протоколы"
    if name.startswith("Запись."):
        return f"{folder}/Записи"
    if name.startswith(("Расшифровка.", "Проверенная расшифровка")):
        return f"{folder}/Расшифровки"
    return folder


def inbox_share_folder(folder):
    parent, sep, _ = folder.rpartition("/Встречи/")
    return parent if sep and re.search(r"/Входящие/[0-9a-f]{24}/Входящие$", parent) else folder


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


def _safe_component(value: str) -> str:
    name = unicodedata.normalize("NFC", str(value or ""))
    name = _BAD_COMPONENT.sub(" ", name)
    name = re.sub(r"\s+", " ", name).strip(" .") or "Без названия"
    while len(name.encode("utf-8")) > 180:
        name = name[:-1].rstrip(" .")
    return name or "Без названия"


def _meeting_folder_base(material_id: str) -> str:
    with store._connect() as db:
        material = db.execute("SELECT source_name,recording_name,created_at FROM materials WHERE id=?",
                              (material_id,)).fetchone()
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        job = db.execute("SELECT stamp,recording_target FROM media_jobs WHERE material_id=?",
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
    title = os.path.splitext(title)[0].strip(" .")
    title = re.sub(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_", "", title)
    title = re.sub(r"^[0-9a-f]{6,16}_", "", title, flags=re.IGNORECASE)
    title = re.sub(r"^(?:Телемост|Zoom)\s*[·:-]\s*", "", title, flags=re.IGNORECASE).strip()
    telemost = source_name.casefold().startswith("телемост") or "telemost" in target.casefold()
    if title.casefold() in {"телемост", "telemost", "zoom"}:
        title = ""
    if title.casefold() == "входящие":
        title = ""
    if telemost:
        return _safe_component(f"{date} {clock[:5]} — Телемост" + (f" — {title}" if title else ""))
    if title:
        return _safe_component(f"{date}_{clock} — {title}")
    return _safe_component(f"{date}_{clock}")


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
        group = (f"Входящие/{inbox_owner_key(actor['server'], actor['uid'])}/Входящие"
                 if actor and actor['status'] == 'active' else "Входящие")
    return f"{root}/{group}/Встречи/{_meeting_folder_name(material_id)}"


def project_details_for(material_id: str) -> dict | None:
    """Return the explicit conference project or a confirmed voice-task board."""
    with store._connect() as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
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
        parent = re.sub(r"/Входящие/[0-9a-f]{24}/Входящие/Встречи$", "/Входящие/Встречи", parent)
    return parent + "/" + material_id


def is_inbox_folder(value: str) -> bool:
    parts = str(value or "").strip(" /\\").replace("\\", "/").split("/")
    return any(parts[index:index + 2] == ["Входящие", "Встречи"]
               for index in range(max(0, len(parts) - 1)))


def reserve(material_id: str, user_id: int) -> str:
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
    target = folder_for_material(material_id)
    with store._connect() as db:
        row = db.execute("SELECT storage_folder,recording_name,transcript_name,checked_name "
                         "FROM materials WHERE id=? AND user_id=?", (material_id, user_id)).fetchone()
        if row is None:
            raise ValueError("Unknown material")
        if row["storage_folder"]:
            return row["storage_folder"]
        if any(row[key] for key in ("recording_name", "transcript_name", "checked_name")):
            return ""
        db.execute("UPDATE materials SET storage_folder=? WHERE id=? AND user_id=? AND storage_folder=''",
                   (target, material_id, user_id))
        return target


def require_service_account() -> None:
    configured = os.getenv("NEXTCLOUD_USER", "").strip()
    if configured != "meeting_bot":
        raise RuntimeError("NEXTCLOUD_USER must be meeting_bot for project storage")


async def _move_folder(material_id: str, user_id: int, source: str, destination: str) -> bool:
    import identity
    import nextcloud_objects as nc

    if source == destination:
        return True
    require_service_account()
    from project_file_access import _shares, _delete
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
    if not moved:
        previous = (await _shares(source)).get(owner_uid)
        if previous and previous.get('id'):
            await _delete(previous['id'])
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
