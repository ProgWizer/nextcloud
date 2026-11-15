"""Service-owned project portal and permission-scoped project Wiki sections."""
import asyncio
import logging
import os
import re
from urllib.parse import quote, urlencode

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
    """Use only a confirmed project and its current, writable project Wiki."""
    import identity
    from meeting_storage import project_details_for
    from object_actions import published_resource

    actor = identity.credentials()
    server = actor.base.rstrip("/")
    with store._connect() as db:
        material = db.execute("SELECT id FROM materials WHERE user_id=? AND draft_id=?",
                              (item["user_id"], item["draft_id"])).fetchone()
    project = project_details_for(material["id"]) if material else None
    board_id = project["board_id"] if project and project["server"] == server else 0
    if not board_id:
        if explicit_project_only:
            return {}
        boards = {published_resource(task)["board_id"] for task in store.list_items(item["draft_id"], item["user_id"])
                  if task["kind"] == "task" and task["status"] == "done" and not task.get("deleted_at")}
        if len(boards) != 1:
            return {}
        board_id = boards.pop()
    with identity.service_scope():
        service = identity.credentials()
    if service.base.rstrip("/") != server:
        return {}
    mapping = _shared_section(server, service.uid, board_id)
    if not mapping or board_id not in _boards(await nc.list_boards(include_readonly=True)):
        return {}
    collective = next((entry for entry in await nc.list_collectives()
                       if int(entry["id"]) == mapping["collective_id"]), None)
    if not collective:
        return {}
    with identity.service_scope():
        participants = {str(person["uid"]) for person in await nc.list_board_users(board_id) if person.get("uid")}
        members = {str(person["userId"]) for person in await _circle_members(collective) if person.get("userId")}
    if actor.uid not in participants or members != participants | {service.uid}:
        return {}
    return {"collective_id": int(collective["id"]), "collective_name": collective["name"]}


async def _circle_members(collective):
    circle = quote(str(collective.get("circleId") or ""), safe="")
    if not circle:
        raise ValueError("Collective не вернул Circle ID.")
    value = await nc._json("GET", f"/ocs/v2.php/apps/circles/circles/{circle}/members")
    if not isinstance(value, list):
        raise ValueError("Circles не вернул список участников.")
    return value


