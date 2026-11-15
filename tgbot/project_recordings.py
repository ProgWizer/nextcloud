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
    ("recording_name", "NEXTCLOUD_RECORDINGS_FOLDER", "Записи встреч", "Исходная запись"),
    ("transcript_name", "NEXTCLOUD_RAW_FOLDER", "Транскрибация встреч", "Исходная расшифровка"),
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


def register_service(board_id, collective_id, page_id):
    """Register the bot-owned project Wiki page for service-context refreshes."""
    if identity.actor_id() is not None:
        raise ValueError("Служебная регистрация Wiki требует технического контекста.")
    actor = identity.credentials()
    service_uid = (os.getenv("NEXTCLOUD_SERVICE_UID") or actor.uid).strip()
    if actor.uid != service_uid:
        raise ValueError("UID служебной Wiki не совпадает с техническим аккаунтом.")
    with store._connect() as db:
        db.execute("""INSERT INTO project_recording_pages
            (server,actor_uid,user_id,board_id,collective_id,page_id) VALUES(?,?,?,?,?,?)
            ON CONFLICT(server,actor_uid,board_id,page_id) DO UPDATE SET
            user_id=0,collective_id=excluded.collective_id
            WHERE project_recording_pages.collective_id=excluded.collective_id
              AND project_recording_pages.user_id<>0""",
            (actor.base.rstrip("/"), actor.uid, 0, int(board_id), int(collective_id), int(page_id)))


def associated(server, board_id, *, owner=None):
    server = str(server or "").rstrip("/")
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
        rows = []
        if branches:
            rows = [dict(row) for row in db.execute(f"""WITH inputs AS ({" UNION ALL ".join(branches)})
                SELECT m.id,m.user_id,m.kind,m.status,m.source_name,m.recording_name,m.transcript_name,m.checked_name,
                       m.protocol_text,m.storage_folder,m.capture_partial,
                       i.actor_uid,COALESCE(NULLIF(i.stamp,0),m.created_at) AS stamp
                FROM inputs i JOIN materials m ON m.id=i.material_id AND m.user_id=i.user_id
                WHERE rtrim(i.server,'/')=? AND i.board_id=? AND m.kind='meeting'
                AND (? IS NULL OR m.user_id=?)
                AND (m.recording_name!='' OR m.transcript_name!='' OR m.checked_name!='' OR m.protocol_text!='')
                ORDER BY stamp DESC,m.id LIMIT ?""", (server, board_id, owner, owner, MAX_RECORDINGS))]

        required = {"items", "drafts", "identities"}
        if required <= tables:
            voice_cards = [dict(row) for row in db.execute("""SELECT DISTINCT
                m.id,m.user_id,m.kind,m.status,m.source_name,m.recording_name,m.transcript_name,m.checked_name,
                m.protocol_text,m.storage_folder,m.capture_partial,x.uid AS actor_uid,
                rtrim(x.server,'/') AS server,m.created_at AS stamp
                FROM materials m JOIN drafts d ON d.id=m.draft_id AND m.user_id=d.user_id
                JOIN items i ON i.draft_id=d.id AND i.kind='task' AND i.status='done'
                JOIN identities x ON x.telegram_id=d.user_id AND x.status='active'
                WHERE m.kind='voice_card' AND rtrim(x.server,'/')=?
                  AND (? IS NULL OR m.user_id=?)
                  AND (m.recording_name!='' OR m.transcript_name!='' OR m.checked_name!='' OR m.protocol_text!='')""",
                (server, owner, owner))]
            project = db.execute("""SELECT folder_name FROM meeting_project_folders
                WHERE server=? AND board_id=?""", (server, int(board_id))).fetchone()
        else:
            voice_cards, project = [], None

    if voice_cards and project:
        import meeting_storage
        expected_folder = (os.getenv("MEETING_STORAGE_ROOT", "Встречи проектов").strip(" /\\")
                           + "/Проекты/" + str(project["folder_name"]) + "/Встречи/")
        for row in voice_cards:
            if not str(row.get("storage_folder") or "").startswith(expected_folder):
                continue  # Inbox and other-project files are never shown on this board.
            details = meeting_storage.project_details_for(row["id"])
            if (details and details["server"] == server
                    and int(details["board_id"]) == int(board_id)
                    and details["project_name"]):
                rows.append(row)

    unique = {(row["id"], int(row["user_id"])): row for row in rows}
    return sorted(unique.values(), key=lambda row: (-int(row.get("stamp") or 0), str(row["id"])))[:MAX_RECORDINGS]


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
                        from meeting_storage import artifact_folder
                        with identity.service_scope():
                            props = await nc._file_properties(artifact_folder(folder_override, name), name)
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
            if row.get("protocol_text"):
                try:
                    import protocol_storage
                    location = protocol_storage.info(row)
                    if location["saved"]:
                        if folder_override:
                            with identity.service_scope():
                                props = await nc._file_properties(location["folder"], location["file_name"])
                        else:
                            props = await nc._file_properties(location["folder"], location["file_name"])
                        item = props.get(OC + "fileid")
                        file_id = item.text if item is not None else None
                        if file_id and re.fullmatch(r"[0-9]{1,20}", file_id):
                            links["Протокол"] = file_id
                except nc.NextcloudError as exc:
                    if exc.status not in {403, 404}:
                        raise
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
            title = str(row.get("source_name") or "")
            if row.get("kind") == "voice_card":
                name = _meeting_title(title)
                title = ("Голосовое сообщение — " + name
                         if name and name.casefold() not in {"voice-message", "voice message", "voice_message"}
                         else "Голосовое сообщение")
            result.append((row["stamp"], row["capture_partial"], title, links))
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


