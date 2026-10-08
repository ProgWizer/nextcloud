"""Telegram review screens: nothing is published without its owner's click."""

from __future__ import annotations

import logging
import os

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Message

import nextcloud_objects as nc
import workflow_store as store


router = Router(name="review")

FIELDS = {
    "task": {
        "title": "Название", "description": "Описание", "due_date": "Срок",
        "keywords": "Ключевые слова", "evidence_quote": "Цитата",
        "timecode": "Таймкод", "clarification": "Уточнение",
    },
    "wiki": {"title": "Заголовок", "body": "Текст статьи"},
    "event": {
        "title": "Название", "details": "Описание", "start": "Начало",
        "end": "Конец", "evidence_quote": "Цитата", "timecode": "Таймкод",
    },
}
SPECIAL_INPUTS = {
    "_create_board": "Название новой доски",
    "_create_stack": "Название новой колонки",
    "_assignee_custom": "Имя ответственного",
}
KIND_LABELS = {"task": "Задача Deck", "wiki": "Статья Wiki", "event": "Событие Calendar"}
STATUS_LABELS = {
    "pending": "Ожидает решения", "publishing": "Создание начато; проверьте Nextcloud",
    "done": "Создано", "rejected": "Отклонено",
    "attention": "Нужно проверить результат в Nextcloud",
}


def _button(label: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=label[:64], callback_data=data)


