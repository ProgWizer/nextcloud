"""Personal task lists, explicit submission, and version-bound review decisions."""
import logging
import os
from datetime import date

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton

import identity
import material_ui as ui
import rich_ui
import nextcloud_objects as nc
import object_actions
import personal_tasks as tasks
import task_control
import task_schema
import workflow_store as store

router = Router(name="personal_tasks")
DO, CHECK = "Мне выполнить", "Мне проверить"
TODAY_DO, TODAY_CHECK = "Что мне сделать сегодня?", "Что мне сегодня проверить?"
ACTION_LABELS = {"submit": "Передать на проверку", "approve": "Принять результат",
                 "reject": "Вернуть на доработку", "complete": "Завершить без контроля"}
STATUS_LABELS = {"active": "Требуют моего действия", "all": "Все состояния",
                 **{key: task_control.LABELS[key] for key in ("work", "review", "accepted", "rejected", "changed", "done")}}


def allowed(message, user):
    return bool(message and ui.authorized(user) and message.chat.type == "private" and message.chat.id == user)


async def show(message, user, page=0):
    value = tasks.filters(user)
    rows, warnings, boards = await tasks.collect(identity.credentials().uid, value)
    last = max(0, (len(rows)-1)//8)
    page = min(max(0, page), last)
    buttons = []
    for row in rows[page*8:(page+1)*8]:
        board, stack, card = row["board"], row["stack"], row["card"]
        label = f'{str(card.get("title") or "Без названия")[:28]} · {str(board.get("title") or "")[:16]}'
        buttons.append([ui.button(label, f'p:card:{int(board["id"])}:{int(stack["id"])}:{int(card["id"])}')])
    navigation = []
    if page:
        navigation.append(ui.button("← Назад", f"p:list:{page-1}"))
    if page < last:
        navigation.append(ui.button("Дальше →", f"p:list:{page+1}"))
    if navigation:
        buttons.append(navigation)
    buttons += [[ui.button("Проект", "p:projects:0"), ui.button("Период", "p:periods")],
                [ui.button("Статус", "p:statuses"), ui.button("Обновить", f"p:list:{page}")],
                [ui.button(DO, "p:role:do"), ui.button(CHECK, "p:role:check")],
                [ui.button(ui.HOME, "m:home")]]
    project = next((str(b.get("title") or "") for b in boards if int(b["id"]) == value["board"]), "Все проекты")
    date_meaning = "дата передачи/решения" if value["role"] == "check" else "срок выполнения"
    text = (f'{CHECK if value["role"] == "check" else DO}\n'
            f'Проект: {project[:200]}\nПериод ({date_meaning}): {tasks.period_label(value)}\n'
            f'Статус: {STATUS_LABELS[value["status"]]}\n'
            f'Найдено: {len(rows)}. Страница {page+1} из {last+1}.')
    if not rows:
        text += "\nПодходящих задач среди прочитанных карточек нет."
    if warnings:
        text += "\n\nСписок неполный:\n" + "\n".join(warnings[:5])
    if value["role"] == "check":
        text += "\n\nВ ожидание проверки задача попадает после передачи результата исполнителем. Достаточно одного подтверждения."
    await rich_ui.send(message, text, ui.markup(buttons), html=rich_ui.detail(text))


async def entry(message, user, role, today=False):
    from miniapp_tools import running_in_cabinet
    if not running_in_cabinet.get():
        store.clear_edit_request(user)
        store.cancel_ready_actions(user)
        store.set_input_mode(user, None)
        import material_checks
        material_checks.clear_input(user)
        from review_ui import _deck_edit_requests
        _deck_edit_requests.pop(user, None)
    tasks.filters(user, {**tasks.DEFAULT, "role": role, "period": "today" if today else "all"})
    await show(message, user)


def begin_input(user, kind, value):
    from miniapp_tools import running_in_cabinet
    if not running_in_cabinet.get():
        store.clear_edit_request(user)
        store.cancel_ready_actions(user)
        store.set_input_mode(user, None)
        import material_checks
        material_checks.clear_input(user)
        from review_ui import _deck_edit_requests
        _deck_edit_requests.pop(user, None)
    tasks.set_input(user, kind, value)


@router.message(Command("mytasks", "control"))
@router.message(F.text.in_({DO, CHECK, TODAY_DO, TODAY_CHECK}))
async def entry_message(message):
    user = message.from_user.id
    if not allowed(message, user):
        await message.answer("Нет доступа.")
        return
    text = (message.text or "").split("@")[0]
    role = "check" if text in {CHECK, TODAY_CHECK, "/control"} else "do"
    try:
        await entry(message, user, role, text in {TODAY_DO, TODAY_CHECK})
    except Exception as exc:
        logging.warning("Personal task list unavailable (%s)", type(exc).__name__)
        await message.answer("Не удалось прочитать личные задачи. Проверьте подключение и права.", reply_markup=ui.help_keyboard())


async def open_card(message, user, board_id, stack_id, card_id):
    uid = identity.credentials().uid
    boards = await nc.list_boards(include_readonly=True)
    board = next((b for b in boards if int(b["id"]) == board_id), None)
    if not board:
        raise ValueError("Проект недоступен.")
    card = await nc.get_card(board_id, stack_id, card_id)
    if card.get("deletedAt") or (card.get("stackId") is not None and int(card["stackId"]) != stack_id):
        raise ValueError("Карточка удалена или перемещена. Обновите список.")
    unknown = False
    try:
        _, _, meta = task_schema.parse(card.get("description"))
    except task_schema.TaskFormatError:
        meta, unknown = None, True
    meta = meta or task_schema.metadata()
    if uid not in {p["uid"] for p in task_schema.assignees(card) + meta["controllers"]}:
        raise ValueError("Вы больше не назначены исполнителем или контролирующим этой задачи.")
    editable = bool((board.get("permissions") or {}).get("PERMISSION_EDIT"))
    buttons = [[InlineKeyboardButton(text="Открыть карточку Nextcloud",
                url=nc._public_url(f"/apps/deck/#/board/{board_id}/card/{card_id}"))]]
    buttons.append([ui.button("История карточки", f"h:card:{card_id}")])
    if editable and not unknown:
        buttons += [[ui.button(ACTION_LABELS[action], f"p:act:{action}:{board_id}:{stack_id}:{card_id}")]
                    for action in task_control.actions(card, uid, meta)]
        buttons.append([ui.button("Заполнить результат", f"d:e:{board_id}:{stack_id}:{card_id}:task_result")])
    buttons += [[ui.button("← К личному списку", "p:list:0")], [ui.button(ui.HOME, "m:home")]]
    people = ", ".join(p["name"] + " (" + p["uid"] + ")" for p in meta["controllers"]) or "Не назначены"
    text = (f'{card.get("title") or "Без названия"}\nПроект: {board.get("title")}\n'
            f'Срок: {nc.format_due_date(card.get("duedate"), timezone_name=os.getenv("MEETING_TIMEZONE", "Europe/Moscow"))}\n'
            f'Контролирующие: {people[:700]}\n\n{task_control.LABELS["unknown"] if unknown else task_control.describe(card, meta)}\n\n'
            f'Результат: {meta.get("result") or "Не указан"}')
    if not editable:
        text += "\n\nУ вас доступ только для чтения. Изменения недоступны."
    for part in ui.pages(text):
        await message.answer(part, parse_mode=None)
    await message.answer("Действия с задачей", reply_markup=ui.markup(buttons))


async def stage(message, user, resource, action, comment="", expected_version=None):
    current = await object_actions.snapshot(resource)
    if expected_version is not None and current["version"] != expected_version:
        raise ValueError("Задача изменилась во время ввода. Откройте её заново.")
    uid = identity.credentials().uid
    task_control.transition(current["card"], uid, action, comment=comment)
    token = store.stage_object_action(user, "task_control", resource,
        {"version": current["version"], "action": action, "comment": comment, "actor_uid": uid})
    if not token:
        raise ValueError("Предыдущая операция по карточке требует проверки. Автоматический повтор заблокирован.")
    text = f'{ACTION_LABELS[action]}: «{current["title"][:250]}»?'
    if comment:
        text += "\nПричина возврата: " + comment
    if action == "approve":
        text += "\nОдного подтверждения достаточно. Задача будет завершена для всех контролирующих."
    await message.answer(text, reply_markup=ui.markup([[ui.button("Подтвердить", "o:confirm:" + token)],
                                                       [ui.button("Отменить", "o:cancel:" + token)]]), parse_mode=None)


@router.callback_query(F.data.startswith("p:"))
async def callback(query):
    user = query.from_user.id
    if not allowed(query.message, user):
        await query.answer("Нет доступа.", show_alert=True)
        return
    await query.answer()
    parts = query.data.split(":")
    action = parts[1]
    try:
        if action == "list":
            tasks.clear_input(user)
            await show(query.message, user, int(parts[2]))
        elif action == "role":
            await entry(query.message, user, parts[2])
        elif action == "card":
            await open_card(query.message, user, *map(int, parts[2:5]))
        elif action == "act":
            resource = object_actions.deck_resource(*map(int, parts[3:6]))
            if parts[2] == "reject":
                current = await object_actions.snapshot(resource)
                uid = identity.credentials().uid
                if "reject" not in task_control.actions(current["card"], uid):
                    raise ValueError("Задача больше не ожидает вашей проверки.")
                begin_input(user, "reject", {"resource": resource, "version": current["version"]})
                await query.message.answer("Напишите причину возврата (до 2000 символов). Затем я покажу подтверждение. Отмена — /cancel.")
            else:
                await stage(query.message, user, resource, parts[2])
        elif action == "projects":
            boards = await nc.list_boards(include_readonly=True)
            page = min(max(0, int(parts[2])), max(0, (len(boards)-1)//12))
            rows = [[ui.button("Все проекты", "p:board:0")]]
            rows += [[ui.button(str(b.get("title") or b["id"]), f'p:board:{int(b["id"])}')] for b in boards[page*12:(page+1)*12]]
            if page:
                rows.append([ui.button("← Назад", f"p:projects:{page-1}")])
            if (page+1)*12 < len(boards):
                rows.append([ui.button("Дальше →", f"p:projects:{page+1}")])
            rows.append([ui.button("К списку", "p:list:0")])
            await query.message.answer("Выберите проект", reply_markup=ui.markup(rows))
        elif action == "periods":
            value = tasks.filters(user)
            rows = [[ui.button(tasks.period_label({**value, "period": period}), "p:period:" + period)]
                    for period in ("all", "today", "week", "overdue", "nodate")]
            rows += [[ui.button("Указать даты", "p:range")], [ui.button("К списку", "p:list:0")]]
            await query.message.answer("Период по сроку выполнения или дате передачи/решения контроля", reply_markup=ui.markup(rows))
        elif action == "statuses":
            rows = [[ui.button(label, "p:status:" + key)] for key, label in STATUS_LABELS.items()]
            rows.append([ui.button("К списку", "p:list:0")])
            await query.message.answer("Выберите состояние", reply_markup=ui.markup(rows))
        elif action == "range":
            begin_input(user, "range", {})
            await query.message.answer("Напишите две даты включительно: 2026-10-20 2026-10-27. Отмена — /cancel.")
        elif action in {"board", "period", "status"}:
            tasks.filters(user, {action: int(parts[2]) if action == "board" else parts[2]})
            await show(query.message, user)
        else:
            raise ValueError("Откройте личный список заново.")
    except (ValueError, identity.IdentityError) as exc:
        await query.message.answer(str(exc), parse_mode=None, reply_markup=ui.help_keyboard())
    except Exception as exc:
        logging.warning("Personal task action unavailable (%s)", type(exc).__name__)
        await query.message.answer("Не удалось прочитать задачу или проверить права. Изменения не подтверждены.", reply_markup=ui.help_keyboard())


async def consume_text(message):
    user = message.from_user.id
    pending = tasks.get_input(user)
    if not pending:
        return False
    if pending["expired"]:
        tasks.clear_input(user)
        await message.answer("Время ввода истекло. Откройте личный список и выберите действие заново.")
        return True
    try:
        text = (message.text or "").strip()
        if pending["kind"] == "range":
            start, end = map(date.fromisoformat, text.split())
            if end < start:
                raise ValueError()
            tasks.filters(user, {"period": "custom", "start": start.isoformat(), "end": end.isoformat()})
            tasks.clear_input(user)
            await show(message, user)
        else:
            if not 1 <= len(text) <= 2000:
                raise ValueError("Укажите от 1 до 2000 символов.")
            value = pending["value"]
            await stage(message, user, value["resource"], "reject", text, value["version"])
            tasks.clear_input(user)
    except ValueError as exc:
        await message.answer(str(exc) if pending["kind"] == "reject" else
                             "Нужны две даты: ГГГГ-ММ-ДД ГГГГ-ММ-ДД; окончание не раньше начала.")
    except Exception as exc:
        logging.warning("Personal task input unavailable (%s)", type(exc).__name__)
        await message.answer("Не удалось проверить задачу или права. Откройте личный список заново.")
    return True
