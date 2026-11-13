"""Permission-checked project recordings and private Wiki projections."""
import asyncio
import hashlib
import logging
import os
import re
from urllib.parse import quote
import xml.etree.ElementTree as ET

import display_dates
import identity
import nextcloud_objects as nc
import wiki_sources as wiki
import workflow_store as store

MAX_RECORDINGS = 60
FILES = (
    ("recording_name", "NEXTCLOUD_RECORDINGS_FOLDER", "Записи встреч", "Запись"),
    ("checked_name", "NEXTCLOUD_PROCESSED_FOLDER", "Выгрузка встреч", "Проверенная расшифровка"),
)
DAV, OC = "{DAV:}", "{http://owncloud.org/ns}"
HEADING = "## Записи проекта"
LEGACY_START = "<!-- meeting-bot:project-recordings:"
LEGACY_END = "<!-- /meeting-bot:project-recordings -->"
LEGACY_INTRO = "Встречи ниже привязаны к проекту в Телемосте. Файлы открываются с личными правами Nextcloud."
LEGACY_SEED = "<!-- project-wiki:meetings:v1 -->"


def initialize():
    with store._connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS project_recording_pages(
            server TEXT NOT NULL, actor_uid TEXT NOT NULL, user_id INTEGER NOT NULL,
            board_id INTEGER NOT NULL, collective_id INTEGER NOT NULL, page_id INTEGER NOT NULL,
            PRIMARY KEY(server, actor_uid, board_id, page_id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS project_recording_blocks(
            server TEXT NOT NULL, actor_uid TEXT NOT NULL, board_id INTEGER NOT NULL, page_id INTEGER NOT NULL,
            body TEXT, pending_body TEXT, before_hash TEXT, after_hash TEXT,
            PRIMARY KEY(server, actor_uid, board_id, page_id))""")


def register(user, board_id, collective_id, page_id):
    actor = identity.credentials()
    if identity.actor_id() != user:
        raise ValueError("Доступ к проекту изменился.")
    with store._connect() as db:
        db.execute("""INSERT INTO project_recording_pages VALUES(?,?,?,?,?,?)
                      ON CONFLICT(server,actor_uid,board_id,page_id) DO UPDATE SET user_id=excluded.user_id
                      WHERE collective_id=excluded.collective_id AND user_id<>excluded.user_id""",
                   (actor.base.rstrip("/"), actor.uid, user, board_id, collective_id, page_id))


def associated(server, board_id, *, owner=None):
    with store._connect() as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        branches = []
        for name, sql in {
            "telemost_jobs": """SELECT material_id,user_id,server,actor_uid,board_id,created AS stamp
                FROM telemost_jobs WHERE state='done'""",
            "zoom_jobs": """SELECT material_id,user_id,server,actor_uid,board_id,created_ms/1000 AS stamp
                FROM zoom_jobs WHERE state='done'""",
            "conference_imports": """SELECT i.material_id,s.user_id,i.server,i.actor_uid,s.board_id,s.call_start AS stamp
                FROM conference_imports i JOIN conference_sessions s ON i.session_id=s.id
                AND s.server=i.server AND s.actor_uid=i.actor_uid""",
        }.items():
            if name in tables:
                branches.append(sql)
        if not branches:
            return []
        return [dict(row) for row in db.execute(f"""WITH inputs AS ({" UNION ALL ".join(branches)})
            SELECT m.id,m.user_id,m.status,m.recording_name,m.checked_name,m.storage_folder,m.capture_partial,
                   i.actor_uid,COALESCE(NULLIF(i.stamp,0),m.created_at) AS stamp
            FROM inputs i JOIN materials m ON m.id=i.material_id AND m.user_id=i.user_id
            WHERE rtrim(i.server,'/')=? AND i.board_id=? AND m.kind='meeting'
            AND (? IS NULL OR m.user_id=?) AND (m.recording_name!='' OR m.checked_name!='')
            ORDER BY stamp DESC,m.id LIMIT ?""", (server, board_id, owner, owner, MAX_RECORDINGS))]


async def readable_board(board_id):
    return next((board for board in await nc.list_boards(include_readonly=True)
                 if int(board["id"]) == board_id), None)


async def file_ids(rows, authorized):
    """Resolve identity and native file IDs using only the original owner's access."""
    sources = []
    server = identity.credentials().base.rstrip("/")
    for row in rows:
        owner = row["user_id"]
        if not authorized(owner):
            continue
        with identity.acting_as(owner):
            try:
                actor = identity.credentials()
            except identity.IdentityError:
                continue
            if (actor.base.rstrip("/"), actor.uid) != (server, row["actor_uid"]):
                continue
            links = {}
            folder_override = row.get('storage_folder') or ''
            if folder_override:
                import project_file_access
                project_folder = folder_override.rsplit('/Встречи/', 1)[0]
                if not await project_file_access.shared_with(project_folder, actor.uid):
                    continue
            for key, setting, folder, caption in FILES:
                name = row[key]
                if not name or (key == "checked_name" and row["status"] != "passed"):
                    continue
                try:
                    if folder_override:
                        with identity.service_scope():
                            props = await nc._file_properties(folder_override, name)
                    else:
                        props = await nc._file_properties(os.getenv(setting, folder), name)
                except nc.NextcloudError as exc:
                    if exc.status in {403, 404}:
                        continue
                    raise
                item = props.get(OC + "fileid")
                file_id = item.text if item is not None else None
                if file_id and re.fullmatch(r"[0-9]{1,20}", file_id):
                    links[caption] = file_id
            if links:
                sources.append({**row, "links": links})
    return sources


async def readable_files(ids):
    if not ids:
        return set()
    actor = identity.credentials()
    # Query the authenticated user's DAV mount tree by native file ID.
    # A shared file may have a completely different path in this account.
    scope = "/files/" + quote(actor.uid, safe="")
    clauses = "".join(f"<d:eq><d:prop><oc:fileid/></d:prop><d:literal>{ident}</d:literal></d:eq>"
                      for ident in sorted(ids))
    where = f"<d:or>{clauses}</d:or>" if len(ids) > 1 else clauses
    body = (f'<d:searchrequest xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns"><d:basicsearch>'
            f'<d:select><d:prop><oc:fileid/></d:prop></d:select>'
            f'<d:from><d:scope><d:href>{scope}</d:href><d:depth>infinity</d:depth></d:scope></d:from>'
            f'<d:where>{where}</d:where></d:basicsearch></d:searchrequest>').encode()
    _, raw = await nc._request("SEARCH", "/remote.php/dav/", data=body,
                               extra_headers={"Content-Type": "text/xml; charset=utf-8"}, expected=(207,),
                               response_limit=512 * 1024)
    root = ET.fromstring(raw)
    if root.tag != DAV + "multistatus":
        raise ValueError("Nextcloud не подтвердил доступ к файлам.")
    found = set()
    for response in root.findall(DAV + "response"):
        for propstat in response.findall(DAV + "propstat"):
            if " 200 " in propstat.findtext(DAV + "status", ""):
                found.add(propstat.findtext(f"{DAV}prop/{OC}fileid"))
    return ids & found


def select_links(sources, visible):
    result = []
    for row in sources:
        links = [(label, nc.file_browser_url(ident))
                 for label, ident in row["links"].items() if ident in visible]
        if links:
            result.append((row["stamp"], row["capture_partial"], links))
    return result


async def view(board_id, authorized):
    user = identity.actor_id()
    binding = identity.binding(user)
    board = await readable_board(board_id)
    if not board:
        raise ValueError("Проект недоступен.")
    server = identity.credentials().base.rstrip("/")
    sources = await file_ids(associated(server, board_id), authorized)
    visible = await readable_files({ident for row in sources for ident in row["links"].values()})
    await identity.validate_current()
    if binding != identity.binding(user) or not await readable_board(board_id):
        raise ValueError("Доступ к проекту изменился. Откройте список заново.")
    return board, select_links(sources, visible)


def _hash(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _block_key(target):
    return tuple(target[key] for key in ("server", "actor_uid", "board_id", "page_id"))


def save_block(target, body, *, pending=None, before=None, after=None):
    with store._connect() as db:
        db.execute("""INSERT INTO project_recording_blocks VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(server, actor_uid, board_id, page_id) DO UPDATE SET
            body=excluded.body, pending_body=excluded.pending_body,
            before_hash=excluded.before_hash, after_hash=excluded.after_hash""",
                   (*_block_key(target), body, pending, before, after))


def stored_block(target, text):
    with store._connect() as db:
        row = db.execute("""SELECT * FROM project_recording_blocks
            WHERE server=? AND actor_uid=? AND board_id=? AND page_id=?""", _block_key(target)).fetchone()
    if not row:
        return None
    body = row["body"]
    if row["pending_body"] is not None:
        checksum = _hash(text)
        if checksum == row["after_hash"]:
            body = row["pending_body"]
        elif checksum != row["before_hash"]:
            raise ValueError("Страница изменилась во время обновления списка записей.")
        save_block(target, body)
    return body


def replace_block(text, board_id, body, previous=None):
    """Migrate a verified legacy block or replace the exact last published text."""
    heading_count = len(re.findall(r"(?m)^" + re.escape(HEADING) + r"$", text))
    if previous is not None:
        if heading_count != 1 or text.count(previous) != 1:
            raise ValueError("Блок записей отредактирован вручную.")
        return text.replace(previous, body, 1)
    if LEGACY_START in text or LEGACY_END in text:
        prefix = f"{LEGACY_START}v1:{board_id}:"
        pattern = re.escape(prefix) + r"([a-f0-9]{64}) -->\n(.*?)" + re.escape(LEGACY_END) + r"\n?"
        match = re.search(pattern, text, re.S)
        if not match or text.count(LEGACY_START) != 1 or text.count(LEGACY_END) != 1 or heading_count > 1:
            raise ValueError("Блок записей повреждён.")
        if _hash(match[2]) != match[1]:
            raise ValueError("Блок записей отредактирован вручную.")
        intro = text[:match.start()]
        for line in (LEGACY_SEED, LEGACY_INTRO):
            intro = re.sub(r"(?m)^" + re.escape(line) + r"\n(?:\n)?", "", intro, count=1)
        return intro + body + text[match.end():]
    if heading_count:
        raise ValueError("На странице уже есть раздел записей.")
    separator = "" if not text or text.endswith("\n\n") else "\n" if text.endswith("\n") else "\n\n"
    return text + separator + body


async def private_section(collective, uid):
    circle = quote(str(collective["circleId"]), safe="")
    members = await nc._json("GET", f"/ocs/v2.php/apps/circles/circles/{circle}/members")
    shares = await nc._json("GET", f"{nc.COLLECTIVES_PATH}/collectives/{int(collective['id'])}/shares")
    if not isinstance(members, list) or not isinstance(shares, list):
        raise ValueError("Не подтверждены права на раздел Wiki.")
    service_uid = (os.getenv("NEXTCLOUD_SERVICE_UID") or os.getenv("NEXTCLOUD_USER", "")).strip()
    allowed = {str(uid)}
    if service_uid:
        allowed.add(service_uid)
    by_uid = {str(member.get("userId") or ""): member for member in members
              if isinstance(member, dict) and member.get("userId")}
    owner = by_uid.get(str(uid))
    service_member = by_uid.get(service_uid) if service_uid else None
    if (not set(by_uid).issubset(allowed) or not owner or owner.get("level") != 9
            or (service_uid and service_uid != str(uid) and service_member
                and service_member.get("level") != 1)
            or shares or collective.get("shareToken")):
        return False
    files_shares = await nc._json("GET", "/ocs/v2.php/apps/files_sharing/api/v1/shares?format=json")
    if not isinstance(files_shares, list):
        raise ValueError("Не подтверждены файловые права на Wiki.")
    folder = "/" + (await wiki.user_folder()).strip("/") + "/" + collective["name"]
    paths = [str(share.get("path") or "").rstrip("/") for share in files_shares]
    return not any(path and (path == folder or path.startswith(folder + "/")
                             or folder.startswith(path + "/")) for path in paths)


def wiki_body(records, private, board_readable, chat_link):
    if not private:
        return HEADING + "\n\n" + chat_link
    if not board_readable:
        return HEADING + "\n\nДоступ к проекту пока не подтверждён."
    lines = [HEADING, "", chat_link, ""]
    for stamp, partial, links in records:
        date = display_dates.moment(stamp) + (" · неполная запись" if partial else "")
        files = " · ".join(f"[{label}]({url})" for label, url in links)
        lines.append(f"- **{date}** · {files}")
    if not records:
        lines.append("Пока нет сохранённых доступных файлов, привязанных к проекту.")
    if len(records) == MAX_RECORDINGS:
        lines.append(f"Показаны последние {MAX_RECORDINGS} встреч.")
    return "\n".join(lines)


async def synchronize(target, allowed, bot_username):
    user, board_id = target["user_id"], target["board_id"]
    if user not in allowed():
        return
    with identity.acting_as(user):
        await identity.validate_current()
        actor = identity.credentials()
        if (actor.base.rstrip("/"), actor.uid) != (target["server"], target["actor_uid"]):
            return
        binding = identity.binding(user)
        values = await nc.list_collectives()
        collective = next((value for value in values if int(value["id"]) == target["collective_id"]), None)
        if not collective or collective.get("level") != 9:
            return
        entries, warnings = await wiki.catalogue(target["collective_id"])
        page = next((entry for entry in entries if int(entry["page"]["id"]) == target["page_id"]), None)
        if not page or warnings:
            return
        from project_summary import wiki_snapshot
        snapshot = await wiki_snapshot({"page": page["page"], "collective": collective})
        private = await private_section(collective, actor.uid)
        board = await readable_board(board_id)
        records = []
        if private and board:
            rows = associated(target["server"], board_id)
            sources = await file_ids(rows, lambda owner: owner in allowed())
            visible = await readable_files({ident for row in sources for ident in row["links"].values()})
            records = select_links(sources, visible)
            if associated(target["server"], board_id) != rows:
                return
        link = f"[Записи проекта в Telegram](https://t.me/{bot_username}?start=project-recordings_{board_id})"
        previous = stored_block(target, snapshot["text"])
        body = wiki_body(records, private, bool(board), link).rstrip() + "\n"
        updated = replace_block(snapshot["text"], board_id, body, previous)
        if updated == snapshot["text"]:
            return
        await identity.validate_current()
        if binding != identity.binding(user) or private != await private_section(collective, actor.uid):
            return
        if bool(board) != bool(await readable_board(board_id)):
            return
        save_block(target, previous, pending=body, before=_hash(snapshot["text"]), after=_hash(updated))
        try:
            await nc._request("PUT", snapshot["path"], data=updated.encode(),
                              extra_headers={"If-Match": snapshot["version"], "Content-Type": "text/markdown; charset=utf-8"},
                              expected=(200, 204))
        except nc.NextcloudError as exc:
            if exc.status == 412:
                save_block(target, previous)
            raise
        if (await wiki_snapshot({"page": page["page"], "collective": collective}))["text"] != updated:
            raise ValueError("Запись блока Wiki не подтверждена.")
        save_block(target, body)


async def serve(allowed, bot):
    account = await bot.me()
    while True:
        with store._connect() as db:
            targets = [dict(row) for row in db.execute("SELECT * FROM project_recording_pages")]
        for target in targets:
            try:
                async with asyncio.timeout(75):
                    await synchronize(target, allowed, account.username)
            except Exception as exc:
                logging.warning("Project recordings Wiki sync deferred (%s)", type(exc).__name__)
        await asyncio.sleep(45)
