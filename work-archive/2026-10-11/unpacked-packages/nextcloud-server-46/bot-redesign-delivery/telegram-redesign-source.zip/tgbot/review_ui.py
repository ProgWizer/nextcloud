"""Telegram review screens: nothing is published without its owner's click."""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Message

import nextcloud_objects as nc
import workflow_store as store
from material_ui import MATERIALS, HOME, button, markup


router = Router(name="review")

FIELDS = {
    "task": {
        "title": "Название", "description": "Описание", "due_date": "Срок", "tags": "Теги",
        "evidence_quote": "Цитата", "timecode": "Таймкод", "clarification": "Уточнение",
    },
    "wiki": {"title": "Заголовок", "body": "Текст статьи"},
    "event": {
        "title": "Название", "details": "Описание", "start": "Начало",
        "end": "Конец", "evidence_quote": "Цитата", "timecode": "Таймкод",
    },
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
    lines = [
        f"{KIND_LABELS[item['kind']]} · {STATUS_LABELS[item['status']]}",
        f"Источник: {item['source_name']}",
        "",
    ]
    if item["kind"] == "task":
        lines += [
            f"Название: {_short(payload.get('title'), 250)}",
            f"Описание: {_short(payload.get('description'))}",
            f"Доска: {_short(payload.get('board_title') or payload.get('board') or 'Выбрать')}",
            f"Колонка: {_short(payload.get('stack_title') or 'Выбрать')}",
            f"Исполнитель: {_short(payload.get('assignee_name') or (payload.get('assignee') if not payload.get('assignee_resolved') else None) or 'Не назначен')}",
            f"Срок: {_display_date(payload.get('due_date'))}",
            f"Теги: {', '.join(payload.get('tags') or []) or 'Не указаны'}",
            "Пометка: создано ИИ",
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
        timecode = payload.get('timecode')
        lines += [
            f"Основание: «{_short(payload.get('evidence_quote'))}»" + (f" ({timecode})" if timecode else ''),
            "Основание проверено." if store.citation_valid(item)
            else "⚠️ Основание не совпадает с исходным текстом. Исправьте перед созданием.",
        ]
    if item["resource_url"]:
        lines.append(f"Ссылка: {item['resource_url']}")
    if item["error_hint"]:
        lines.append(f"Проверка: {item['error_hint']}")
    return "\n".join(lines)[:3900]


def _display_date(value) -> str:
    if not value:
        return 'Не указан'
    try:
        parsed = datetime.fromisoformat(str(value).replace('Z','+00:00'))
        if len(str(value)) == 10:
            zone = os.getenv('MEETING_TIMEZONE', 'Europe/Moscow')
            return parsed.strftime('%d.%m.%Y') + (' · Москва' if zone == 'Europe/Moscow' else f' · {zone}')
        return parsed.strftime('%d.%m.%Y %H:%M %z')
    except ValueError:
        return str(value)


def _item_buttons(item: dict) -> InlineKeyboardMarkup | None:
    if item["status"] != "pending":
        rows = []
        if item.get('resource_url'):
            rows.append([InlineKeyboardButton(text='Открыть результат',url=item['resource_url'])])
        rows.append([button(MATERIALS,'m:history:0'),button(HOME,'m:home')])
        return _markup(rows)
    item_id = item["id"]
    rows: list[list[InlineKeyboardButton]] = []
    if item["kind"] == "task":
        rows.append([_button("Выбрать доску и колонку", f"r:boards:{item_id}")])
        rows.append([_button("Выбрать исполнителя", f"r:users:{item_id}")])
    elif item["kind"] == "wiki":
        rows.append([_button("Выбрать раздел Wiki", f"r:collectives:{item_id}")])
    else:
        rows.append([_button("Выбрать календарь", f"r:calendars:{item_id}")])
    rows.append([_button("Изменить текст или дату", f"r:edit:{item_id}")])
    if item['kind'] == 'task':
        rows.append([_button('Срок',f'r:dates:{item_id}')])
    rows.append([
        _button("Создать в Nextcloud", f"r:publish:{item_id}"),
        _button("Отклонить", f"r:reject:{item_id}"),
    ])
    rows.append([button(MATERIALS,'m:history:0'),button(HOME,'m:home')])
    return _markup(rows)


async def send_review_intro(message: Message, draft_id: str, user_id: int) -> None:
    items = store.list_items(draft_id, user_id)
    if not items:
        await message.answer("GPT-черновик сохранён. Явных задач, статьи или встреч для подтверждения нет.")
        return
    if len(items) == 1:
        await message.answer(_item_text(items[0]),reply_markup=_item_buttons(items[0]),parse_mode=None)
        return
    await message.answer(
        f"Предложения сохранены: {len(items)}. Проверьте текст, выберите место и подтвердите нужные пункты. "
        "Вернуться можно через «Мои материалы»."
    )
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


@router.callback_query(F.data.startswith('r:dates:'))
async def dates_callback(query: CallbackQuery) -> None:
    item_id = query.data.split(':',2)[2]
    item = _owned(query,item_id)
    if not item or item['kind']!='task' or item['status']!='pending' or not query.message:
        await query.answer('Поле недоступно.',show_alert=True)
        return
    await query.answer()
    today = datetime.now(ZoneInfo(os.getenv('MEETING_TIMEZONE','Europe/Moscow'))).date()
    rows = [[_button('Сегодня',f'r:date:{item_id}:{today.isoformat()}'),
             _button('Завтра',f'r:date:{item_id}:{(today+timedelta(days=1)).isoformat()}')],
            [_button('Без срока',f'r:date:{item_id}:none'),_button('Другая дата',f'r:field:{item_id}:due_date')],
            [_button('Назад',f'r:item:{item_id}')]]
    await query.message.answer('Выберите срок. В карточке будет показана полная дата.',reply_markup=_markup(rows))


@router.callback_query(F.data.startswith('r:date:'))
async def date_callback(query: CallbackQuery) -> None:
    _,_,item_id,value = query.data.split(':',3)
    item = _owned(query,item_id)
    if not item or item['kind']!='task' or item['status']!='pending' or not query.message:
        await query.answer('Поле недоступно.',show_alert=True)
        return
    try:
        due = None if value=='none' else nc.normalise_due_date(value)[:10]
    except (TypeError,ValueError):
        await query.answer('Дата недоступна.',show_alert=True)
        return
    store.change_payload(item_id,query.from_user.id,{'due_date':due,'due_date_origin':'user'})
    store.clear_edit_request(query.from_user.id)
    await query.answer('Срок сохранён.')
    changed = store.get_item(item_id,query.from_user.id)
    await query.message.answer(_item_text(changed),reply_markup=_item_buttons(changed))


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
        hint = " Например: 15.10.2026 или 2026-10-15; '-' убирает срок."
    elif field == 'tags':
        hint = " Теги через запятую; '-' убирает теги."
    await query.message.answer(
        f"Изменение поля «{FIELDS[item['kind']][field]}»\nПришлите новое значение одним сообщением.{hint} Затем нажмите «Сохранить». /cancel — отмена.",
        reply_markup=ForceReply(selective=True),
    )
    await query.message.answer('Вернуться без изменений:', reply_markup=_markup([
        [_button('Отменить', f'r:cancel:{item_id}')],
    ]))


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
    limit = 255 if request['field'] == 'title' else (12_000 if request['field'] in {'body', 'description'} else 1_000)
    if not value or len(value) > limit:
        await message.answer("Значение пустое или слишком длинное. Пришлите более короткий текст.")
        return
    if request["field"] == "due_date":
        if value == "-":
            value = None
        else:
            try:
                if len(value)==10 and value[2]=='.' and value[5]=='.':
                    value = datetime.strptime(value,'%d.%m.%Y').date().isoformat()
                nc.normalise_due_date(value)
            except (ValueError, TypeError):
                await message.answer("Укажите день, месяц и год: например, 15.10.2026.")
                return
    if request["field"] in {"start", "end"}:
        try:
            nc.parse_event_time(value)
        except (ValueError, TypeError):
            await message.answer("Укажите дату, время и часовой пояс, например 2026-10-15T14:00+03:00.")
            return
    if request['field'] == 'tags':
        value = [] if value == '-' else list(dict.fromkeys(tag.strip().lstrip('#') for tag in value.split(',') if tag.strip().lstrip('#')))
        if len(value) > 10 or any(len(tag) > 40 for tag in value):
            await message.answer('Укажите до 10 тегов длиной до 40 символов каждый.')
            return
    token = store.stage_edit_value(message.from_user.id, item['id'], value)
    if not token:
        await message.answer('Ввод истёк. Откройте карточку и начните изменение заново.')
        return
    preview = dict(item)
    preview['payload'] = {**item['payload'], request['field']: value}
    await message.answer('Предварительный просмотр. Изменение ещё не сохранено.\n\n' + _item_text(preview),
        reply_markup=_markup([
            [_button('Сохранить', f'r:save:{item["id"]}:{token}')],
            [_button('Изменить', f'r:field:{item["id"]}:{request["field"]}'), _button('Отменить', f'r:cancel:{item["id"]}')],
        ]), parse_mode=None)


@router.callback_query(F.data.startswith('r:save:'))
async def save_edit_callback(query: CallbackQuery) -> None:
    parts = query.data.split(':')
    if len(parts) != 4 or not _owned(query, parts[2]) or not query.message:
        await query.answer('Правка недоступна.', show_alert=True)
        return
    if not store.commit_edit(query.from_user.id, parts[2], parts[3]):
        await query.answer('Предпросмотр устарел или правка уже сохранена.', show_alert=True)
        return
    await query.answer('Изменение сохранено.')
    changed = store.get_item(parts[2], query.from_user.id)
    await query.message.answer(_item_text(changed), reply_markup=_item_buttons(changed), parse_mode=None)


@router.callback_query(F.data.startswith('r:cancel:'))
async def cancel_edit_callback(query: CallbackQuery) -> None:
    item_id = query.data.split(':', 2)[2]
    item = _owned(query, item_id)
    if not item or not query.message:
        await query.answer('Правка недоступна.', show_alert=True)
        return
    request = store.get_edit_request(query.from_user.id)
    if request and request['item_id'] == item_id:
        store.clear_edit_request(query.from_user.id)
    await query.answer('Ввод отменён.')
    await query.message.answer(_item_text(item), reply_markup=_item_buttons(item), parse_mode=None)


async def _choices(query: CallbackQuery, item_id: str, mode: str) -> None:
    item = _owned(query, item_id)
    if not item or item["status"] != "pending" or not query.message:
        await query.answer("Предложение недоступно", show_alert=True)
        return
    await query.answer()
    try:
        if mode == "boards":
            choices = await nc.list_boards()
            rows = [[_button(str(board['title']), f"r:board:{item_id}:{board['id']}")]
                    for board in choices[:30]]
            empty = "Боту пока не открыта ни одна доска с правом редактирования. Поделитесь нужной доской с пользователем meetingbot."
            title = "Выберите доску Deck:"
        elif mode == "users":
            board_id = item["payload"].get("board_id")
            if not board_id:
                await query.message.answer("Сначала выберите доску.")
                return
            choices = await nc.list_board_users(int(board_id))
            rows = [[_button(str(user.get('displayname') or user['uid']), f"r:user:{item_id}:{index}")]
                    for index, user in enumerate(choices[:25])]
            rows.append([_button("Создать без исполнителя", f"r:user:{item_id}:none")])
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
        selected_board = next((board for board in boards if int(board['id']) == int(board_id)),None)
        if not selected_board:
            raise nc.NextcloudError("Доска больше не доступна")
        stacks = await nc.list_stacks(int(board_id))
        if not stacks:
            await query.message.answer("В этой доске нет колонок. Создайте колонку в Deck и повторите выбор.")
            return
        store.change_payload(item_id, query.from_user.id, {
            "board_id": int(board_id), "stack_id": None,
            "board_title": selected_board['title'], "stack_title": None, "assignee_name": None,
            "assignee_uid": None, "assignee_resolved": not bool(item["payload"].get("assignee")),
        })
        rows = [[_button(str(stack["title"]), f"r:stack:{item_id}:{stack['id']}")]
                for stack in stacks[:30]]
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
        selected_stack = next((stack for stack in stacks if int(stack['id']) == int(stack_id)),None)
        if not selected_stack:
            raise nc.NextcloudError("Колонка больше не доступна")
        store.change_payload(item_id, query.from_user.id, {"stack_id": int(stack_id),'stack_title':selected_stack['title']})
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
        name = None
    else:
        try:
            users = await nc.list_board_users(int(item["payload"]["board_id"]))
            uid = users[int(index)]["uid"]
            name = users[int(index)].get('displayname') or uid
        except (ValueError, IndexError, KeyError, TypeError, nc.NextcloudError):
            await query.message.answer("Список участников изменился; откройте выбор заново.")
            return
    store.change_payload(item_id, query.from_user.id, {"assignee_uid": uid, "assignee_name":name, "assignee_resolved": True})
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
        return "Основание не совпадает с исходным текстом. Исправьте его или отклоните предложение."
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
        if item['status'] == 'done':
            await query.answer('Уже создано.')
            await query.message.answer(_item_text(item), reply_markup=_item_buttons(item), parse_mode=None)
            return
        await query.answer("Публикация уже выполнялась; повтор не разрешён", show_alert=True)
        return
    request = store.get_edit_request(query.from_user.id)
    if request and request['item_id'] == item_id:
        await query.answer('Сначала сохраните правку или отмените ввод.', show_alert=True)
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
    if not store.claim_publish(item_id, query.from_user.id, expected_payload=item['payload']):
        await query.message.answer('Карточка изменилась или уже обрабатывается. Откройте её и подтвердите актуальные поля.')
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
        updated = store.get_item(item_id,query.from_user.id)
        await query.message.answer(_item_text(updated),reply_markup=_item_buttons(updated),parse_mode=None)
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