async def _sync_circle_members(collective, server, service_uid, board_id, expected, *, allow_extras=False):
    """Match a project Wiki Circle to its verified Deck roster.

    Only accounts this synchronizer added are removed when a Deck member leaves.
    Unmanaged Circle members stop publication until an administrator resolves them.
    """
    expected = {str(uid) for uid in expected if str(uid)} | {str(service_uid)}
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
    with identity.acting_as(user):
        actor = await identity.validate_current()
        binding = identity.binding(user)
        key = actor.base.rstrip("/"), actor.uid

        def active():
            if user not in allowed() or binding != identity.binding(user):
                raise ValueError("Личный доступ к Wiki изменился.")

        async def check_identity():
            active()
            await identity.validate_current()
            active()

        collectives = await nc.list_collectives(include_readonly=True)
        collective = await _ensure(key, "section", _section_name(key, collectives), collectives,
                                   nc.create_collective, check_identity)
        if not collective or collective.get("level") != 9 or not await recordings.private_section(collective, actor.uid):
            return
        service_uid = (os.getenv("NEXTCLOUD_SERVICE_UID") or os.getenv("NEXTCLOUD_USER", "")).strip()
        if not service_uid:
            logging.warning("Project Wiki service access deferred: NEXTCLOUD_SERVICE_UID is not configured")
        elif service_uid == actor.uid:
            raise ValueError("UID служебной учётки совпадает с владельцем личной Wiki")
        else:
            await check_identity()
            await nc.ensure_collective_member(collective, service_uid)
            if not await recordings.private_section(collective, actor.uid):
                raise ValueError("Состав участников личной Wiki изменился")
        collective_id = int(collective["id"])

        async def check_private():
            await check_identity()
            fresh = next((c for c in await nc.list_collectives() if int(c["id"]) == collective_id), None)
            if not fresh or fresh.get("level") != 9 or not await recordings.private_section(fresh, actor.uid):
                raise ValueError("Личный раздел Wiki перестал быть закрытым.")
            active()

        async def check_board(board_id):
            await check_private()
            if board_id not in _boards(await nc.list_boards(include_readonly=True)):
                raise ValueError("Доступ к проекту изменился.")
            active()

        pages = await _pages(collective_id)
        root = _unique([page for page in pages if page.get("parentId") == 0 and page["fileName"] == "Readme.md"])
        if not root:
            return
        root_id = int(root["id"])
        boards = _boards(await nc.list_boards(include_readonly=True))
        linked = []
        for board, title in sorted(boards.items(), key=lambda pair: (pair[1].casefold(), pair[0])):
            async def check():
                await check_board(board)

            name = _project_name(title)
            if sum(_project_name(other).casefold() == name.casefold() for other in boards.values()) > 1:
                rank = sorted(b for b, other in boards.items() if _project_name(other).casefold() == name.casefold()).index(board) + 1
                name = f"{name} ({rank})"
            try:
                project = await _child(key, collective, root_id, f"project:{board}", name, pages, check)
                if not project:
                    continue
                project_id = int(project["id"])
                meetings = await _child(key, collective, project_id, f"meetings:{board}", MEETINGS, pages, check)
                if not meetings:
                    continue
                known_ids = {p["id"] for p in pages}
                if project_id not in known_ids or meetings["id"] not in known_ids:
                    pages = await _pages(collective_id)
                project = _unique([p for p in pages if p["id"] == project_id and p.get("parentId") == root_id])
                meetings = _unique([p for p in pages if p["id"] == meetings["id"] and p.get("parentId") == project_id])
                if not project or not meetings:
                    continue
                active()
                recordings.register(user, board, collective_id, int(meetings["id"]))
                stacks = await nc.list_stacks(board)
                cards = [card for stack in stacks for card in stack.get("cards") or []
                         if not card.get("deletedAt") and not card.get("archived") and not summary.is_overview(card)]
                links = await _linked_articles(board, {int(c["id"]) for c in cards}, collective_id, key[0])
                deck = nc._public_url(f"/apps/deck/#/board/{board}")
                lines = [MATERIALS, "", f"[Доска задач]({deck}) · [Встречи и записи]({wiki.page_link(collective, meetings)})",
                         "", f"Всего задач: {len(cards)}. Завершено: {sum(bool(c.get('done')) for c in cards)}.",
                         "", "### Задачи", ""]
                if cards:
                    by_card = {int(card["id"]): stack for stack in stacks
                               for card in stack.get("cards") or [] if card.get("id")}
                    lines.extend(_task_line(board, by_card[int(card["id"])], card)
                                 for card in cards if int(card["id"]) in by_card)
                else:
                    lines.append("На доске пока нет задач.")
                lines += ["", "### Связанные статьи", ""]
                lines.extend(f"- [{markdown_label(label)}]({url})" for url, label in links)
                if not links:
                    lines.append("Пока нет связанных статей.")
                await _write(_target(key, collective, project, board), "\n".join(lines), MATERIALS, check)
                linked.append(f"- [{markdown_label(title)}]({wiki.page_link(collective, project)})")
            except (ValueError, nc.NextcloudError) as exc:
                logging.warning("Project Wiki page update deferred (%s)", type(exc).__name__)
                # Keep a verified, already indexed project if just its content update failed.
                if (registered := _row(key, f"project:{board}")) and registered["remote_id"]:
                    existing = next((p for p in pages if p["id"] == registered["remote_id"] and p.get("parentId") == root_id), None)
                    if existing:
                        linked.append(f"- [{markdown_label(title)}]({wiki.page_link(collective, existing)})")

        async def check_index():
            await check_private()
            if boards != _boards(await nc.list_boards(include_readonly=True)):
                raise ValueError("Список проектов изменился во время обновления Wiki.")
            if other != _other_sections(await nc.list_collectives(include_readonly=True), collective_id):
                raise ValueError("Доступные разделы Wiki изменились во время обновления.")
            active()

        other = _other_sections(collectives, collective_id)
        index = [INDEX, "", *(linked or ["Пока нет доступных проектов."])]
        if other:
            index += ["", "## Другие разделы Wiki", ""]
            for name in sorted(set(other.values()), key=str.casefold):
                url = nc._public_url("/apps/collectives/" + quote(name, safe=""))
                index.append(f"- [{markdown_label(name)}]({url})")
        await _write(_target(key, collective, root, 0), "\n".join(index), INDEX, check_index)
        for page in pages:
            if page.get("parentId") != root_id:
                continue
            with store._connect() as db:
                known = db.execute("SELECT role FROM project_wiki_nodes WHERE server=? AND uid=? AND remote_id=? AND role LIKE 'project:%'",
                                   (*key, page["id"])).fetchone()
            if not known:
                continue
            board = int(known["role"].partition(":")[2])
            if board not in boards:
                await _write(_target(key, collective, page, board),
                             MATERIALS + "\n\nДоступ к проекту пока не подтверждён.", MATERIALS, check_index)


