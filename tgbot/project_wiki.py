"""Private, automatically maintained navigation for the user's Deck projects."""
import asyncio
import logging
import os
import re
from urllib.parse import quote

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
_wake = None


def initialize():
    with store._connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS project_wiki_nodes(
            server TEXT NOT NULL, uid TEXT NOT NULL, role TEXT NOT NULL,
            name TEXT NOT NULL, remote_id INTEGER,
            PRIMARY KEY(server, uid, role))""")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS project_wiki_page_ids
            ON project_wiki_nodes(server,uid,remote_id) WHERE role<>'section' AND remote_id IS NOT NULL""")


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


async def home_link():
    actor = identity.credentials()
    saved = _row((actor.base.rstrip("/"), actor.uid), "section")
    if not saved or not saved["remote_id"]:
        return None
    collectives = await nc.list_collectives(include_readonly=True)
    collective = next((c for c in collectives if int(c["id"]) == saved["remote_id"]), None)
    if not collective or collective.get("level") != 9 or not await recordings.private_section(collective, actor.uid):
        return None
    return nc._public_url("/apps/collectives/" + quote(collective["name"], safe=""))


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
                        await synchronize(user, allowed)
                except Exception as exc:
                    logging.warning("Personal Wiki sync deferred (%s)", type(exc).__name__)
            try:
                await asyncio.wait_for(_wake.wait(), 45)
            except TimeoutError:
                pass
    finally:
        _wake = None
