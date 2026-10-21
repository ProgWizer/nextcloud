"""Owner-bound multi-select of actual board accounts, with an explicit save."""
import logging
from aiogram import F, Router

import material_ui as ui
import nextcloud_objects as nc
import task_index as index
import task_schema as schema
import workflow_store as store

router = Router(name="task_roles")
PAGE_SIZE = 20


def screen(session, page=0):
    users = session["users"]
    page = min(max(page, 0), max(0, (len(users) - 1) // PAGE_SIZE))
    selected = {p["uid"] for p in session["selected"]}
    rows = []
    for i in range(page * PAGE_SIZE, min((page + 1) * PAGE_SIZE, len(users))):
        user = users[i]
        label = ("✓ " if user["uid"] in selected else "") + user["name"][:30] + f' ({user["uid"]})'
        rows.append([ui.button(label, f'tc:set:{session["id"]}:{i}:{int(user["uid"] not in selected)}')])
    nav = []
    if page:
        nav.append(ui.button("Назад", f'tc:page:{session["id"]}:{page - 1}'))
    if (page + 1) * PAGE_SIZE < len(users):
        nav.append(ui.button("Далее", f'tc:page:{session["id"]}:{page + 1}'))
    if nav:
        rows.append(nav)
    rows.append([ui.button("Сохранить выбор", f'tc:save:{session["id"]}:{session["revision"]}')])
    rows.append([ui.button("Отменить", f'tc:cancel:{session["id"]}')])
    names = ", ".join(p["name"][:80] for p in session["selected"]) or "Никто не выбран"
    text = ("Контролирующие\n\n" + names + "\n\nВыберите до 20 аккаунтов участников доски. "
            "Достаточно подтверждения одного контролирующего. Изменения сохранятся по кнопке ниже.")
    return text, ui.markup(rows)


async def start(query, target):
    from object_actions import snapshot, deck_resource
    user = query.from_user.id
    if target["kind"] == "draft":
        item = store.get_item(target["id"], user)
        if not item or item["kind"] != "task" or item["status"] != "pending":
            raise ValueError("Черновик недоступен.")
        payload = item["payload"]
        board = payload.get("board_id")
        if not board:
            raise ValueError("Сначала выберите доску.")
        base, selected = index.version(payload), payload.get("controllers") or []
    else:
        resource = deck_resource(target["board_id"], target["stack_id"], target["card_id"])
        current = await snapshot(resource)
        _, _, meta = schema.parse(current["card"].get("description"))
        base, selected = current["version"], meta["controllers"] if meta else []
        board = target["board_id"]
    boards = await nc.list_boards()
    if not any(int(b["id"]) == int(board) for b in boards):
        raise ValueError("Доска недоступна для изменения.")
    users = schema.people(await nc.list_board_users(int(board)), limit=10_000)
    known = {p["uid"] for p in users}
    users += [p | {"name": p["name"] + " · нет доступа к доске"} for p in selected if p["uid"] not in known]
    store.clear_edit_request(user)
    from material_checks import clear_input
    clear_input(user)
    from review_ui import _deck_edit_requests
    _deck_edit_requests.pop(user, None)
    return index.begin(user, target, base, users, selected)


async def save(query, session, revision):
    from object_actions import snapshot, deck_resource
    user, target = query.from_user.id, session["target"]
    if target["kind"] == "draft":
        item = store.get_item(target["id"], user)
        if not item or item["status"] != "pending" or index.version(item["payload"]) != session["base_version"]:
            raise ValueError("Черновик изменился. Откройте выбор заново.")
        board = item["payload"]["board_id"]
        current = None
    else:
        resource = deck_resource(target["board_id"], target["stack_id"], target["card_id"])
        current = await snapshot(resource)
        if current["version"] != session["base_version"]:
            raise ValueError("Карточка изменилась. Откройте выбор заново.")
        board = target["board_id"]
    if not any(int(b["id"]) == int(board) for b in await nc.list_boards()):
        raise ValueError("Доска больше недоступна для изменения.")
    users = {p["uid"]: p for p in schema.people(await nc.list_board_users(int(board)), limit=10_000)}
    if any(p["uid"] not in users for p in session["selected"]):
        raise ValueError("Один из выбранных участников больше не имеет доступа к доске. Измените выбор.")
    selected = [users[p["uid"]] for p in session["selected"]]
    if not index.claim(session["id"], user, revision):
        raise ValueError("Выбор изменился или уже сохранён. Откройте его заново.")
    if target["kind"] == "draft":
        if not store.change_task_controllers(target["id"], user, session["base_version"], selected):
            raise ValueError("Черновик изменился. Откройте выбор заново.")
        from review_ui import _item_text, _item_buttons
        item = store.get_item(target["id"], user)
        await ui.present(query, _item_text(item), _item_buttons(item))
    else:
        value = {"version": current["version"], "controllers": selected}
        token = store.stage_object_action(user, "task_roles", resource, value)
        if not token:
            raise ValueError("Предыдущая операция требует проверки результата в Nextcloud.")
        names = ", ".join(p["name"][:80] for p in selected) or "Не назначены"
        await ui.present(query, f'Контролирующие карточки «{current["title"]}»:\n{names}\n\n'
                         'Сохранить выбор и таблицу? Достаточно подтверждения одного контролирующего.',
                         ui.markup([[ui.button("Сохранить", f"o:confirm:{token}")],
                                    [ui.button("Отменить", f"o:cancel:{token}")]]))


@router.callback_query(F.data.startswith("tc:"))
async def callback(query):
    if not query.from_user or not query.message or not ui.authorized(query.from_user.id):
        await query.answer("Нет доступа.", show_alert=True)
        return
    parts = query.data.split(":")
    await query.answer()
    try:
        action = parts[1]
        if action == "draft" and len(parts) == 3:
            session = await start(query, {"kind": "draft", "id": parts[2]})
        elif action == "deck" and len(parts) == 5:
            session = await start(query, {"kind": "deck", "board_id": int(parts[2]),
                                          "stack_id": int(parts[3]), "card_id": int(parts[4])})
        else:
            session = index.get(parts[2], query.from_user.id)
            if not session:
                raise ValueError("Выбор недоступен или устарел. Откройте карточку заново.")
            if action == "save" and len(parts) == 4:
                await save(query, session, int(parts[3]))
                return
            if action == "cancel":
                index.claim(session["id"], query.from_user.id, session["revision"])
                await ui.present(query, "Выбор отменён. Поля карточки сохранены.", ui.help_keyboard())
                return
            if action == "set" and len(parts) == 5 and parts[4] in {"0", "1"}:
                session = index.choose(session["id"], query.from_user.id, int(parts[3]), parts[4] == "1")
                if not session:
                    raise ValueError("Откройте выбор заново.")
            elif action != "page":
                raise ValueError("Откройте выбор заново.")
        page = int(parts[3]) if action == "page" and len(parts) == 4 else int(parts[3]) // PAGE_SIZE if action == "set" else 0
        text, keyboard = screen(session, page)
        await ui.present(query, text, keyboard)
    except (ValueError, IndexError, nc.NextcloudError) as exc:
        await query.message.answer(str(exc), reply_markup=ui.help_keyboard(), parse_mode=None)
    except Exception as exc:
        logging.warning("Task role selection unavailable (%s)", type(exc).__name__)
        await query.message.answer("Не удалось проверить доступ к участникам доски. Откройте выбор заново.",
                                   reply_markup=ui.help_keyboard())
