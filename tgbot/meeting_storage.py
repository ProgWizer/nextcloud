"""Stable Nextcloud locations for newly processed meeting materials.

Existing materials keep their legacy folders. New locations are reserved in
SQLite before any WebDAV write, so a retry uses exactly the same destination.
"""

from __future__ import annotations

import os
import re
import unicodedata
from urllib.parse import quote

import workflow_store as store

_ID = re.compile(r"[A-Za-z0-9_-]{1,96}\Z")
_BAD_COMPONENT = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]')


def initialize() -> None:
    with store._connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS meeting_project_folders (
            server TEXT NOT NULL, board_id INTEGER NOT NULL, folder_name TEXT NOT NULL,
            title TEXT NOT NULL, created_at INTEGER NOT NULL,
            PRIMARY KEY(server,board_id))""")


def _safe_component(value: str) -> str:
    name = unicodedata.normalize("NFC", str(value or ""))
    name = _BAD_COMPONENT.sub(" ", name)
    name = re.sub(r"\s+", " ", name).strip(" .") or "Без названия"
    while len(name.encode("utf-8")) > 180:
        name = name[:-1].rstrip(" .")
    return name or "Без названия"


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
        group = "Входящие"
    return f"{root}/{group}/Встречи/{material_id}"


def project_details_for(material_id: str) -> dict | None:
    """Return only the explicitly linked Deck board and its saved title."""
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


async def relocate(material_id: str, user_id: int, board_id: int) -> bool:
    """Move a new-layout meeting after explicit project assignment."""
    import identity
    import nextcloud_objects as nc

    destination = folder_for_project(material_id, board_id)
    if not destination:
        return False
    with store._connect() as db:
        row = db.execute("SELECT storage_folder FROM materials WHERE id=? AND user_id=?",
                         (material_id, user_id)).fetchone()
    if not row or not row[0]:
        return False  # Legacy material: never infer or move its old files.
    source = row[0]
    if source == destination:
        return True
    # Project folders that already contain material are left in place. Only
    # move an inbox item when its project is explicitly assigned later.
    if source != folder(material_id):
        return False
    if not source.endswith('/Встречи/' + material_id):
        raise ValueError('Unexpected source folder')
    require_service_account()
    from project_file_access import _shares, _delete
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
        db.execute('UPDATE materials SET storage_folder=? WHERE id=? AND user_id=? AND storage_folder=?',
                   (destination, material_id, user_id, source))
    return True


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