async def synchronize_board_access(user, allowed):
    """Grant meeting_bot read-only Deck access when the connected user can manage a board."""
    if user not in allowed():
        return
    service_uid = (os.getenv("NEXTCLOUD_SERVICE_UID") or os.getenv("NEXTCLOUD_USER", "")).strip()
    if not service_uid:
        logging.warning("Shared project Wiki deferred: service UID is not configured")
        return
    with identity.acting_as(user):
        actor = await identity.validate_current()
        binding = identity.binding(user)
        boards = _boards(await nc.list_boards(include_readonly=True))
        for board_id in boards:
            if user not in allowed() or binding != identity.binding(user):
                return
            try:
                if not await nc.ensure_board_reader(board_id, service_uid):
                    logging.info("Shared project Wiki waits for Deck sharing permission (board %s)", board_id)
            except Exception as exc:
                logging.warning("Service Deck access deferred (%s)", type(exc).__name__)
        if actor != await identity.validate_current() or binding != identity.binding(user):
            return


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
    """Update one bot-owned root and a separate, roster-scoped Wiki for every readable board."""
    actor = identity.credentials()
    server, service_uid = actor.base.rstrip("/"), _service_uid(actor)
    if actor.uid != service_uid:
        raise ValueError("Техническая учётка не совпадает с NEXTCLOUD_SERVICE_UID.")

    collectives = await nc.list_collectives(include_readonly=True)
    portal = await _service_collective(PORTAL_NAME, collectives)
    if not portal or portal.get("level") != 9:
        logging.warning("Shared project Wiki waits for an editable «%s» collective", PORTAL_NAME)
        return
    portal_pages = await _pages(int(portal["id"]))
    portal_root = _unique([page for page in portal_pages
                           if page.get("parentId") == 0 and page.get("fileName") == "Readme.md"])
    if not portal_root:
        raise ValueError("В общей Wiki «Проекты» не найдена корневая страница.")

    boards = _boards(await nc.list_boards(include_readonly=True))
    names = _unique_project_names(boards)
    participants_by_board = {}
    linked = []
    all_participants = set()
    verified_boards = {}

    for board_id, title in sorted(boards.items(), key=lambda pair: (pair[1].casefold(), pair[0])):
        try:
            users = await nc.list_board_users(board_id)
            participants = {str(person["uid"]) for person in users
                            if isinstance(person, dict) and person.get("uid")}
            if not participants:
                raise ValueError("У доски нет подтверждённых участников.")
            participants_by_board[board_id] = participants
            if board_id not in _boards(await nc.list_boards(include_readonly=True)):
                raise ValueError("Доступ meeting_bot к доске изменился.")
            if participants != {str(person["uid"]) for person in await nc.list_board_users(board_id)
                                if isinstance(person, dict) and person.get("uid")}:
                raise ValueError("Состав участников Deck изменился во время синхронизации.")
            project = await _shared_project_collective(server, service_uid, board_id, names[board_id], collectives)
            if not project:
                continue

            async def check_project(*, check_circle=True):
                current = next((item for item in await nc.list_collectives(include_readonly=True)
                                if int(item.get("id") or 0) == int(project["id"])), None)
                if not current or current.get("level") != 9:
                    raise ValueError("Доступ к Wiki проекта изменился.")
                if _boards(await nc.list_boards(include_readonly=True)).get(board_id) != title:
                    raise ValueError("Доступ meeting_bot к доске изменился.")
                fresh_users = {str(person["uid"]) for person in await nc.list_board_users(board_id)
                               if isinstance(person, dict) and person.get("uid")}
                if fresh_users != participants:
                    raise ValueError("Состав участников Deck изменился во время синхронизации.")
                if check_circle:
                    current_members = {str(member.get("userId") or "")
                                       for member in await _circle_members(project)
                                       if isinstance(member, dict) and member.get("userId")}
                    if current_members != participants | {service_uid}:
                        raise ValueError("Состав участников проектной Wiki изменился.")

            await check_project(check_circle=False)
            if not await _sync_circle_members(project, server, service_uid, board_id, participants):
                continue
            await check_project()
            project_pages = await _pages(int(project["id"]))
            project_row = _shared_section(server, service_uid, board_id)
            root = _unique([page for page in project_pages if int(page["id"]) == int(project_row["page_id"])
                            and page.get("parentId") == 0])
            if not root:
                raise ValueError("Корневая страница проектной Wiki изменилась.")

            meetings = await _child((server, service_uid), project, int(root["id"]),
                                    f"meetings:{board_id}", MEETINGS, project_pages, check_project)
            if not meetings:
                continue
            if not any(int(page["id"]) == int(meetings["id"]) for page in project_pages):
                project_pages = await _pages(int(project["id"]))
            meetings = _unique([page for page in project_pages
                                if int(page["id"]) == int(meetings["id"])
                                and page.get("parentId") == int(root["id"])])
            if not meetings:
                continue

            await check_project()
            recordings.register_service(board_id, int(project["id"]), int(meetings["id"]))
            stacks = await nc.list_stacks(board_id)
            cards = [card for stack in stacks for card in stack.get("cards") or []
                     if not card.get("deletedAt") and not card.get("archived") and not summary.is_overview(card)]
            by_card = {int(card["id"]): stack for stack in stacks
                       for card in stack.get("cards") or [] if card.get("id")}
            deck = nc._public_url(f"/apps/deck/#/board/{board_id}")
            lines = [MATERIALS, "", f"[Доска задач]({deck}) · [Материалы встреч]({wiki.page_link(project, meetings)})",
                     "", f"Проект: **{markdown_label(title)}**.",
                     f"Всего задач: {len(cards)}. Завершено: {sum(bool(card.get('done')) for card in cards)}.",
                     "", "### Задачи", ""]
            if cards:
                lines.extend(_task_line(board_id, by_card[int(card["id"])], card)
                             for card in cards if int(card["id"]) in by_card)
            else:
                lines.append("На доске пока нет задач.")
            key = (server, service_uid)
            await _write(_target(key, project, root, board_id), "\n".join(lines), MATERIALS, check_project)
            participants_by_board[board_id] = participants
            all_participants.update(participants)
            verified_boards[board_id] = (title, project, root)
            linked.append(f"- [{markdown_label(title)}]({wiki.page_link(project, root)}) · "
                          f"[доска Deck]({deck})")
        except (ValueError, nc.NextcloudError) as exc:
            logging.warning("Shared project Wiki update deferred for board %s (%s)",
                            board_id, type(exc).__name__)

    # A previously visible board that the service can no longer read is removed
    # from the public index and its bot-managed Circle access is revoked.
    with store._connect() as db:
        prior = [dict(row) for row in db.execute("""SELECT * FROM project_wiki_shared_sections
            WHERE server=? AND service_uid=? AND board_id<>0""", (server, service_uid))]
    for row in prior:
        board_id = int(row["board_id"])
        if board_id in boards or board_id == 0:
            continue
        project = next((item for item in collectives if int(item.get("id") or 0) == int(row["collective_id"])), None)
        if project and project.get("level") == 9:
            try:
                await _sync_circle_members(project, server, service_uid, board_id, set())
            except Exception as exc:
                logging.warning("Revoking stale project Wiki access deferred (%s)", type(exc).__name__)

    if set(verified_boards) != set(boards):
        logging.warning("Shared project index update deferred: not every visible Deck board was verified")
        return

    if not await _sync_circle_members(portal, server, service_uid, 0, all_participants):
        logging.warning("Shared project index membership could not be confirmed")
        return
    async def check_index():
        current = next((item for item in await nc.list_collectives(include_readonly=True)
                        if int(item.get("id") or 0) == int(portal["id"])), None)
        if not current or current.get("level") != 9:
            raise ValueError("Доступ к общей Wiki изменился.")
        if boards != _boards(await nc.list_boards(include_readonly=True)):
            raise ValueError("Список доступных досок изменился во время синхронизации.")
        for board_id, expected in participants_by_board.items():
            fresh = {str(person["uid"]) for person in await nc.list_board_users(board_id)
                     if isinstance(person, dict) and person.get("uid")}
            if fresh != expected:
                raise ValueError("Состав участников Deck изменился во время обновления общей Wiki.")
            if board_id in verified_boards:
                _, project, _ = verified_boards[board_id]
                current = next((item for item in await nc.list_collectives(include_readonly=True)
                                if int(item.get("id") or 0) == int(project["id"])), None)
                if not current or current.get("level") != 9:
                    raise ValueError("Доступ к Wiki проекта изменился во время обновления общей Wiki.")
                members = {str(member.get("userId") or "") for member in await _circle_members(project)
                           if isinstance(member, dict) and member.get("userId")}
                if members != expected | {service_uid}:
                    raise ValueError("Состав участников проектной Wiki изменился.")
        circle_uids = {str(member.get("userId") or "") for member in await _circle_members(portal)
                       if isinstance(member, dict) and member.get("userId")}
        if circle_uids != all_participants | {service_uid}:
            raise ValueError("Состав участников общей Wiki изменился.")
    index = [PORTAL_INDEX, "", "Общий список доступных проектов. Задачи и записи находятся в Wiki-разделе проекта; "
             "каждый такой раздел доступен только участникам соответствующей доски.", "",
             *(linked or ["Пока нет досок, доступных служебной учётке meeting_bot."])]
    await _write(_target((server, service_uid), portal, portal_root, 0), "\n".join(index), PORTAL_INDEX, check_index)


