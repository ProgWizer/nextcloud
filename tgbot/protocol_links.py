"""Actual Deck references in a managed Wiki section, with conditional updates."""
import asyncio
import hashlib
import logging
import re
from urllib.parse import quote

import material_ui as ui
import nextcloud_objects as nc
import workflow_store as store

PREFIX = "<!-- meeting-bot:published-cards:"
END = "<!-- /meeting-bot:published-cards -->"
BLOCK = re.compile(r"<!-- meeting-bot:published-cards:v1:([a-f0-9]{64}) -->\n(.*?)" + re.escape(END), re.S)
DOCUMENT_LIMIT = 2 * 1024 * 1024


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def markdown_label(value):
    text = " ".join(str(value or "Без названия").split())[:240]
    return re.sub(r"([\\\[\]<>*_])", r"\\\1", text)


def replace_section(document, section, previous=None):
    """Only our intact block changes; everything else remains byte-for-byte."""
    section = section.rstrip("\n") + "\n"
    matches = list(BLOCK.finditer(document))
    if not matches:
        if PREFIX in document or END in document:
            raise ValueError("Блок связей изменён вручную или имеет неизвестную версию. Проверьте статью в Wiki.")
        if previous is not None:
            if document.count(previous) != 1:
                raise ValueError("Связи отредактированы вручную. Автоматическое обновление остановлено.")
            return document.replace(previous, section.rstrip("\n"), 1)
        if re.search(r"(?m)^## Опубликованные карточки\s*$", document):
            raise ValueError("В статье уже есть отдельный список карточек.")
        return document + ("\n\n" if document and not document.endswith("\n\n") else "") + section
    if len(matches) != 1 or document.count(PREFIX) != 1 or document.count(END) != 1:
        raise ValueError("В статье несколько блоков связей. Проверьте её в Wiki.")
    match = matches[0]
    if digest(match[2]) != match[1]:
        raise ValueError("Связи отредактированы вручную. Автоматическое обновление остановлено.")
    return document[:match.start()] + section.rstrip("\n") + document[match.end():]


async def references(item):
    """Read only this owner's draft and currently accessible native cards."""
    if not item.get("draft_id") or item.get("user_id") is None:
        return [], 0, 0
    from object_actions import published_resource
    tasks = [task for task in store.list_items(item["draft_id"], item["user_id"]) if task["kind"] == "task"]
    candidates = [task for task in tasks if task["status"] == "done" and not task.get("deleted_at")]
    unpublished = sum(task["status"] in {"pending", "publishing", "attention"} for task in tasks)
    if not candidates:
        return [], unpublished, 0
    resources = [(task, published_resource(task)) for task in candidates]
    boards = {int(board["id"]): board for board in await nc.list_boards(include_readonly=True)}
    board_ids = sorted({resource["board_id"] for _, resource in resources})
    if any(board_id not in boards for board_id in board_ids):
        raise ValueError("Не удалось проверить доступ ко всем связанным доскам. Связи не обновлены.")
    results = await asyncio.gather(*(nc.list_stacks(board_id) for board_id in board_ids))
    cards = {}
    for board_id, stacks in zip(board_ids, results):
        for stack in stacks:
            if not isinstance(stack.get("cards"), list):
                raise ValueError("Deck не вернул полный список карточек. Связи не обновлены.")
            for card in stack["cards"]:
                if isinstance(card, dict) and card.get("id") and not card.get("deletedAt"):
                    cards[board_id, int(card["id"])] = card
    rows, seen, missing = [], set(), 0
    for task, resource in resources:
        key = resource["board_id"], resource["card_id"]
        if key in seen:
            continue
        seen.add(key)
        card = cards.get(key)
        if not card:
            missing += 1
            continue
        rows.append({"board_id": key[0], "card_id": key[1], "board_name": boards[key[0]].get("title"),
                     "title": str(card.get("title") or "Без названия"),
                     "url": nc._public_url(f"/apps/deck/#/board/{key[0]}/card/{key[1]}")})
    return sorted(rows, key=lambda row: (row["board_id"], row["card_id"])), unpublished, missing


def section(rows, unpublished=0, missing=0):
    lines = ["## Опубликованные карточки", ""]
    lines += [f'- [{markdown_label(row["title"])}]({row["url"]}) — доска «{markdown_label(row["board_name"])}».'
              for row in rows]
    if not rows:
        lines.append("Опубликованных доступных карточек пока нет.")
    if unpublished:
        lines.append(f"\nПредложений без подтверждённой публикации: {unpublished}.")
    if missing:
        lines.append(f"\nРанее созданных карточек, не найденных на доступных досках: {missing}.")
    return "\n".join(lines) + "\n"


async def initial_section(item):
    return section(*await references(item))


def tracking_key(page_id):
    server, uid, _ = nc._configuration()
    return {"server": server.rstrip("/"), "actor_uid": uid, "board_id": 0, "page_id": int(page_id)}


