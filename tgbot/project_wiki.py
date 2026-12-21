"""Service-owned project portal and permission-scoped project Wiki sections."""
import asyncio
import json
import logging
import os
import re
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import display_dates
import identity
import nextcloud_objects as nc
import project_recordings as recordings
import project_summary as summary
import task_control
import task_schema
import wiki_sources as wiki
import workflow_store as store
from protocol_links import markdown_label

NAME = "Моя база знаний проектов"
INDEX = "## Доступные проекты"
MATERIALS = "## Материалы проекта"
MEETINGS = "Встречи и записи"
PORTAL_NAME = "Проекты"
PORTAL_INDEX = "## Проекты"
_wake = None


def initialize():
    with store._connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS project_wiki_nodes(
            server TEXT NOT NULL, uid TEXT NOT NULL, role TEXT NOT NULL,
            name TEXT NOT NULL, remote_id INTEGER,
            PRIMARY KEY(server, uid, role))""")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS project_wiki_page_ids
            ON project_wiki_nodes(server,uid,remote_id) WHERE role<>'section' AND remote_id IS NOT NULL""")
        db.execute("""CREATE TABLE IF NOT EXISTS project_wiki_shared_sections(
            server TEXT NOT NULL, service_uid TEXT NOT NULL, board_id INTEGER NOT NULL,
            collective_id INTEGER NOT NULL, page_id INTEGER NOT NULL, title TEXT NOT NULL,
            PRIMARY KEY(server,service_uid,board_id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS project_wiki_managed_members(
            server TEXT NOT NULL, service_uid TEXT NOT NULL, board_id INTEGER NOT NULL,
            collective_id INTEGER NOT NULL, uid TEXT NOT NULL, member_id TEXT NOT NULL,
            PRIMARY KEY(server,service_uid,board_id,uid))""")
        db.execute("""CREATE TABLE IF NOT EXISTS private_meeting_wikis(
            server TEXT NOT NULL, material_id TEXT NOT NULL, name TEXT NOT NULL, collective_id INTEGER,
            PRIMARY KEY(server,material_id))""")


def wake():
    if _wake is not None:
        _wake.set()


def _row(key, role):
    with store._connect() as db:
        return db.execute("SELECT * FROM project_wiki_nodes WHERE server=? AND uid=? AND role=?",
                          (*key, role)).fetchone()


def _remember(key, role, name, remote_id=None):
    with store._connect() as db:
        db.execute("""INSERT INTO project_wiki_nodes(server,uid,role,name,remote_id) VALUES(?,?,?,?,?)
                      ON CONFLICT(server,uid,role) DO UPDATE SET remote_id=excluded.remote_id
                      WHERE project_wiki_nodes.remote_id IS NULL""", (*key, role, name, remote_id))


def _section_name(key, collectives):
    name = f"{NAME} — {key[1]}"[:100]
    if not any(str(c.get("name")).casefold() == NAME.casefold() for c in collectives):
        with store._connect() as db:
            # Nextcloud team names are server-wide. A confirmed section in a different
            # account resolves the older, unconfirmed reservation for the common name.
            db.execute("""DELETE FROM project_wiki_nodes
                WHERE server=? AND uid=? AND role='section' AND remote_id IS NULL AND name=?
                AND EXISTS(SELECT 1 FROM project_wiki_nodes
                    WHERE server=? AND uid<>? AND role='section' AND name=? AND remote_id IS NOT NULL)""",
                       (*key, NAME, *key, NAME))
    return name


def _unique(values):
    if len(values) > 1:
        raise ValueError("Найдено несколько страниц Wiki с одинаковым назначением.")
    return values[0] if values else None


async def _ensure(key, role, name, values, create, check):
    saved = _row(key, role)
    if saved and saved["remote_id"]:
        return next((entry for entry in values if int(entry["id"]) == saved["remote_id"]), None)
    name = saved["name"] if saved else name
    existing = _unique([entry for entry in values if str(entry.get("name") or entry.get("title")).casefold() == name.casefold()])
    if existing:
        _remember(key, role, name, int(existing["id"]))
        return existing
    if saved:
        return None  # Uncertain POST. Recover by native title and parent, never repeat blindly.
    await check()
    _remember(key, role, name)
    created = await create(name)
    if not isinstance(created, dict) or type(created.get("id")) is not int or created["id"] <= 0:
        raise ValueError("Nextcloud не подтвердил созданную страницу Wiki.")
    _remember(key, role, name, created["id"])
    return created