async def home_link():
    actor = identity.credentials()
    service_uid = (os.getenv("NEXTCLOUD_SERVICE_UID") or os.getenv("NEXTCLOUD_USER", "")).strip()
    with identity.service_scope():
        collectives = await nc.list_collectives(include_readonly=True)
        portal = next((item for item in collectives if str(item.get("name") or "").casefold()
                       == PORTAL_NAME.casefold()), None)
        if not portal:
            return None
        members = await _circle_members(portal)
    allowed = {str(member.get("userId") or "") for member in members
               if isinstance(member, dict) and member.get("userId")}
    if actor.uid not in allowed and actor.uid != service_uid:
        return None
    return nc._public_url("/apps/collectives/" + quote(portal["name"], safe=""))


async def _synchronize_shared_portal_once(allowed):
    with identity.service_scope():
        async with asyncio.timeout(180):
            await synchronize_shared_portal(allowed)


async def serve(allowed):
    global _wake
    _wake = asyncio.Event()
    try:
        while True:
            _wake.clear()
            with store._connect() as db:
                users = [row[0] for row in db.execute("SELECT telegram_id FROM identities WHERE status='active'")]
            for user in users:
                if user not in allowed():
                    continue
                try:
                    async with asyncio.timeout(90):
                        await synchronize_board_access(user, allowed)
                except Exception as exc:
                    logging.warning("Service Deck sharing deferred (%s)", type(exc).__name__)
            try:
                await _synchronize_shared_portal_once(allowed)
            except Exception as exc:
                logging.warning("Shared project Wiki sync deferred (%s)", type(exc).__name__)
            try:
                await asyncio.wait_for(_wake.wait(), 45)
            except TimeoutError:
                pass
    finally:
        _wake = None
