"""Stable Nextcloud locations for newly processed meeting materials.

Existing materials keep their legacy folders. New locations are reserved in
SQLite before any WebDAV write, so a retry uses exactly the same destination.
"""

from __future__ import annotations

import os
import re
from urllib.parse import quote

import workflow_store as store

_ID = re.compile(r"[A-Za-z0-9_-]{1,96}\Z")


def folder(material_id: str, board_id: int = 0) -> str:
    if not _ID.fullmatch(material_id):
        raise ValueError("Invalid material ID")
    board_id = int(board_id)
    if board_id < 0:
        raise ValueError("Invalid project ID")
    root = os.getenv("MEETING_STORAGE_ROOT", "Встречи проектов").strip(" /\\")
    if not root or any(part in {".", ".."} for part in root.replace("\\", "/").split("/")):
        raise ValueError("Invalid storage root")
    group = f"Проекты/{board_id}" if board_id else "Входящие"
    return f"{root}/{group}/Встречи/{material_id}"


def project_for(material_id: str) -> int:
    """Use only an explicit project already tied to this material."""
    with store._connect() as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ("telemost_jobs", "zoom_jobs"):
            if table in tables:
                row = db.execute(f"SELECT board_id FROM {table} WHERE material_id=?", (material_id,)).fetchone()
                if row:
                    return max(0, int(row[0] or 0))
        if {"conference_imports", "conference_sessions"} <= tables:
            row = db.execute("""SELECT s.board_id FROM conference_imports i
                JOIN conference_sessions s ON s.id=i.session_id
                WHERE i.material_id=?""", (material_id,)).fetchone()
            if row:
                return max(0, int(row[0] or 0))
    return 0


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
        target = folder(material_id, project_for(material_id))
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

    destination = folder(material_id, board_id)
    with store._connect() as db:
        row = db.execute("SELECT storage_folder FROM materials WHERE id=? AND user_id=?",
                         (material_id, user_id)).fetchone()
    if not row or not row[0]:
        return False  # Legacy material: never infer or move its old files.
    source = row[0]
    if source == destination:
        return True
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
    if not await relocate(material_id, user_id, board_id):
        return False
    actor = identity.credentials()
    target = folder(material_id, board_id).rsplit('/Встречи/', 1)[0]
    return await project_file_access.sync(actor.base, board_id, target, user_id)