def _replacement(text, previous, desired, heading):
    # Remove the stock Collectives introduction only when the full template is intact.
    text = re.sub(
        r"\A# Welcome [^\n]+\n\nAdd pages with the [^\n]+\n\n"
        r"Press `✏️ Edit` to change this text and make yourself at home! Multiple people can edit together\. "
        r"Find out more in the \[documentation\]\(https://docs\.nextcloud\.com/server/latest/user_manual/en/collectives/index\.html\)"
        r" or ask \[the community\]\(https://help\.nextcloud\.com/tag/collectives-app\)\.?\n*",
        "", text, count=1,
    )
    if previous is not None:
        if text.count(previous) != 1:
            raise ValueError("Управляемая часть Wiki была изменена вручную.")
        return text.replace(previous, desired, 1)
    if any(line.strip() == heading for line in text.splitlines()):
        raise ValueError("На странице уже есть отдельный раздел с таким названием.")
    return text + ("\n\n" if text and not text.endswith("\n") else "\n" if text else "") + desired + "\n"


async def _write(target, body, heading, check):
    snap = await summary.wiki_snapshot(target["entry"])
    old = recordings.stored_block(target, snap["text"])
    # Keep the managed body independent of the last newline normalized by Nextcloud Text.
    desired = body.rstrip("\n")
    result = _replacement(snap["text"], old, desired, heading)
    if result == snap["text"]:
        return
    if len(result.encode()) > summary.DOCUMENT_LIMIT:
        raise ValueError("Страница Wiki слишком большая.")
    await check()
    recordings.save_block(target, old, pending=desired, before=recordings._hash(snap["text"]),
                          after=recordings._hash(result))
    try:
        await nc._request("PUT", snap["path"], data=result.encode(),
                          extra_headers={"If-Match": snap["version"], "Content-Type": "text/markdown; charset=utf-8"},
                          expected=(200, 204))
    except nc.NextcloudError as exc:
        if exc.status == 412:
            recordings.save_block(target, old)
        raise
    if (await summary.wiki_snapshot(target["entry"]))["text"] != result:
        raise ValueError("Текст Wiki после записи не подтверждён.")
    recordings.save_block(target, desired)


def _target(key, collective, page, board):
    # Navigation and recording projections have independent blocks on the same page.
    return {"server": key[0], "actor_uid": key[1], "board_id": -board, "page_id": page["id"],
            "entry": {"collective": collective, "page": page}}


async def _pages(collective_id):
    entries, warnings = await wiki.catalogue(collective_id)
    if warnings:
        raise ValueError("Список страниц Wiki прочитан не полностью.")
    return [entry["page"] for entry in entries]


async def _check_meeting_wiki_expansion(key, project, board_id, participants):
    from meeting_storage import NEW_RECORDINGS_ROOT
    from project_file_access import _shares

    with store._connect() as db:
        folders = [row[0] for row in db.execute("""SELECT DISTINCT m.storage_folder FROM materials m
            JOIN project_wiki_nodes n ON n.role=? || m.id
            WHERE n.server=? AND n.uid=? AND n.remote_id IS NOT NULL
            AND instr(m.storage_folder,?)=1""",
            (f"meeting-files:{board_id}:", *key, NEW_RECORDINGS_ROOT + "/"))]
    if not folders:
        return
    current = {str(member.get("userId") or "") for member in await _circle_members(project)}
    additions = participants - current - {key[1]}
    for folder in folders if additions else ():
        if not additions <= (await _shares(folder)).keys():
            raise ValueError("Новым участникам Wiki пока не подтверждён доступ к опубликованным встречам.")