async def private_section(collective, uid, *, allowed_members=()):
    circle = quote(str(collective["circleId"]), safe="")
    members = await nc._json("GET", f"/ocs/v2.php/apps/circles/circles/{circle}/members")
    shares = await nc._json("GET", f"{nc.COLLECTIVES_PATH}/collectives/{int(collective['id'])}/shares")
    if not isinstance(members, list) or not isinstance(shares, list):
        raise ValueError("Не подтверждены права на раздел Wiki.")
    service_uid = (os.getenv("NEXTCLOUD_SERVICE_UID") or os.getenv("NEXTCLOUD_USER", "")).strip()
    allowed = {str(uid), *(str(value) for value in allowed_members if value)}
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


async def project_section(collective, uid, board_id, rows):
    """Check Wiki audience and project-folder access before publishing file links."""
    users = await nc.list_board_users(board_id)
    participants = {str(person["uid"]) for person in users
                    if isinstance(person, dict) and person.get("uid")}
    service_uid = (os.getenv("NEXTCLOUD_SERVICE_UID") or os.getenv("NEXTCLOUD_USER", "")).strip()
    if not participants or (str(uid) != service_uid and str(uid) not in participants):
        return False
    if not await private_section(collective, uid, allowed_members=participants):
        return False

    circle = quote(str(collective["circleId"]), safe="")
    members = await nc._json("GET", f"/ocs/v2.php/apps/circles/circles/{circle}/members")
    if not isinstance(members, list):
        raise ValueError("Не подтверждены участники Wiki.")
    member_uids = {str(member.get("userId") or "") for member in members
                   if isinstance(member, dict) and member.get("userId")}
    if (not member_uids.issubset(participants | ({service_uid} if service_uid else set()))
            or (service_uid and service_uid not in member_uids)):
        return False

    extra_readers = member_uids - {service_uid}
    folders = set()
    for row in rows:
        folder = str(row.get("storage_folder") or "").strip(" /")
        if not folder:
            # Legacy flat folders are shared for one owner, not the whole Deck roster.
            if extra_readers - {str(uid)}:
                return False
            continue
        folders.add(folder.rsplit("/Встречи/", 1)[0])
    if folders:
        import project_file_access
        for folder in folders:
            shared = set(await project_file_access._shares(folder))
            if not extra_readers.issubset(shared):
                return False
    return True


