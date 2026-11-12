"""One project Wiki and overview card, explicit preview and durable partial-write journal."""
import hashlib
import json
import logging
import re
import time
from datetime import datetime, timezone
from urllib.parse import quote

import identity
import material_ui as ui
import nextcloud_objects as nc
import project_reports as reports
import protocol_links
import task_control
import workflow_store as store

KINDS = {"wiki", "card"}
DOCUMENT_LIMIT = 2*1024*1024


def initialize():
    with store._connect() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS project_summaries(
                server TEXT NOT NULL,board_id INTEGER NOT NULL,collective_id INTEGER NOT NULL,
                stack_id INTEGER NOT NULL,page_id INTEGER,card_id INTEGER,
                revision INTEGER NOT NULL DEFAULT 0,phase TEXT NOT NULL DEFAULT 'ready',token TEXT,
                PRIMARY KEY(server,board_id));
            CREATE TABLE IF NOT EXISTS project_summary_steps(
                token TEXT NOT NULL,step TEXT NOT NULL,state TEXT NOT NULL,value_json TEXT NOT NULL,
                PRIMARY KEY(token,step));
        """)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def resource(board):
    return {"type": "project_summary", "server": identity.credentials().base, "board_id": int(board)}


def mapping(board):
    with store._connect() as db:
        row = db.execute("SELECT * FROM project_summaries WHERE server=? AND board_id=?",
                         (identity.credentials().base, int(board))).fetchone()
    return dict(row) if row else None


def marker(kind, board):
    if kind not in KINDS:
        raise ValueError("Неизвестный раздел сводки.")
    return f"<!-- meeting-bot:project-{kind}:v1:{int(board)}:"


def section(text, kind, board, replacement=None):
    prefix, end = marker(kind, board), f"<!-- /meeting-bot:project-{kind} -->"
    generic = f"<!-- meeting-bot:project-{kind}:"
    matches = list(re.finditer(re.escape(prefix)+r"([a-f0-9]{64}) -->\n(.*?)"+re.escape(end), text, re.S))
    if not matches:
        if generic in text or end in text:
            raise ValueError("Блок сводки изменён вручную или относится к другой доске. Проверьте его в Nextcloud.")
        if replacement is None:
            return None
        body = replacement.rstrip("\n")+"\n"
        return text+("\n\n" if text and not text.endswith("\n\n") else "")+prefix+digest(body)+" -->\n"+body+end+"\n"
    if len(matches) != 1 or text.count(generic) != 1 or text.count(end) != 1:
        raise ValueError("В объекте несколько блоков сводки. Устраните неоднозначность в Nextcloud.")
    match = matches[0]
    if digest(match[2]) != match[1]:
        raise ValueError("Управляемая часть сводки отредактирована вручную. Автоматическое обновление остановлено.")
    if replacement is None:
        return match[2]
    body = replacement.rstrip("\n")+"\n"
    return text[:match.start()]+prefix+digest(body)+" -->\n"+body+end+text[match.end():]


def is_overview(card):
    return "<!-- meeting-bot:project-card:" in str(card.get("description") or "")


def title(board):
    return f"Состояние проекта — доска {int(board)}"


def card_title(board):
    return f"Обзор проекта — доска {int(board)}"


async def destinations(board_id, collective_id, stack_id, *, current=None):
    boards = await nc.list_boards()
    board = next((entry for entry in boards if int(entry["id"]) == int(board_id)), None)
    if not board:
        raise ValueError("Нет права редактировать проектную доску.")
    stacks = await nc.list_stacks(board_id)
    stack = next((entry for entry in stacks if int(entry["id"]) == int(stack_id)), None)
    if not stack and not (current and current.get("card_id")):
        raise ValueError("Колонка больше недоступна. Выберите её заново.")
    if any(not isinstance(entry.get("cards"), list) for entry in stacks):
        raise ValueError("Deck вернул неполный список карточек. Создание или обновление сводки остановлено.")
    collectives = await nc.list_collectives()
    collective = next((entry for entry in collectives if int(entry["id"]) == int(collective_id)), None)
    if not collective:
        raise ValueError("Нет права редактировать выбранный раздел Wiki.")
    value = await nc._json("GET", f"{nc.COLLECTIVES_PATH}/collectives/{int(collective_id)}/pages")
    if not isinstance(value, dict) or not isinstance(value.get("pages"), list):
        raise ValueError("Не удалось проверить страницы Wiki.")
    pages = [page for page in value["pages"] if not page.get("trashTimestamp")]
    landing = next((page for page in pages if page.get("fileName") == "Readme.md" and page.get("parentId") == 0), None)
    if not landing:
        raise ValueError("Не найдена корневая страница Wiki.")
    target_page = next((page for page in pages if current and page.get("id") == current.get("page_id")), None)
    cards = [(entry, card) for entry in stacks for card in entry.get("cards") or [] if not card.get("deletedAt")]
    target_pair = next(((entry, card) for entry, card in cards if current and card.get("id") == current.get("card_id")), None)
    if target_pair:
        full_card = await nc.get_card(board_id, int(target_pair[0]["id"]), int(target_pair[1]["id"]))
        if full_card.get("deletedAt") or int(full_card.get("stackId", target_pair[0]["id"])) != int(target_pair[0]["id"]):
            raise ValueError("Обзорная карточка перемещена во время проверки.")
        target_pair = target_pair[0], full_card
        stack = target_pair[0]
    if current and current.get("page_id") and not target_page:
        raise ValueError("Статья сводки удалена или недоступна. Восстановите её; новая не создаётся автоматически.")
    if current and current.get("card_id") and not target_pair:
        raise ValueError("Обзорная карточка удалена, перемещена в другую доску или недоступна. Новая автоматически не создаётся.")
    duplicate_pages = [page for page in pages if page.get("title") == title(board_id) and page != target_page]
    duplicate_cards = [card for _, card in cards if (card.get("title") == card_title(board_id) or is_overview(card))
                       and (not target_pair or int(card["id"]) != int(target_pair[1]["id"]))]
    if duplicate_pages or duplicate_cards:
        raise ValueError("Найдена другая статья или карточка сводки. Проверьте существующие объекты до создания дубля.")
    return {"board": board, "stack": stack, "collective": collective, "landing": landing, "page": target_page,
            "card": target_pair[1] if target_pair else None, "card_stack": target_pair[0] if target_pair else stack}


async def wiki_snapshot(targets):
    page = targets["page"]
    if not page or not page.get("fileName"):
        raise ValueError("Страница сводки недоступна.")
    setting = await nc._json("GET", nc.COLLECTIVES_PATH+"/settings/user/user_folder")
    folder = (setting.get("user_folder") if isinstance(setting, dict) else "") or "/.Collectives"
    credential = identity.credentials()
    path = f"/remote.php/dav/files/{quote(credential.uid, safe='')}/"+nc._safe_path(
        folder, targets["collective"]["name"], page.get("filePath") or "", page["fileName"])
    _, raw, headers = await nc._request("GET", path, include_headers=True, response_limit=2*1024*1024)
    etag = next((value for key, value in headers.items() if key.lower() == "etag"), "")
    if not re.fullmatch(r'"[^"\r\n]+"', etag):
        raise ValueError("Wiki не вернула сильный ETag. Обновление остановлено.")
    return {"text": raw.decode("utf-8"), "version": etag, "path": path}


async def sources(board_id, *, as_of=None):
    snapshot = await reports.snapshot(board_id)
    if snapshot["warnings"]:
        raise ValueError("Не все карточки проекта прочитаны. Сводка не заменена неполными данными.")
    rows = [row for row in snapshot["tasks"] if not is_overview(row["card"])]
    done = [row for row in rows if row["state"] in {"accepted", "completed", "done"}]
    active = [row for row in rows if row["state"] not in {"accepted", "completed", "done", "archived"}]
    pending = [row for row in active if not row["assignees"] or not row["card"].get("duedate")
               or row["state"] in {"rejected", "changed", "unknown"}]
    stages = {}
    for row in rows:
        stages.setdefault(str(row["stack"].get("title") or row["stack"]["id"]), []).append(row)
    from display_dates import moment, due
    when = moment(as_of or time.time())
    label = protocol_links.markdown_label
    def line(row):
        card, meta = row["card"], row["meta"] or {}
        people = ", ".join(person["name"]+" ("+person["uid"]+")" for person in row["assignees"]) or "не назначен"
        result = f'- [{label(card.get("title"))}]({row["url"]}) — {task_control.LABELS[row["state"]]}; '
        result += f'исполнитель: {label(people)}; срок: {label(due(card.get("duedate")))}.'
        if meta.get("result"):
            result += " Результат по карточке: "+label(meta["result"]) + "."
        if (meta.get("control") or {}).get("comment"):
            result += " Причина возврата: "+label(meta["control"]["comment"])+"."
        return result
    board = snapshot["boards"][0]
    lines = [f'## Текущее состояние проекта «{label(board.get("title"))}»', "", "Данные актуальны на "+when+".",
             "Срез отражает доступные карточки сейчас. Общий статус проекта и решения руководителя — в ручных пояснениях.",
             "", "### Этапы на доске"]
    lines += [f"- {label(stage)}: {len(values)} карточек." for stage, values in stages.items()]
    lines += ["", "### Текущие задачи и следующие действия", *[line(row) for row in active]]
    if not active:
        lines.append("В прочитанных карточках нет текущих незавершённых задач.")
    lines += ["", "### Что требует уточнения", *[line(row) for row in pending]]
    if not pending:
        lines.append("В прочитанных карточках не найдены пропуски исполнителя/срока и состояния, требующие повторного решения.")
    lines += ["", "### Сделано по текущим карточкам", *[line(row) for row in done]]
    if not done:
        lines.append("В прочитанных карточках нет подтверждённого текущего завершения.")
    materials, material_warnings = await related_materials({int(row["card"]["id"]) for row in rows})
    lines += ["", "### Связанные встречи и материалы"]
    lines += [f'- [{label(entry["title"])}]({entry["url"]})' for entry in materials]
    if not materials:
        lines.append("Подтверждённых доступных статей встреч, связанных с карточками через публикации бота, не найдено.")
    lines += material_warnings
    lines += ["", "### Границы данных",
              "История ниже отражает текущие завершённые карточки, а не полный журнал всех прошлых действий. "
              "Изменения за период доступны в «Истории проектов». Архивные доски и удалённые объекты не восстанавливаются.",
              "Нерешённые вопросы вне карточек и ссылки на другие встречи и материалы добавляются руководителем в ручные пояснения."]
    return {"text": "\n".join(lines)+"\n",
            "version": reports.fingerprint({"cards": snapshot["version"], "board": board,
                                             "materials": materials, "notes": material_warnings}), "board": board,
            "active_count": len(active), "done_count": len(done), "unassigned_count": sum(not row["assignees"] for row in active),
            "as_of": when}


async def related_materials(card_ids):
    """Only confirmed meeting publications, matched by native IDs and personal read access."""
    import object_actions
    import wiki_sources as wiki
    with store._connect() as db:
        tasks = db.execute("SELECT draft_id,resource_url,payload_json FROM items WHERE kind='task' AND status='done' AND COALESCE(deleted_at,0)=0").fetchall()
        pages = db.execute("SELECT draft_id,resource_url,payload_json FROM items WHERE kind='wiki' AND status='done' AND COALESCE(deleted_at,0)=0").fetchall()
    drafts = set()
    for task in tasks:
        try:
            value = object_actions.published_resource({"kind": "task", "status": "done", "resource_url": task["resource_url"],
                                                       "payload": json.loads(task["payload_json"])})
            if int(value["card_id"]) in card_ids:
                drafts.add(task["draft_id"])
        except (ValueError, KeyError, TypeError):
            continue
    ids = set()
    for page in pages:
        if page["draft_id"] not in drafts:
            continue
        try:
            value = object_actions.published_resource({"kind": "wiki", "status": "done", "resource_url": page["resource_url"],
                                                       "payload": json.loads(page["payload_json"])})
            ids.add((value["collective_id"], value["page_id"]))
        except (ValueError, KeyError, TypeError):
            continue
    if not ids:
        return [], []
    entries, notes = await wiki.catalogue()
    folder = await wiki.user_folder()
    available = {(int(entry["collective"]["id"]), int(entry["page"]["id"])): entry for entry in entries}
    result = []
    for key in sorted(ids)[:100]:
        if key not in available:
            notes.append("Некоторые связанные материалы недоступны текущему аккаунту.")
            continue
        try:
            document = await wiki.read(available[key], folder)
            result.append({k: document[k] for k in ("id", "title", "url")})
        except Exception:
            notes.append("Некоторые связанные материалы не прочитаны и не включены в сводку.")
    if len(ids) > 100:
        notes.append("Прочитаны первые 100 связанных материалов.")
    return result, list(dict.fromkeys(notes))


def overview(source, wiki_url):
    return (f'## Сводка проекта\n\n[Полное состояние проекта в Wiki]({wiki_url})\n\n'
            f'Актуальность: {source["as_of"]}.\n'
            f'Текущих задач: {source["active_count"]}; завершено по текущим карточкам: {source["done_count"]}; '
            f'без личного исполнителя: {source["unassigned_count"]}.\n'
            'Следующие действия, сроки, ответственные и пояснения приведены в статье.\n')


def wiki_link(targets):
    from wiki_sources import page_link
    return page_link(targets["collective"], targets["page"])


def step(token, name, state, value=None):
    with store._connect() as db:
        db.execute("INSERT OR REPLACE INTO project_summary_steps VALUES(?,?,?,?)",
                   (token, name, state, json.dumps(value or {}, ensure_ascii=False)))


def update_mapping(board, **changes):
    if not changes or set(changes)-{"page_id", "card_id", "stack_id", "phase", "token"}:
        raise ValueError("Неизвестное изменение сводки.")
    with store._connect() as db:
        db.execute("UPDATE project_summaries SET "+",".join(key+"=?" for key in changes)+
                   ",revision=revision+1 WHERE server=? AND board_id=?",
                   (*changes.values(), identity.credentials().base, int(board)))


async def stage(message, user, board_id, collective_id, stack_id):
    if identity.actor_id() != user:
        raise ValueError("Не подтверждён личный контекст публикации.")
    saved = mapping(board_id)
    if saved and saved["phase"] != "ready":
        raise ValueError("Предыдущая публикация сводки требует проверки. Нажмите «Проверить результат».")
    if saved and (saved["collective_id"] != collective_id):
        raise ValueError("Сводка уже связана с другим разделом Wiki. Сначала откройте существующую.")
    targets = await destinations(board_id, collective_id, stack_id, current=saved)
    source = await sources(board_id)
    wiki = await wiki_snapshot(targets) if targets["page"] else None
    if wiki:
        section(wiki["text"], "wiki", board_id)
    if targets["card"]:
        section(targets["card"].get("description") or "", "card", board_id)
    if len(section(wiki["text"] if wiki else "", "wiki", board_id, source["text"]).encode()) > DOCUMENT_LIMIT-1024:
        raise ValueError("Полная сводка превышает допустимый размер Wiki. Сократите проектные материалы перед публикацией.")
    value = {"uid": identity.credentials().uid, "board_id": board_id, "collective_id": collective_id,
             "stack_id": int(targets["card_stack"]["id"]), "mapping_revision": saved["revision"] if saved else None,
             "source": source, "wiki": wiki, "card_version": reports.fingerprint(targets["card"]) if targets["card"] else None}
    token = store.stage_object_action(user, "project_summary", resource(board_id), value)
    if not token:
        raise ValueError("Сводка уже публикуется или требует проверки.")
    action = "Обновить" if saved else "Создать"
    await message.answer(action+" одну статью и одну обзорную карточку?\n"
                         f'Проект: {str(targets["board"].get("title"))[:200]}\n'
                         f'Wiki: {str(targets["collective"]["name"])[:200]}\n'
                         f'Колонка карточки: {str(targets["card_stack"].get("title"))[:100]}\n\n'
                         f'Статья: {"обновить ID "+str(targets["page"]["id"]) if targets["page"] else "создать"}; '
                         f'карточка: {"обновить ID "+str(targets["card"]["id"]) if targets["card"] else "создать"}.\n\n'
                         +source["text"][:2200]+"\n\nМеняется только управляемая часть; ручные пояснения сохраняются.",
                         reply_markup=ui.markup([[ui.button("Полный предпросмотр", "ps:preview:"+token+":0")],
                                                 [ui.button("Подтвердить сводку", "o:confirm:"+token)],
                                                 [ui.button("Отменить", "o:cancel:"+token)]]), parse_mode=None)
    return token


def begin_mapping(value, token):
    server = identity.credentials().base
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM project_summaries WHERE server=? AND board_id=?",
                         (server, value["board_id"])).fetchone()
        if row:
            if row["phase"] != "ready" or row["revision"] != value["mapping_revision"]:
                raise ValueError("Сводка изменилась после предпросмотра.")
            db.execute("UPDATE project_summaries SET phase='publishing',token=?,revision=revision+1 WHERE server=? AND board_id=?",
                       (token, server, value["board_id"]))
        else:
            if value["mapping_revision"] is not None:
                raise ValueError("Связь сводки изменилась. Откройте заново.")
            db.execute("""INSERT INTO project_summaries(server,board_id,collective_id,stack_id,phase,token)
                          VALUES(?,?,?,?,'publishing',?)""",
                       (server, value["board_id"], value["collective_id"], value["stack_id"], token))


async def confirm(query, claimed, token):
    value = claimed["value"]
    board_id = value["board_id"]
    writing, reserved, active_step = False, False, None
    def check_actor():
        if identity.actor_id() != claimed["user_id"] or value["uid"] != identity.credentials().uid:
            raise ValueError("Личный аккаунт изменился во время публикации. Новая запись остановлена.")
    try:
        if claimed["resource"] != resource(board_id) or value["uid"] != identity.credentials().uid:
            raise ValueError("Аккаунт или сервер подтверждающего изменился.")
        saved = mapping(board_id)
        if (saved["revision"] if saved else None) != value["mapping_revision"]:
            raise ValueError("Связь сводки изменилась после предпросмотра.")
        targets = await destinations(board_id, value["collective_id"], value["stack_id"], current=saved)
        current_source = await sources(board_id)
        if current_source["version"] != value["source"]["version"]:
            raise ValueError("Данные проекта изменились после предпросмотра. Подтвердите новую сводку.")
        wiki = await wiki_snapshot(targets) if targets["page"] else None
        if wiki != value["wiki"] or (reports.fingerprint(targets["card"]) if targets["card"] else None) != value["card_version"]:
            raise ValueError("Статья или обзорная карточка изменились. Откройте предпросмотр заново.")
        await identity.validate_current()
        begin_mapping(value, token)
        reserved = True
        if not targets["page"]:
            check_actor()
            active_step = "wiki_create"
            step(token, active_step, "started")
            writing = True
            response = await nc._json("POST", f'{nc.COLLECTIVES_PATH}/collectives/{value["collective_id"]}/pages/{int(targets["landing"]["id"])}',
                                      json_data={"title": title(board_id)})
            page = response.get("page") if isinstance(response, dict) else None
            if not isinstance(page, dict) or type(page.get("id")) is not int or page["id"] <= 0:
                raise ValueError("ID созданной статьи не подтверждён.")
            update_mapping(board_id, page_id=page["id"])
            targets["page"] = page
            step(token, active_step, "done", {"id": page["id"]})
            wiki = await wiki_snapshot(targets)
        desired_wiki = section(wiki["text"], "wiki", board_id, value["source"]["text"])
        if section(wiki["text"], "wiki", board_id) is None:
            desired_wiki += "\n## Ручные пояснения и открытые вопросы\n\nДобавляйте здесь общий статус проекта, вопросы и дополнительные ссылки. Эта часть сохраняется при обновлении.\n"
        if desired_wiki != wiki["text"]:
            if len(desired_wiki.encode()) > DOCUMENT_LIMIT:
                raise ValueError("Размер статьи превышает предел; запись остановлена.")
            check_actor()
            active_step = "wiki_put"
            step(token, active_step, "started", {"hash": digest(desired_wiki)})
            writing = True
            await nc._request("PUT", wiki["path"], data=desired_wiki.encode(),
                              extra_headers={"If-Match": wiki["version"], "Content-Type": "text/markdown; charset=utf-8"},
                              expected=(200, 204))
            verified = await wiki_snapshot(targets)
            if verified["text"] != desired_wiki:
                raise ValueError("Текст статьи после записи не подтверждён.")
            step(token, active_step, "done", {"hash": digest(desired_wiki)})
        # Recheck sources and destinations before the second external object.
        saved = mapping(board_id)
        fresh = await destinations(board_id, value["collective_id"], value["stack_id"], current=saved)
        if (await sources(board_id))["version"] != value["source"]["version"]:
            raise ValueError("Карточки изменились после обновления Wiki. Перед продолжением проверьте частичный результат.")
        link = wiki_link(fresh)
        current_card = fresh["card"]
        old_text = str(current_card.get("description") or "") if current_card else ""
        desired_card = section(old_text, "card", board_id, overview(value["source"], link))
        if section(old_text, "card", board_id) is None:
            desired_card += "\nРучные пояснения к обзорной карточке можно добавлять за пределами управляемого блока.\n"
        if current_card:
            if reports.fingerprint(current_card) != value["card_version"]:
                raise ValueError("Обзорная карточка изменилась после предпросмотра.")
            if desired_card != old_text:
                check_actor()
                active_step = "card_update"
                step(token, active_step, "started", {"hash": digest(desired_card)})
                writing = True
                await nc.update_card(board_id, int(fresh["card_stack"]["id"]), current_card, {"description": desired_card})
                verified_card = await nc.get_card(board_id, int(fresh["card_stack"]["id"]), int(current_card["id"]))
                if str(verified_card.get("description") or "") != desired_card:
                    raise ValueError("Текст обзорной карточки после записи не подтверждён.")
                step(token, active_step, "done", {"hash": digest(desired_card)})
        else:
            check_actor()
            active_step = "card_create"
            step(token, active_step, "started", {"hash": digest(desired_card)})
            writing = True
            response = await nc._json("POST", f'{nc.DECK_PATH}/boards/{board_id}/stacks/{value["stack_id"]}/cards',
                                      json_data={"title": card_title(board_id), "type": "plain", "order": 999,
                                                 "description": desired_card, "duedate": None})
            if not isinstance(response, dict) or type(response.get("id")) is not int or response["id"] <= 0:
                raise ValueError("ID созданной обзорной карточки не подтверждён.")
            update_mapping(board_id, card_id=response["id"], stack_id=value["stack_id"])
            verified_card = await nc.get_card(board_id, value["stack_id"], response["id"])
            if verified_card.get("description") != desired_card:
                raise ValueError("Текст созданной карточки не подтверждён.")
            step(token, active_step, "done", {"hash": digest(desired_card), "id": response["id"]})
        update_mapping(board_id, phase="ready", token=None, stack_id=int(fresh["card_stack"]["id"]))
        store.finish_object_action(token, "done")
        try:
            from project_recordings import register
            register(claimed["user_id"], board_id, value["collective_id"], int(fresh["page"]["id"]))
        except Exception as exc:
            logging.warning("Project recording sync registration deferred (%s)", type(exc).__name__)
        await query.message.answer("Сводка сохранена в одной статье и одной обзорной карточке.\n"+link,
                                   reply_markup=ui.help_keyboard(), parse_mode=None)
    except Exception as exc:
        rejected = isinstance(exc, nc.NextcloudError) and exc.status == 412
        if rejected and active_step:
            step(token, active_step, "rejected")
        if reserved:
            update_mapping(board_id, phase="attention" if writing else "ready")
        store.finish_object_action(token, "attention" if writing else "cancelled")
        if writing:
            logging.warning("Project summary publication unconfirmed (%s)", type(exc).__name__)
            await query.message.answer("Публикация сводки завершена частично или её результат не подтверждён. "
                                       "Повторная запись заблокирована; проверьте результат.",
                                       reply_markup=ui.markup([[ui.button("Проверить результат", f"ps:check:{board_id}")],
                                                               [ui.button(ui.HOME, "m:home")]]))
        else:
            await query.message.answer(str(exc) if isinstance(exc, ValueError) else
                                       "Не удалось проверить источники или права. Изменения не отправлены.")


async def reconcile(board_id):
    saved = mapping(board_id)
    if not saved or saved["phase"] == "ready":
        return "Неподтверждённых операций сводки нет."
    if saved["phase"] != "attention":
        raise ValueError("Публикация сводки ещё выполняется. Дождитесь результата.")
    targets = await destinations(board_id, saved["collective_id"], saved["stack_id"], current=saved)
    with store._connect() as db:
        steps = [dict(row) for row in db.execute("SELECT * FROM project_summary_steps WHERE token=?", (saved["token"],))]
    for entry in steps:
        value = json.loads(entry["value_json"])
        name = entry["step"]
        if entry["state"] != "started":
            continue
        if name == "wiki_create" and not saved["page_id"]:
            raise ValueError("Nextcloud не подтвердил ID статьи. Найдите результат создания в Wiki; новый POST заблокирован.")
        if name == "card_create" and not saved["card_id"]:
            raise ValueError("Nextcloud не подтвердил ID карточки. Найдите результат создания в Deck; новый POST заблокирован.")
        if name == "wiki_put":
            actual = await wiki_snapshot(targets)
            if digest(actual["text"]) != value["hash"]:
                raise ValueError("Результат записи Wiki не подтверждён. Проверьте статью вручную; повтор пока заблокирован.")
        if name in {"card_update", "card_create"}:
            actual = await nc.get_card(board_id, int(targets["card_stack"]["id"]), saved["card_id"])
            if digest(str(actual.get("description") or "")) != value["hash"]:
                raise ValueError("Результат записи Deck не подтверждён. Проверьте карточку вручную; повтор пока заблокирован.")
        step(saved["token"], name, "done", value)
    # Known conditional rejection is safe; known IDs prevent creation of a second object.
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT revision FROM project_summaries WHERE server=? AND board_id=?",
                         (saved["server"], board_id)).fetchone()
        if not row or row["revision"] != saved["revision"]:
            raise ValueError("Состояние публикации изменилось. Проверьте снова.")
        db.execute("UPDATE project_summaries SET phase='ready',token=NULL,revision=revision+1 WHERE server=? AND board_id=?",
                   (saved["server"], board_id))
        db.execute("UPDATE object_actions SET phase='cancelled' WHERE token=? AND kind='project_summary' AND phase='attention'",
                   (saved["token"],))
    return "Подтверждённые объекты проверены. Откройте новый предпросмотр: существующие ID будут сохранены."


def recover():
    with store._connect() as db:
        db.execute("UPDATE project_summaries SET phase='attention' WHERE phase='publishing'")