async def _meeting_pages(key, project, meetings, board_id, board_title, pages, participants, check_project, allowed):
    from meeting_storage import NEW_RECORDINGS_ROOT, RECORDINGS_ROOT, _safe_component
    from project_file_access import _shares
    from material_ui import source_label
    import protocol_storage

    if not board_title or board_title == "Входящие" or _safe_component(board_title) != board_title:
        return []
    folder = f"{RECORDINGS_ROOT}/{board_title}"
    new_folder = f"{NEW_RECORDINGS_ROOT}/{board_title}/"
    with store._connect() as db:
        rows = [dict(row) for row in db.execute("""SELECT m.* FROM materials m
            WHERE m.kind='meeting' AND m.status='passed' AND m.checked_name!='' AND m.cloud_saved=1
            AND (instr(m.storage_folder,?)=1 OR
                (instr(m.storage_folder,?)=1 AND m.protocol_text!='')) AND NOT EXISTS (
                SELECT 1 FROM items i WHERE i.draft_id=m.draft_id AND i.kind='wiki'
                AND i.status IN ('done','publishing','attention'))
            ORDER BY m.created_at DESC""", (folder + "/", new_folder))]

    async def readable(row):
        if row["storage_folder"].startswith(new_folder):
            import bitrix_access
            await bitrix_access.verify_private_root(row["storage_folder"].rsplit("/", 1)[0])
            if not protocol_storage.info(row)["saved"]:
                return False
            return participants - {key[1]} <= (await _shares(row["storage_folder"])).keys()
        return participants - {key[1]} <= (await _shares(folder)).keys()

    async def check(row):
        await check_project()
        if not await readable(row):
            raise ValueError("Участникам Wiki не подтверждён доступ к материалам встречи.")

    visible = []
    for row in rows:
        if str(row.get("storage_folder") or "").startswith(NEW_RECORDINGS_ROOT + "/"):
            continue  # Folder-based meetings are published by folder_wiki for every source.
        if row["user_id"] not in allowed():
            continue
        try:
            if await readable(row):
                visible.append(row)
        except Exception as error:
            logging.warning("Meeting Wiki access could not be confirmed (%s)", type(error).__name__)
    roles = {f"meeting-files:{board_id}:{row['id']}" for row in visible}
    with store._connect() as db:
        managed = db.execute("""SELECT role,remote_id FROM project_wiki_nodes
            WHERE server=? AND uid=? AND role LIKE ? AND remote_id IS NOT NULL""",
            (*key, f"meeting-files:{board_id}:%")).fetchall()
    current_pages = {int(page["id"]): page for page in pages}
    for node in managed:
        base_role = node["role"].removesuffix(":summary")
        if base_role in roles:
            continue
        page = current_pages.get(int(node["remote_id"]))
        if page:
            heading = "## Итоги и поручения" if node["role"].endswith(":summary") else "## Файлы встречи"
            await _write(_target(key, project, page, board_id),
                         heading + "\n\nДоступ к материалам встречи пока не подтверждён.", heading, check_project)
    links = []
    for row in visible:
        async def check_meeting():
            await check(row)

        role = f"meeting-files:{board_id}:{row['id']}"
        sources = await nc.material_sources(row)
        available = {source["label"]: source["url"] for source in sources if source["url"]}
        if not _row(key, role) and "Проверенная расшифровка" not in available:
            continue
        on_new_root = row["storage_folder"].startswith(new_folder)
        label = source_label(row)
        name = _safe_component(f"{display_dates.moment(row['created_at'])} — {'Встреча' if on_new_root else label}")[:120]
        meeting = await _child(key, project, int(meetings["id"]), role, name, pages, check_meeting)
        if not meeting:
            continue
        pages = [*pages, meeting] if all(page["id"] != meeting["id"] for page in pages) else pages
        lines = ["## Файлы встречи", "", f"**{markdown_label(label)}**", ""] if on_new_root else ["## Файлы встречи", ""]
        labels = ("Оригинальная запись", "Исходная расшифровка", "Проверенная расшифровка",
                  "Протокол", "Краткие итоги", "Задачи встречи")
        lines.extend(f"- [{label}]({available[label]})" if label in available else f"- {label} — пока недоступен"
                     for label in labels)
        if row["protocol_text"] and protocol_storage.info(row)["saved"] and "Протокол" in available:
            heading = "## Итоги и поручения"
            article = await _child(key, project, int(meeting["id"]), role + ":summary",
                                   "Итоги и поручения", pages, check_meeting)
            if article:
                text = re.sub(r"\A# [^\n]+\n+", "", row["protocol_text"]).strip()
                await _write(_target(key, project, article, board_id), f"{heading}\n\n{text}", heading, check_meeting)
                lines.extend(["", f"[Читать итоги и поручения]({wiki.page_link(project, article)})"])
        else:
            existing = _row(key, role + ":summary")
            article = current_pages.get(existing["remote_id"]) if existing else None
            if article:
                heading = "## Итоги и поручения"
                await _write(_target(key, project, article, board_id),
                             heading + "\n\nФайл протокола пока недоступен.", heading, check_meeting)
        await _write(_target(key, project, meeting, board_id), "\n".join(lines), lines[0], check_meeting)
        links.append((f"{display_dates.moment(row['created_at'])} — {label}" if on_new_root else meeting["title"],
                      wiki.page_link(project, meeting)))
    return links