def _markup(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _short(value: object, limit: int = 900) -> str:
    text = str(value if value is not None else "не указано")
    return text if len(text) <= limit else text[:limit] + "…"


def _item_text(item: dict) -> str:
    payload = item["payload"]
    source_name = str(item["source_name"])
    source_label = "Письменное поручение" if source_name.startswith("Текстовая задача ") else source_name
    lines = [
        f"{KIND_LABELS[item['kind']]} · {STATUS_LABELS[item['status']]}",
        f"Источник: {source_label}",
        "",
    ]
    if item["kind"] == "task":
        lines += [
            f"Название: {_short(payload.get('title'), 250)}",
            f"Описание: {_short(payload.get('description'))}",
            f"Ключевые слова: {', '.join(payload.get('keywords') or []) or 'нет'}",
            f"Указанная доска: {_short(payload.get('board'))}",
            f"Указанный исполнитель: {_short(payload.get('assignee'))}",
            f"Указанный срок: {_short(payload.get('due_date'))}",
            f"Доска: {_short(payload.get('board_name') or payload.get('board_id') or 'не выбрана')}",
            f"Колонка: {_short(payload.get('stack_name') or payload.get('stack_id') or 'не выбрана')}",
            f"Ответственный: {_short(payload.get('assignee_uid') or payload.get('assignee_custom') or 'не назначен')}",
            f"Уточнить: {_short(payload.get('clarification'))}",
        ]
    elif item["kind"] == "wiki":
        lines += [
            f"Заголовок: {_short(payload.get('title'), 250)}",
            f"Текст: {_short(payload.get('body'), 1700)}",
            f"Раздел Wiki: {_short(payload.get('collective_name'))}",
        ]
    else:
        lines += [
            f"Название: {_short(payload.get('title'), 250)}",
            f"Начало: {_short(payload.get('start'))}",
            f"Конец: {_short(payload.get('end'))}",
            f"Описание: {_short(payload.get('details'))}",
            f"Календарь: {_short(payload.get('calendar_name'))}",
        ]
    if item["kind"] in {"task", "event"}:
        lines += [
            f"Основание: «{_short(payload.get('evidence_quote'))}» ({_short(payload.get('timecode'))})",
            "Цитата совпадает с расшифровкой." if store.citation_valid(item)
            else "⚠️ Цитата и таймкод не совпадают с проверенной расшифровкой. Исправьте перед созданием.",
        ]
    if item["resource_url"]:
        lines.append(f"Ссылка: {item['resource_url']}")
    if item["error_hint"]:
        lines.append(f"Проверка: {item['error_hint']}")
    return "\n".join(lines)[:3900]


def _item_buttons(item: dict) -> InlineKeyboardMarkup | None:
    if item["status"] != "pending":
        return None
    item_id = item["id"]
    rows: list[list[InlineKeyboardButton]] = []
    if item["kind"] == "task":
        rows.append([_button("Выбрать доску и колонку", f"r:boards:{item_id}")])
        if item["payload"].get("board_id"):
            rows.append([_button("Создать колонку на этой доске", f"r:newstack:{item_id}")])
        rows.append([_button("Выбрать исполнителя", f"r:users:{item_id}")])
    elif item["kind"] == "wiki":
        rows.append([_button("Выбрать раздел Wiki", f"r:collectives:{item_id}")])
    else:
        rows.append([_button("Выбрать календарь", f"r:calendars:{item_id}")])
    rows.append([_button("Изменить текст или дату", f"r:edit:{item_id}")])
    rows.append([
        _button("Создать в Nextcloud", f"r:publish:{item_id}"),
        _button("Отклонить", f"r:reject:{item_id}"),
    ])
    return _markup(rows)


async def send_review_intro(message: Message, draft_id: str, user_id: int,
                            mode: str | None = None) -> None:
    items = store.list_items(draft_id, user_id)
    if not items:
        await message.answer("Обработка завершена. Явных задач, статьи или встреч для подтверждения не найдено.")
        return
    source_name = items[0]["source_name"]
    is_task = mode == "task" or (mode is None and source_name.startswith("Текстовая задача "))
    if is_task:
        intro = "Черновик задачи готов. Проверьте карточку, выберите доску и отдельно подтвердите создание."
    else:
        intro = (
            f"Материалы встречи готовы: {len(items)} предложений. Откройте каждый пункт, при необходимости исправьте "
            "и отдельно подтвердите создание."
        )
    await message.answer(intro + " Список доступен через /drafts.")
    for start in range(0, len(items), 15):
        chunk = items[start:start + 15]
        rows = [[_button(
            f"{KIND_LABELS[item['kind']]}: {_short(item['payload'].get('title'), 38)}",
            f"r:item:{item['id']}",
        )] for item in chunk]
        await message.answer("Выберите предложение:", reply_markup=_markup(rows))


def _owned(query: CallbackQuery, item_id: str) -> dict | None:
    return store.get_item(item_id, query.from_user.id) if query.from_user and _authorized(query.from_user.id) else None


def _authorized(user_id: int) -> bool:
    return str(user_id) in {value.strip() for value in os.getenv("ALLOWED_TELEGRAM_USER_IDS", "").split(",")}


async def _show(query: CallbackQuery, item_id: str) -> None:
    item = _owned(query, item_id)
    if not item or not query.message:
        await query.answer("Предложение недоступно", show_alert=True)
        return
    await query.answer()
    await query.message.answer(_item_text(item), reply_markup=_item_buttons(item))


@router.message(Command("drafts"))
async def drafts_command(message: Message) -> None:
    if not message.from_user or not _authorized(message.from_user.id):
        await message.answer("Доступ к черновикам не настроен для вашего Telegram ID.")
        return
    drafts = store.recent_drafts(message.from_user.id)
    if not drafts:
        await message.answer("Черновиков на подтверждение пока нет.")
        return
    rows = [[_button(
        f"{_short(row['source_name'], 35)} · ожидают {row['pending_count'] or 0}",
        f"r:list:{row['id']}",
    )] for row in drafts]
    await message.answer("Последние черновики:", reply_markup=_markup(rows))


@router.message(Command("cancel"))
async def cancel_command(message: Message) -> None:
    if message.from_user:
        store.clear_edit_request(message.from_user.id)
    await message.answer("Редактирование отменено. Черновик сохранён; открыть его можно через /drafts.")


@router.callback_query(F.data.startswith("r:list:"))
async def list_callback(query: CallbackQuery) -> None:
    if not query.from_user or not _authorized(query.from_user.id) or not query.message:
        return
    await query.answer()
    await send_review_intro(query.message, query.data.split(":", 2)[2], query.from_user.id)


@router.callback_query(F.data.startswith("r:item:"))
async def item_callback(query: CallbackQuery) -> None:
    await _show(query, query.data.split(":", 2)[2])


@router.callback_query(F.data.startswith("r:edit:"))
async def edit_callback(query: CallbackQuery) -> None:
    item_id = query.data.split(":", 2)[2]
    item = _owned(query, item_id)
    if not item or item["status"] != "pending" or not query.message:
        await query.answer("Это предложение нельзя редактировать", show_alert=True)
        return
    await query.answer()
    rows = [[_button(label, f"r:field:{item_id}:{field}")]
            for field, label in FIELDS[item["kind"]].items()]
    await query.message.answer("Что изменить?", reply_markup=_markup(rows))


@router.callback_query(F.data.startswith("r:field:"))
async def field_callback(query: CallbackQuery) -> None:
    _, _, item_id, field = query.data.split(":", 3)
    item = _owned(query, item_id)
    if not item or item["status"] != "pending" or field not in FIELDS[item["kind"]] or not query.message:
        await query.answer("Поле недоступно", show_alert=True)
        return
    store.set_edit_request(query.from_user.id, item_id, field)
    await query.answer()
    hint = ""
    if field in {"start", "end"}:
        hint = " Формат: 2026-10-15T14:00+03:00."
    elif field == "due_date":
        hint = " Формат: 2026-10-15 или 2026-10-15T18:00+03:00; '-' убирает срок."
    elif field == "keywords":
        hint = " Укажите слова через запятую; '-' очищает список."
    await query.message.answer(
        f"Пришлите новое значение поля «{FIELDS[item['kind']][field]}» одним сообщением.{hint} /cancel — отмена.",
        reply_markup=ForceReply(selective=True),
    )


@router.message(F.text)
async def edited_text_handler(message: Message) -> None:
    if not message.from_user or not _authorized(message.from_user.id) or (message.text or "").startswith("/"):
        return
    request = store.get_edit_request(message.from_user.id)
    if not request:
        return
    item = store.get_item(request["item_id"], message.from_user.id)
    if not item or item["status"] != "pending":
        store.clear_edit_request(message.from_user.id)
        await message.answer("Это предложение уже недоступно для изменения.")
        return
    value = (message.text or "").strip()
    if not value or len(value) > (12_000 if request["field"] in {"body", "description"} else 1_000):
        await message.answer("Значение пустое или слишком длинное. Пришлите более короткий текст.")
        return
    if request["field"] in SPECIAL_INPUTS:
        if len(value) > 100:
            await message.answer("Название слишком длинное. Используйте не более 100 символов.")
            return
        try:
            if request["field"] == "_create_board":
                board = await nc.create_board(value)
                stack = await nc.create_stack(int(board["id"]), "Входящие")
                changes = {
                    "board_id": int(board["id"]), "board_name": str(board.get("title") or value),
                    "stack_id": int(stack["id"]), "stack_name": str(stack.get("title") or "Входящие"),
                    "assignee_uid": None, "assignee_custom": None,
                    "assignee_resolved": not bool(item["payload"].get("assignee")),
                }
                notice = "Доска создана. Колонка «Входящие» создана и выбрана для карточки."
            elif request["field"] == "_create_stack":
                board_id = item["payload"].get("board_id")
                if not board_id:
                    await message.answer("Сначала выберите доску.")
                    return
                stack = await nc.create_stack(int(board_id), value)
                changes = {"stack_id": int(stack["id"]), "stack_name": str(stack.get("title") or value)}
                notice = "Колонка создана и выбрана для карточки."
            else:
                changes = {
                    "assignee_uid": None, "assignee_custom": value,
                    "assignee_resolved": True,
                }
                notice = "Ответственный записан в описание карточки."
            if not store.change_payload(item["id"], message.from_user.id, changes):
                raise RuntimeError("Черновик больше недоступен")
        except (ValueError, nc.NextcloudError) as exc:
            await message.answer(str(exc))
            return
        except Exception:
            logging.exception("Could not apply special review input")
            await message.answer("Не удалось сохранить изменение. Откройте черновик и попробуйте ещё раз.")
            return
        store.clear_edit_request(message.from_user.id)
        changed = store.get_item(item["id"], message.from_user.id)
        await message.answer(notice)
        await message.answer(_item_text(changed), reply_markup=_item_buttons(changed))
        return
    if request["field"] == "due_date":
        if value == "-":
            value = None
        else:
            try:
                nc.normalise_due_date(value)
            except (ValueError, TypeError):
                await message.answer("Укажите полный срок: 2026-10-15 или 2026-10-15T18:00+03:00.")
                return
    if request["field"] == "keywords":
        value = [] if value == "-" else [part.strip() for part in value.split(",") if part.strip()]
        if len(value) > 8 or any(len(part) > 40 for part in value):
            await message.answer("Укажите до 8 слов через запятую, каждое до 40 символов; '-' очищает список.")
            return
    if request["field"] in {"start", "end"}:
        try:
            nc.parse_event_time(value)
        except (ValueError, TypeError):
            await message.answer("Укажите дату, время и часовой пояс, например 2026-10-15T14:00+03:00.")
            return
    if not store.change_payload(item["id"], message.from_user.id, {request["field"]: value}):
        await message.answer("Не удалось сохранить изменение; откройте /drafts.")
        return
    store.clear_edit_request(message.from_user.id)
    changed = store.get_item(item["id"], message.from_user.id)
    await message.answer("Изменение сохранено. Проверьте предложение ещё раз.")
    await message.answer(_item_text(changed), reply_markup=_item_buttons(changed))


async def _choices(query: CallbackQuery, item_id: str, mode: str) -> None:
    item = _owned(query, item_id)
    if not item or item["status"] != "pending" or not query.message:
        await query.answer("Предложение недоступно", show_alert=True)
        return
    await query.answer()
    try:
        if mode == "boards":
            choices = await nc.list_boards()
            rows = [[_button(f"{board['title']} (ID {board['id']})", f"r:board:{item_id}:{board['id']}")]
                    for board in choices[:30]]
            rows.append([_button("➕ Создать новую доску", f"r:newboard:{item_id}")])
            empty = "Создайте первую доску."
            title = "Выберите доску Deck:"
        elif mode == "users":
            board_id = item["payload"].get("board_id")
            if not board_id:
                await query.message.answer("Сначала выберите доску.")
                return
            choices = await nc.list_board_users(int(board_id))
            rows = [[_button(f"{user.get('displayname') or user['uid']} ({user['uid']})", f"r:user:{item_id}:{index}")]
                    for index, user in enumerate(choices[:25])]
            rows.append([_button("Создать без исполнителя", f"r:user:{item_id}:none")])
            rows.append([_button("Другой человек", f"r:usercustom:{item_id}")])
            empty = ""
            title = "Выберите аккаунт исполнителя. Имя из речи не связывается с аккаунтом автоматически:"
        elif mode == "collectives":
            choices = await nc.list_collectives()
            rows = [[_button(str(entry.get("name") or entry["id"]), f"r:collective:{item_id}:{entry['id']}")]
                    for entry in choices[:30]]
            empty = "У пользователя meetingbot нет доступного раздела Collectives. Создайте раздел и добавьте бота в его участников с правом редактирования."
            title = "Выберите раздел Wiki:"
        else:
            choices = await nc.list_calendars()
            rows = [[_button(entry["name"], f"r:calendar:{item_id}:{index}")]
                    for index, entry in enumerate(choices[:30])]
            empty = "У пользователя meetingbot нет доступного календаря с событиями. Создайте календарь или предоставьте доступ."
            title = "Выберите календарь:"
        await query.message.answer(title if rows else empty, reply_markup=_markup(rows) if rows else None)
    except Exception:
        logging.exception("Could not list Nextcloud destinations")
        await query.message.answer("Не удалось получить список из Nextcloud. Проверьте доступ бота и попробуйте позже.")


@router.callback_query(F.data.startswith("r:boards:"))
async def boards_callback(query: CallbackQuery) -> None:
    await _choices(query, query.data.split(":", 2)[2], "boards")


@router.callback_query(F.data.startswith("r:users:"))
async def users_callback(query: CallbackQuery) -> None:
    await _choices(query, query.data.split(":", 2)[2], "users")


@router.callback_query(F.data.startswith("r:collectives:"))
async def collectives_callback(query: CallbackQuery) -> None:
    await _choices(query, query.data.split(":", 2)[2], "collectives")


@router.callback_query(F.data.startswith("r:calendars:"))
async def calendars_callback(query: CallbackQuery) -> None:
    await _choices(query, query.data.split(":", 2)[2], "calendars")


async def _request_special_input(query: CallbackQuery, item_id: str, field: str, prompt: str) -> None:
    item = _owned(query, item_id)
    if not item or item["kind"] != "task" or item["status"] != "pending" or not query.message:
        await query.answer("Предложение недоступно", show_alert=True)
        return
    store.set_edit_request(query.from_user.id, item_id, field)
    await query.answer()
    await query.message.answer(prompt + " /cancel — отмена.", reply_markup=ForceReply(selective=True))


@router.callback_query(F.data.startswith("r:newboard:"))
async def new_board_callback(query: CallbackQuery) -> None:
    await _request_special_input(
        query, query.data.split(":", 2)[2], "_create_board",
        "Напишите название новой доски. Я также создам в ней колонку «Входящие».",
    )


@router.callback_query(F.data.startswith("r:newstack:"))
async def new_stack_callback(query: CallbackQuery) -> None:
    await _request_special_input(
        query, query.data.split(":", 2)[2], "_create_stack",
        "Напишите название новой колонки на выбранной доске.",
    )


@router.callback_query(F.data.startswith("r:usercustom:"))
async def custom_user_callback(query: CallbackQuery) -> None:
    await _request_special_input(
        query, query.data.split(":", 2)[2], "_assignee_custom",
        "Напишите имя ответственного. Оно будет добавлено в описание карточки.",
    )


@router.callback_query(F.data.startswith("r:board:"))
async def board_callback(query: CallbackQuery) -> None:
    _, _, item_id, board_id = query.data.split(":", 3)
    item = _owned(query, item_id)
    if not item or item["kind"] != "task" or item["status"] != "pending" or not query.message:
        await query.answer("Предложение недоступно", show_alert=True)
        return
    await query.answer()
    try:
        boards = await nc.list_boards()
        if not any(int(board["id"]) == int(board_id) for board in boards):
            raise nc.NextcloudError("Доска больше не доступна")
        stacks = await nc.list_stacks(int(board_id))
        if not stacks:
            await query.message.answer("В этой доске нет колонок. Создайте колонку в Deck и повторите выбор.")
            return
        selected_board = next(board for board in boards if int(board["id"]) == int(board_id))
        store.change_payload(item_id, query.from_user.id, {
            "board_id": int(board_id), "stack_id": None,
            "board_name": str(selected_board.get("title") or board_id), "stack_name": None,
            "assignee_uid": None, "assignee_custom": None,
            "assignee_resolved": not bool(item["payload"].get("assignee")),
        })
        rows = [[_button(str(stack["title"]), f"r:stack:{item_id}:{stack['id']}")]
                for stack in stacks[:30]]
        rows.append([_button("➕ Создать новую колонку", f"r:newstack:{item_id}")])
        await query.message.answer("Доска выбрана. В какую колонку положить карточку?", reply_markup=_markup(rows))
    except Exception:
        logging.exception("Could not choose Deck board")
        await query.message.answer("Не удалось получить колонки этой доски. Проверьте доступ бота.")


@router.callback_query(F.data.startswith("r:stack:"))
async def stack_callback(query: CallbackQuery) -> None:
    _, _, item_id, stack_id = query.data.split(":", 3)
    item = _owned(query, item_id)
    if not item or item["kind"] != "task" or item["status"] != "pending" or not query.message:
        await query.answer("Предложение недоступно", show_alert=True)
        return
    await query.answer()
    board_id = item["payload"].get("board_id")
    if not board_id:
        await query.message.answer("Сначала выберите доску.")
        return
    try:
        stacks = await nc.list_stacks(int(board_id))
        if not any(int(stack["id"]) == int(stack_id) for stack in stacks):
            raise nc.NextcloudError("Колонка больше не доступна")
        selected_stack = next(stack for stack in stacks if int(stack["id"]) == int(stack_id))
        store.change_payload(item_id, query.from_user.id, {
            "stack_id": int(stack_id), "stack_name": str(selected_stack.get("title") or stack_id),
        })
        await query.message.answer("Колонка выбрана. Проверьте карточку и исполнителя.")
        await query.message.answer(_item_text(store.get_item(item_id, query.from_user.id)),
                                   reply_markup=_item_buttons(store.get_item(item_id, query.from_user.id)))
    except Exception:
        logging.exception("Could not choose Deck stack")
        await query.message.answer("Не удалось выбрать колонку. Проверьте доступ бота.")


@router.callback_query(F.data.startswith("r:user:"))
async def user_callback(query: CallbackQuery) -> None:
    _, _, item_id, index = query.data.split(":", 3)
    item = _owned(query, item_id)
    if not item or item["kind"] != "task" or item["status"] != "pending" or not query.message:
        await query.answer("Предложение недоступно", show_alert=True)
        return
    await query.answer()
    if index == "none":
        uid = None
    else:
        try:
            users = await nc.list_board_users(int(item["payload"]["board_id"]))
            uid = users[int(index)]["uid"]
        except (ValueError, IndexError, KeyError, TypeError, nc.NextcloudError):
            await query.message.answer("Список участников изменился; откройте выбор заново.")
            return
    store.change_payload(item_id, query.from_user.id, {
        "assignee_uid": uid, "assignee_custom": None, "assignee_resolved": True,
    })
    await query.message.answer("Исполнитель выбран." if uid else "Подтверждено создание без исполнителя.")
    changed = store.get_item(item_id, query.from_user.id)
    await query.message.answer(_item_text(changed), reply_markup=_item_buttons(changed))


@router.callback_query(F.data.startswith("r:collective:"))
async def collective_callback(query: CallbackQuery) -> None:
    _, _, item_id, collective_id = query.data.split(":", 3)
    item = _owned(query, item_id)
    if not item or item["kind"] != "wiki" or item["status"] != "pending" or not query.message:
        await query.answer("Предложение недоступно", show_alert=True)
        return
    await query.answer()
    try:
        collectives = await nc.list_collectives()
        selected = next(c for c in collectives if int(c["id"]) == int(collective_id))
        store.change_payload(item_id, query.from_user.id, {
            "collective_id": int(selected["id"]), "collective_name": selected["name"],
        })
        changed = store.get_item(item_id, query.from_user.id)
        await query.message.answer(_item_text(changed), reply_markup=_item_buttons(changed))
    except (StopIteration, ValueError, KeyError, nc.NextcloudError):
        await query.message.answer("Раздел больше не доступен. Откройте выбор заново.")


@router.callback_query(F.data.startswith("r:calendar:"))
async def calendar_callback(query: CallbackQuery) -> None:
    _, _, item_id, index = query.data.split(":", 3)
    item = _owned(query, item_id)
    if not item or item["kind"] != "event" or item["status"] != "pending" or not query.message:
        await query.answer("Предложение недоступно", show_alert=True)
        return
    await query.answer()
    try:
        calendars = await nc.list_calendars()
        selected = calendars[int(index)]
        store.change_payload(item_id, query.from_user.id, {
            "calendar_url": selected["url_path"], "calendar_name": selected["name"],
        })
        changed = store.get_item(item_id, query.from_user.id)
        await query.message.answer(_item_text(changed), reply_markup=_item_buttons(changed))
    except (ValueError, IndexError, nc.NextcloudError):
        await query.message.answer("Календарь больше не доступен. Откройте выбор заново.")


async def _preflight(item: dict) -> str | None:
    payload = item["payload"]
    if item["kind"] in {"task", "event"} and not store.citation_valid(item):
        return "Цитата и таймкод не совпадают с проверенной расшифровкой. Исправьте их или отклоните предложение."
    if not str(payload.get("title") or "").strip():
        return "Добавьте название."
    if item["kind"] == "task":
        if not payload.get("board_id") or not payload.get("stack_id"):
            return "Выберите доску и колонку."
        if not payload.get("assignee_resolved"):
            return "Выберите аккаунт исполнителя или явно подтвердите создание без назначения."
        try:
            nc.normalise_due_date(payload.get("due_date"))
        except (ValueError, TypeError):
            return "Исправьте срок в формате 2026-10-15 или уберите его через поле «Срок»."
        boards = await nc.list_boards()
        if not any(int(b["id"]) == int(payload["board_id"]) for b in boards):
            return "Выбранная доска недоступна боту."
        stacks = await nc.list_stacks(int(payload["board_id"]))
        if not any(int(s["id"]) == int(payload["stack_id"]) for s in stacks):
            return "Выбранная колонка недоступна боту."
        if payload.get("assignee_uid"):
            users = await nc.list_board_users(int(payload["board_id"]))
            if not any(u["uid"] == payload["assignee_uid"] for u in users):
                return "Исполнитель больше не состоит в доске. Выберите его заново."
    elif item["kind"] == "wiki":
        if not payload.get("collective_id"):
            return "Выберите раздел Wiki."
        if not str(payload.get("body") or "").strip():
            return "Добавьте текст статьи."
        collectives = await nc.list_collectives()
        if not any(int(c["id"]) == int(payload["collective_id"]) for c in collectives):
            return "Выбранный раздел Wiki недоступен боту."
    else:
        if not payload.get("calendar_url"):
            return "Выберите календарь."
        try:
            start = nc.parse_event_time(payload.get("start") or "")
            end = nc.parse_event_time(payload.get("end") or "")
            if end <= start:
                return "Конец встречи должен быть позже начала."
        except (ValueError, TypeError):
            return "Укажите начало и конец с датой, временем и часовым поясом."
        calendars = await nc.list_calendars()
        if not any(c["url_path"] == payload["calendar_url"] for c in calendars):
            return "Выбранный календарь недоступен боту."
    return None


@router.callback_query(F.data.startswith("r:publish:"))
async def publish_callback(query: CallbackQuery) -> None:
    item_id = query.data.split(":", 2)[2]
    item = _owned(query, item_id)
    if not item or not query.message:
        await query.answer("Предложение недоступно", show_alert=True)
        return
    if item["status"] != "pending":
        await query.answer("Публикация уже выполнялась; повтор не разрешён", show_alert=True)
        return
    await query.answer()
    try:
        problem = await _preflight(item)
    except Exception:
        logging.exception("Nextcloud preflight failed")
        await query.message.answer("Не удалось проверить права и место назначения в Nextcloud. Черновик сохранён; попробуйте позже.")
        return
    if problem:
        await query.message.answer(problem)
        return
    if not store.claim_publish(item_id, query.from_user.id):
        await query.message.answer("Это предложение уже обрабатывается или было рассмотрено.")
        return
    await query.message.answer("Подтверждение принято. Создаю объект в Nextcloud…")
    try:
        if item["kind"] == "task":
            link = await nc.create_card(item)
        elif item["kind"] == "wiki":
            link = await nc.create_collective_page(item)
        else:
            link = await nc.create_event(item)
        store.complete_publish(item_id, link)
        await query.message.answer(f"Создано: {link}")
    except nc.PartialPublishError as exc:
        store.mark_attention(item_id, str(exc), exc.resource_url)
        await query.message.answer(f"{exc} Ссылка: {exc.resource_url}. Повторное создание заблокировано.")
    except Exception:
        logging.exception("Confirmed Nextcloud publication failed; item blocked against duplicate creation")
        store.mark_attention(item_id, "Результат запроса не определён. Проверьте целевое место вручную.")
        await query.message.answer(
            "Не удалось подтвердить результат создания. Проверьте доску/вики/календарь вручную; повторное создание заблокировано, чтобы не получить дубль."
        )


@router.callback_query(F.data.startswith("r:reject:"))
async def reject_callback(query: CallbackQuery) -> None:
    item_id = query.data.split(":", 2)[2]
    item = _owned(query, item_id)
    if not item or not query.message:
        await query.answer("Предложение недоступно", show_alert=True)
        return
    if not store.reject_item(item_id, query.from_user.id):
        await query.answer("Предложение уже рассмотрено", show_alert=True)
        return
    await query.answer("Отклонено")
    await query.message.answer("Предложение отклонено. Другие пункты черновика доступны через /drafts.")