async def page_snapshot(item):
    from object_actions import published_resource
    resource = published_resource(item)
    if resource["type"] != "wiki":
        raise ValueError("Выберите опубликованную статью встречи.")
    collectives = await nc.list_collectives()
    collective = next((entry for entry in collectives if int(entry["id"]) == resource["collective_id"]), None)
    if not collective:
        raise ValueError("Нет права редактирования раздела Wiki.")
    result = await nc._json("GET", f'{nc.COLLECTIVES_PATH}/collectives/{resource["collective_id"]}/pages')
    pages = result.get("pages") if isinstance(result, dict) else None
    if not isinstance(pages, list):
        raise ValueError("Не удалось проверить страницу Wiki.")
    page = next((entry for entry in pages if int(entry.get("id", -1)) == resource["page_id"]), None)
    if not page or page.get("trashTimestamp") or not page.get("fileName"):
        raise ValueError("Статья удалена или недоступна.")
    setting = await nc._json("GET", nc.COLLECTIVES_PATH + "/settings/user/user_folder")
    user_folder = (setting.get("user_folder") if isinstance(setting, dict) else "") or "/.Collectives"
    _, uid, _ = nc._configuration()
    relative = nc._safe_path(user_folder, collective["name"], page.get("filePath") or "", page["fileName"])
    path = f"/remote.php/dav/files/{quote(uid, safe='')}/{relative}"
    _, raw, headers = await nc._request("GET", path, include_headers=True, response_limit=DOCUMENT_LIMIT)
    etag = next((value for key, value in headers.items() if key.lower() == "etag"), "")
    if not re.fullmatch(r'"[^"\r\n]+"', etag):
        raise ValueError("Wiki не вернула проверяемую версию файла. Обновление остановлено.")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("Статья имеет неподдерживаемую кодировку.") from exc
    return {"resource": resource, "path": path, "version": etag, "text": text,
            "title": str(page.get("title") or "Статья встречи")}


async def stage(message, user, item_id):
    from display_dates import transcript_dates
    from project_recordings import stored_block

    item = store.get_item(item_id, user)
    if not item or item["kind"] != "wiki" or item["status"] != "done" or item.get("deleted_at"):
        raise ValueError("Опубликованная статья недоступна.")
    page = await page_snapshot(item)
    rows, unpublished, missing = await references(item)
    rendered = section(rows, unpublished, missing)
    previous = stored_block(tracking_key(page["resource"]["page_id"]), page["text"])
    desired = transcript_dates(replace_section(page["text"], rendered, previous))
    if desired == page["text"]:
        await message.answer("Связи с опубликованными карточками уже актуальны.", reply_markup=ui.help_keyboard())
        return
    token = store.stage_object_action(user, "protocol_links", page["resource"], {
        "item_id": item_id, "version": page["version"], "path": page["path"],
        "desired_hash": digest(desired),
    })
    if not token:
        raise ValueError("Предыдущая операция со статьёй требует проверки. Откройте Wiki вручную.")
    await message.answer("Предпросмотр связей в статье «" + page["title"][:200] + "»\n\n" + rendered[:2700]
                         + "\nСохранить обновление в существующей статье?",
                         reply_markup=ui.markup([[ui.button("Обновить связи", f"o:confirm:{token}")],
                                                 [ui.button("Отменить", f"o:cancel:{token}")]]), parse_mode=None)


async def confirm(query, claimed, token):
    """Claim is durable and shared with edits/deletions of the same Wiki page."""
    write_started = False
    from display_dates import transcript_dates
    from project_recordings import save_block, stored_block

    try:
        item = store.get_item(claimed["value"]["item_id"], claimed["user_id"])
        if not item or item["kind"] != "wiki" or item["status"] != "done" or item.get("deleted_at"):
            raise ValueError("Статья больше не доступна.")
        page = await page_snapshot(item)
        if (page["resource"] != claimed["resource"] or page["path"] != claimed["value"]["path"]
                or page["version"] != claimed["value"]["version"]):
            raise ValueError("Статья изменилась после предпросмотра. Откройте обновление связей заново.")
        key = tracking_key(page["resource"]["page_id"])
        rendered = section(*await references(item))
        previous = stored_block(key, page["text"])
        desired = transcript_dates(replace_section(page["text"], rendered, previous))
        if digest(desired) != claimed["value"]["desired_hash"]:
            raise ValueError("Список карточек изменился после предпросмотра. Подтвердите новый список.")
        if desired != page["text"]:
            save_block(key, previous, pending=rendered.rstrip("\n"),
                       before=digest(page["text"]), after=digest(desired))
            write_started = True
            await nc._request("PUT", page["path"], data=desired.encode("utf-8"),
                              extra_headers={"If-Match": page["version"], "Content-Type": "text/markdown; charset=utf-8"},
                              expected=(200, 204))
            saved = await page_snapshot(item)
            if saved["text"] != desired:
                raise ValueError("Содержимое статьи после записи не подтверждено.")
            save_block(key, rendered.rstrip("\n"))
        store.finish_object_action(token, "done")
        await query.message.answer("Связи обновлены в существующей статье.", reply_markup=ui.help_keyboard())
    except Exception as exc:
        # A failed precondition proves that the conditional write was rejected.
        conflict = isinstance(exc, nc.NextcloudError) and exc.status == 412
        if write_started and conflict:
            save_block(key, previous)
        phase = "attention" if write_started and not conflict else "cancelled"
        store.finish_object_action(token, phase)
        if phase == "attention":
            logging.warning("Protocol link update unconfirmed; no automatic repeat")
            text = "Не удалось подтвердить обновление. Проверьте статью в Wiki; повтор заблокирован до проверки."
        elif isinstance(exc, ValueError):
            text = str(exc)
        elif conflict:
            text = "Статья изменилась во время записи. Откройте предпросмотр заново."
        else:
            text = "Не удалось проверить статью, карточки или права. Изменения не отправлены."
        await query.message.answer(text, reply_markup=ui.help_keyboard())


async def offer_updates(message, item):
    """Publishing a card offers confirmation; it never creates another Wiki page."""
    if item["kind"] != "task":
        return
    pages = [row for row in store.list_items(item["draft_id"], item["user_id"])
             if row["kind"] == "wiki" and row["status"] == "done" and not row.get("deleted_at")]
    if pages:
        await message.answer("Карточка создана. Обновите связи в опубликованной статье встречи:",
                             reply_markup=ui.markup([[ui.button("Обновить связи в протоколе", f'r:links:{page["id"]}')]
                                                    for page in pages]), parse_mode=None)