async def _child(key, collective, parent, role, name, pages, check):
    with store._connect() as db:
        used = {row[0] for row in db.execute("""SELECT remote_id FROM project_wiki_nodes
            WHERE server=? AND uid=? AND role NOT IN ('section',?) AND remote_id IS NOT NULL""", (*key, role))}
    children = [page for page in pages if page.get("parentId") == parent]
    titles = {str(page["title"]).casefold() for page in children if page["id"] in used}
    base, suffix = name, 1
    while name.casefold() in titles:
        suffix += 1
        name = f"{base} ({suffix})"

    async def create(title):
        result = await nc._json("POST", f'{nc.COLLECTIVES_PATH}/collectives/{collective["id"]}/pages/{parent}',
                                json_data={"title": title})
        page = result.get("page") if isinstance(result, dict) else None
        return page if isinstance(page, dict) and page.get("parentId") == parent else None

    return await _ensure(key, role, name, [p for p in children if p["id"] not in used], create, check)


def _project_name(value):
    return "Проект — " + (re.sub(r'[/\\:*?"<>|\x00-\x1f]', " ", value).strip(" .") or "Без названия")[:70]


def _boards(values):
    return {int(value["id"]): str(value.get("title") or "Без названия")
            for value in values if value.get("title") != "Welcome to Nextcloud Deck!"}


def _service_uid(actor):
    return (os.getenv("NEXTCLOUD_SERVICE_UID") or actor.uid).strip()


def _shared_section(server, uid, board_id):
    with store._connect() as db:
        return db.execute("""SELECT * FROM project_wiki_shared_sections
            WHERE server=? AND service_uid=? AND board_id=?""", (server, uid, int(board_id))).fetchone()


def _save_shared_section(server, uid, board_id, collective_id, page_id, title):
    with store._connect() as db:
        db.execute("""INSERT INTO project_wiki_shared_sections
            (server,service_uid,board_id,collective_id,page_id,title) VALUES(?,?,?,?,?,?)
            ON CONFLICT(server,service_uid,board_id) DO UPDATE SET
            collective_id=excluded.collective_id,page_id=excluded.page_id,title=excluded.title""",
            (server, uid, int(board_id), int(collective_id), int(page_id), str(title)))


async def article_destination(item, *, explicit_project_only=False):
    return None


async def _circle_members(collective):
    circle = quote(str(collective.get("circleId") or ""), safe="")
    if not circle:
        raise ValueError("Collective не вернул Circle ID.")
    value = await nc._json("GET", f"/ocs/v2.php/apps/circles/circles/{circle}/members")
    if not isinstance(value, list):
        raise ValueError("Circles не вернул список участников.")
    return value