def _meeting_title(value):
    title = os.path.splitext(os.path.basename(str(value or "").replace("\\", "/")))[0]
    title = re.sub(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(?:_[0-9a-fA-F]{6})?_", "", title)
    return title.strip(" ._")[:160]


def wiki_body(records, private, board_readable):
    intro = ("Здесь собраны записи встреч и голосовые сообщения, привязанные к этой доске. "
             "В каждой строке — дата, название "
             "и подтверждённые ссылки на исходную запись, исходную расшифровку, проверенную расшифровку "
             "и протокол. Все файлы остаются в Nextcloud; в Telegram они не копируются.")
    if not board_readable:
        return HEADING + "\n\n" + intro + "\n\nДоступ к доске проекта пока не подтверждён."
    if not private:
        return (HEADING + "\n\n" + intro + "\n\n"
                "Ссылки пока скрыты: состав участников Wiki и доступ к папке проекта не совпадают "
                "с подтверждёнными правами участников Deck.")
    lines = [HEADING, "", intro, ""]
    for stamp, partial, meeting_name, links in records:
        date = display_dates.moment(stamp)
        title = _meeting_title(meeting_name)
        label = f"**{date}**" + (f" — {title}" if title else "")
        if partial:
            label += " · неполная запись"
        files = " · ".join(f"[{artifact}]({url})" for artifact, url in links)
        lines.append(f"- {label} · {files}")
    if not records:
        lines.append("Пока нет файлов встреч, сохранение и доступ к которым подтверждены в Nextcloud.")
    if len(records) == MAX_RECORDINGS:
        lines.append(f"Показаны последние {MAX_RECORDINGS} встреч.")
    return "\n".join(lines)


async def synchronize(target, allowed):
    user, board_id = target["user_id"], target["board_id"]
    service_uid = (os.getenv("NEXTCLOUD_SERVICE_UID") or os.getenv("NEXTCLOUD_USER", "")).strip()
    if user == 0 and target["actor_uid"] == service_uid:
        with identity.service_scope():
            return await _synchronize_service(target, allowed)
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
        board = await readable_board(board_id)
        records = []
        rows = associated(target["server"], board_id) if board else []
        private = bool(board) and await project_section(collective, actor.uid, board_id, rows)
        if private and board:
            sources = await file_ids(rows, lambda owner: owner in allowed())
            visible = await readable_files({ident for row in sources for ident in row["links"].values()})
            records = select_links(sources, visible)
            if associated(target["server"], board_id) != rows:
                return
        previous = stored_block(target, snapshot["text"])
        body = wiki_body(records, private, bool(board)).rstrip() + "\n"
        updated = replace_block(snapshot["text"], board_id, body, previous)
        if updated == snapshot["text"]:
            return
        await identity.validate_current()
        fresh_rows = associated(target["server"], board_id) if board else []
        fresh_private = bool(board) and await project_section(collective, actor.uid, board_id, fresh_rows)
        if binding != identity.binding(user) or private != fresh_private or rows != fresh_rows:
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


async def _synchronize_service(target, allowed):
    board_id = int(target["board_id"])
    actor = identity.credentials()
    if actor.uid != target["actor_uid"] or actor.base.rstrip("/") != target["server"]:
        return
    binding = (actor.base.rstrip("/"), actor.uid)
    collectives = await nc.list_collectives(include_readonly=True)
    collective = next((value for value in collectives
                       if int(value.get("id") or 0) == int(target["collective_id"])), None)
    if not collective or collective.get("level") != 9:
        return
    entries, warnings = await wiki.catalogue(target["collective_id"])
    page = next((entry for entry in entries if int(entry["page"]["id"]) == int(target["page_id"])), None)
    if not page or warnings:
        return
    from project_summary import wiki_snapshot
    snapshot = await wiki_snapshot({"page": page["page"], "collective": collective})
    board = await readable_board(board_id)
    rows = associated(target["server"], board_id) if board else []
    private = bool(board) and await project_section(collective, actor.uid, board_id, rows)
    records = []
    if private:
        sources = await file_ids(rows, lambda owner: owner in allowed())
        visible = await readable_files({ident for row in sources for ident in row["links"].values()})
        records = select_links(sources, visible)
        if associated(target["server"], board_id) != rows:
            return
    previous = stored_block(target, snapshot["text"])
    body = wiki_body(records, private, bool(board)).rstrip() + "\n"
    updated = replace_block(snapshot["text"], board_id, body, previous)
    if updated == snapshot["text"]:
        return
    fresh_rows = associated(target["server"], board_id) if board else []
    fresh_board = await readable_board(board_id)
    fresh_private = bool(fresh_board) and await project_section(collective, actor.uid, board_id, fresh_rows)
    current = identity.credentials()
    if (binding != (current.base.rstrip("/"), current.uid) or rows != fresh_rows
            or bool(board) != bool(fresh_board) or private != fresh_private):
        return
    save_block(target, previous, pending=body, before=_hash(snapshot["text"]), after=_hash(updated))
    try:
        await nc._request("PUT", snapshot["path"], data=updated.encode(),
                          extra_headers={"If-Match": snapshot["version"],
                                         "Content-Type": "text/markdown; charset=utf-8"},
                          expected=(200, 204))
    except nc.NextcloudError as exc:
        if exc.status == 412:
            save_block(target, previous)
        raise
    if (await wiki_snapshot({"page": page["page"], "collective": collective}))["text"] != updated:
        raise ValueError("Запись блока Wiki не подтверждена.")
    save_block(target, body)


async def serve(allowed):
    while True:
        with store._connect() as db:
            targets = [dict(row) for row in db.execute("SELECT * FROM project_recording_pages")]
        for target in targets:
            try:
                async with asyncio.timeout(75):
                    await synchronize(target, allowed)
            except Exception as exc:
                logging.warning("Project recordings Wiki sync deferred (%s)", type(exc).__name__)
        await asyncio.sleep(45)