async def _sync_circle_members(collective, server, service_uid, board_id, expected, *, allow_extras=False, check_expansion=None):
    """Match a project Wiki Circle to its verified Deck roster.

    Only accounts this synchronizer added are removed when a Deck member leaves.
    Unmanaged Circle members stop publication until an administrator resolves them.
    """
    expected = {str(uid) for uid in expected if str(uid)} | {str(service_uid)}
    if board_id >= 0:
        import access_groups
        policy_members, _ = access_groups.collective_readers(server,collective['id'])
        expected.update(policy_members)
    circle_id = quote(str(collective.get("circleId") or ""), safe="")
    if not circle_id:
        return False
    path = f"/ocs/v2.php/apps/circles/circles/{circle_id}/members"
    current = await _circle_members(collective)
    by_uid = {str(item.get("userId") or ""): item for item in current
              if isinstance(item, dict) and item.get("userId")}
    with store._connect() as db:
        managed = {str(row["uid"]): dict(row) for row in db.execute("""SELECT * FROM project_wiki_managed_members
            WHERE server=? AND service_uid=? AND board_id=? AND collective_id=?""",
            (server, service_uid, int(board_id), int(collective["id"])))}
    unmanaged_extras = set(by_uid) - expected - set(managed)
    if unmanaged_extras and not allow_extras:
        logging.warning("Project Wiki membership mismatch (collective %s)", collective["id"])
        return False

    for uid in sorted(set(managed) - expected):
        member = by_uid.get(uid)
        if member:
            member_id = str(member.get("id") or member.get("memberId") or managed[uid]["member_id"] or "")
            if not member_id:
                raise ValueError("Не найден ID участника для безопасного отзыва доступа.")
            await nc._request("DELETE", path + "/" + quote(member_id, safe=""), expected=(200, 204, 404))
            if any(str(item.get("userId") or "") == uid for item in await _circle_members(collective)
                   if isinstance(item, dict)):
                raise ValueError("Отзыв доступа к проектной Wiki не подтвердился.")
        with store._connect() as db:
            db.execute("""DELETE FROM project_wiki_managed_members
                WHERE server=? AND service_uid=? AND board_id=? AND collective_id=? AND uid=?""",
                (server, service_uid, int(board_id), int(collective["id"]), uid))

    if check_expansion is not None and expected - set(by_uid):
        await check_expansion()
    for uid in sorted(expected - set(by_uid)):
        await nc._request("POST", path, data=urlencode({"userId": uid, "type": 1}).encode(),
                          extra_headers={"Content-Type": "application/x-www-form-urlencoded"}, expected=(200,))
        fresh = await _circle_members(collective)
        member = next((item for item in fresh if isinstance(item, dict)
                       and str(item.get("userId") or "") == uid), None)
        if not member:
            raise ValueError("Добавление участника проектной Wiki не подтвердилось.")
        member_id = str(member.get("id") or member.get("memberId") or "")
        with store._connect() as db:
            db.execute("""INSERT OR REPLACE INTO project_wiki_managed_members
                (server,service_uid,board_id,collective_id,uid,member_id) VALUES(?,?,?,?,?,?)""",
                (server, service_uid, int(board_id), int(collective["id"]), uid, member_id))
        by_uid[uid] = member

    final = {str(item.get("userId") or "") for item in await _circle_members(collective)
             if isinstance(item, dict) and item.get("userId")}
    return expected.issubset(final) and (allow_extras or final == expected)


async def _service_collective(name, collectives):
    matches = [item for item in collectives if str(item.get("name") or "").casefold() == name.casefold()]
    if len(matches) > 1:
        raise ValueError(f"Найдено несколько разделов Wiki «{name}».")
    if matches:
        return matches[0] if matches[0].get("level") == 9 else None
    created = await nc.create_collective(name, include_owner=False)
    found = next((item for item in await nc.list_collectives()
                  if int(item.get("id") or 0) == int(created.get("id") or 0)), None)
    return found or created


def _project_collective_name(title):
    value = str(title or "").strip()
    prefix = "Проект — "
    if value.casefold().startswith(prefix.casefold()):
        value = value[len(prefix):].strip()
    return _project_name(value)[:100]


def _other_sections(collectives, own_id):
    return {int(c["id"]): str(c["name"]) for c in collectives if int(c["id"]) != own_id and c.get("name")}


def _task_line(board_id, stack, card):
    try:
        _, _, meta = task_schema.parse(card.get("description"))
        state = task_control.state(card, meta)
        assignees = task_schema.assignees(card)
    except (task_schema.TaskFormatError, ValueError, TypeError):
        state, assignees = "unknown", []
    people = ", ".join(person["name"] for person in assignees) or "не назначен"
    url = nc._public_url(f"/apps/deck/#/board/{int(board_id)}/card/{int(card['id'])}")
    title = markdown_label(card.get("title") or "Без названия")
    column = markdown_label(stack.get("title") or "Без колонки")
    assignee_text = markdown_label(people)
    return (f"- [{title}]({url}) — {column}; {task_control.LABELS[state]}; "
            f"исполнитель: {assignee_text}; срок: {display_dates.due(card.get('duedate'))}.")


async def _linked_articles(board, card_ids, collective_id, server):
    links, _ = await summary.related_materials(card_ids)
    saved = summary.mapping(board)
    with store._connect() as db:
        registered = [tuple(row) for row in db.execute("""SELECT DISTINCT collective_id,page_id
            FROM project_recording_pages WHERE server=? AND board_id=? AND collective_id<>?""",
            (server, board, collective_id))]
    if saved and saved.get("page_id") and saved["collective_id"] != collective_id:
        registered.append((saved["collective_id"], saved["page_id"]))
    if registered:
        entries, _ = await wiki.catalogue()
        available = {(int(e["collective"]["id"]), int(e["page"]["id"])): e for e in entries}
        folder = await wiki.user_folder()
        for section, page_id in set(registered):
            entry = available.get((section, page_id))
            if not entry or entry["collective"]["name"].startswith(NAME):
                continue
            if entry["page"].get("title") == MEETINGS:
                entry = available.get((section, entry["page"].get("parentId")))
            if not entry or not entry["page"].get("parentId"):
                continue
            try:
                links.append(await wiki.read(entry, folder))
            except (ValueError, nc.NextcloudError):
                continue
    unique = {entry["url"]: entry["title"] for entry in links}
    return sorted(unique.items(), key=lambda value: (value[1].casefold(), value[0]))


async def synchronize(user, allowed):
    return None


async def synchronize_board_access(user, allowed):
    return None


async def _shared_project_collective(server, service_uid, board_id, title, collectives):
    saved = _shared_section(server, service_uid, board_id)
    if saved:
        collective = next((value for value in collectives
                           if int(value.get("id") or 0) == int(saved["collective_id"])), None)
        if not collective or collective.get("level") != 9:
            return None
        name = _project_collective_name(title)
        current_name = str(collective.get("name") or "")
        if current_name.casefold() != name.casefold():
            # Repair only the exact doubled-prefix name created by the previous
            # synchronizer; never rename a section whose name changed independently.
            legacy_name = _project_name(title)[:100]
            circle_id = str(collective.get("circleId") or "").strip()
            if current_name.casefold() != legacy_name.casefold() or not circle_id:
                raise ValueError("Название сохранённой Wiki изменено отдельно от бота.")
            path = "/ocs/v2.php/apps/circles/circles/" + quote(circle_id, safe="") + "/name"
            await nc._request("PUT", path, json_data={"value": name})
            refreshed = await nc.list_collectives(include_readonly=True)
            collective = next((value for value in refreshed
                               if int(value.get("id") or 0) == int(saved["collective_id"])), None)
            if not collective or str(collective.get("name") or "").casefold() != name.casefold():
                raise ValueError("Новое название проектной Wiki не подтвердилось.")
        return collective
    name = _project_collective_name(title)
    matches = [value for value in collectives if str(value.get("name") or "").casefold() == name.casefold()]
    if len(matches) > 1:
        raise ValueError(f"Найдено несколько Wiki-разделов «{name}».")
    if matches:
        collective = matches[0]
    else:
        collective = await nc.create_collective(name, include_owner=False)
        refreshed = await nc.list_collectives(include_readonly=True)
        collective = next((value for value in refreshed
                           if int(value.get("id") or 0) == int(collective.get("id") or 0)), None) or collective
    if collective.get("level") != 9:
        return None
    pages = await _pages(int(collective["id"]))
    readme = _unique([page for page in pages if page.get("parentId") == 0 and page.get("fileName") == "Readme.md"])
    if not readme:
        raise ValueError("В проектной Wiki не найдена корневая страница.")
    _save_shared_section(server, service_uid, board_id, int(collective["id"]), int(readme["id"]), title)
    return collective


def _unique_project_names(boards):
    groups = {}
    for board_id, title in boards.items():
        groups.setdefault(_project_collective_name(title).casefold(), []).append(board_id)
    result = {}
    for board_id, title in boards.items():
        base = _project_collective_name(title)
        group = sorted(groups[base.casefold()])
        result[board_id] = f"{base} ({group.index(board_id) + 1})" if len(group) > 1 else base
    return result


async def synchronize_shared_portal(allowed):
    return None


async def home_link():
    return None


async def _synchronize_shared_portal_once(allowed):
    with identity.service_scope():
        async with asyncio.timeout(180):
            await synchronize_shared_portal(allowed)


async def _publish_private_meeting_wikis(allowed):
    # Every source now uses the same folder-based project Wiki.
    return None

async def _publish_waiting_meetings(allowed):
    return None


async def serve(allowed):
    await asyncio.Event().wait()
