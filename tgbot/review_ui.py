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
_deck_edit_requests: dict[int, dict] = {}

FIELDS = {
    "task": {
        "title": "Название", "description": "Описание", "due_date": "Срок", "tags": "Теги",
        "evidence_quote": "Цитата", "timecode": "Таймкод", "clarification": "Уточнение",
        "keywords": "Ключевые слова",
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
KIND_LABELS = {"task": "Задача Deck", "wiki": "Статья базы знаний (Collectives)", "event": "Встреча Calendar"}
STATUS_LABELS = {
    "pending": "Ожидает решения", "publishing": "Создание начато; проверьте Nextcloud",
    "done": "Создано", "rejected": "Отклонено",
    "attention": "Нужно проверить результат в Nextcloud",
}
DECK_BOARDS_PER_PAGE = 30
DECK_CARDS_PER_PAGE = 40


def _button(label: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=label[:64], callback_data=data)


def _markup(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _short(value: object, limit: int = 900) -> str:
    text = str(value if value is not None else "не указано")
    return text if len(text) <= limit else text[:limit] + "…"


def _updated_clarification(payload: dict, field: str) -> str | None:
    import re

    text = str(payload.get("clarification") or "").strip()
    if not text:
        return None
    if field == "due_date":
        match = re.search(r"(?:и\s+)?выберите\s+доску.*$", text, flags=re.IGNORECASE)
        return match.group(0).capitalize() if match else None
    if field == "board":
        text = re.sub(r",?\s*и\s+выберите\s+доску\.?", "", text, flags=re.IGNORECASE)
        return text.strip(" ,.") or None
    return text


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
            f"Доска: {_short(payload.get('board_name') or payload.get('board_title') or payload.get('board') or 'Выбрать')}",
            f"Колонка: {_short(payload.get('stack_name') or payload.get('stack_title') or 'Выбрать')}",
            f"Исполнитель: {_short(payload.get('assignee_custom') or payload.get('assignee_name') or (payload.get('assignee') if not payload.get('assignee_resolved') else None) or 'Не назначен')}",
            f"Срок: {_display_date(payload.get('due_date'))}",
            f"Теги: {', '.join(payload.get('tags') or []) or 'Не указаны'}",
            "Пометка: создано ИИ",
            f"Ключевые слова: {', '.join(payload.get('keywords') or []) or 'нет'}",
            f"Уточнить: {_short(payload.get('clarification'))}",
        ]
    elif item["kind"] == "wiki":
        lines += [
            f"Заголовок: {_short(payload.get('title'), 250)}",
            f"Текст: {_short(payload.get('body'), 1700)}",
            "В статью войдут полный текст после локальной проверки и ссылки на исходные файлы.",
            f"Раздел Wiki: {_short(payload.get('collective_name'))}",
        ]
    else:
        lines += [
            f"Название: {_short(payload.get('title'), 250)}",
            f"Начало: {_short(nc.format_due_date(payload.get('start'), timezone_name=os.getenv('MEETING_TIMEZONE', 'Europe/Moscow')))}",
            f"Конец: {_short(nc.format_due_date(payload.get('end'), timezone_name=os.getenv('MEETING_TIMEZONE', 'Europe/Moscow')))}",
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
        if item["payload"].get("board_id"):
            rows.append([_button("Создать колонку на этой доске", f"r:newstack:{item_id}")])
        rows.append([_button("Выбрать исполнителя", f"r:users:{item_id}")])
    elif item["kind"] == "wiki":
        rows.append([_button("Выбрать раздел Wiki", f"r:collectives:{item_id}")])
    else:
        rows.append([_button("Выбрать календарь", f"r:calendars:{item_id}")])
    rows.append([_button("Изменить текст или дату", f"r:edit:{item_id}")])
    rows.append([_button("↩ Назад к списку предложений", f"r:list:{item['draft_id']}")])
    if item['kind'] == 'task':
        rows.append([_button('Срок',f'r:dates:{item_id}')])
    rows.append([
        _button("Создать в Nextcloud", f"r:publish:{item_id}"),
        _button("Отклонить", f"r:reject:{item_id}"),
    ])
    rows.append([button(MATERIALS,'m:history:0'),button(HOME,'m:home')])
    return _markup(rows)


async def send_review_intro(message: Message, draft_id: str, user_id: int,
                            mode: str | None = None) -> None:
    items = store.list_items(draft_id, user_id)
    if not items:
        await message.answer("Обработка завершена. Явных задач, статьи или встреч для подтверждения не найдено.")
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
        f"{_short(row['source_name'], 12)} · ждут {row['pending_count'] or 0}, готово {row['done_count'] or 0}, проверь {row['attention_count'] or 0}",
        f"r:list:{row['id']}",
    )] for row in drafts]
    await message.answer("Последние черновики:", reply_markup=_markup(rows))


@router.message(Command("tasks"))
async def tasks_command(message: Message) -> None:
    if not message.from_user or not _authorized(message.from_user.id):
        await message.answer("Доступ к доскам не настроен для вашего Telegram ID.")
        return
    await _show_deck_boards(message, 0)


async def _show_deck_boards(message: Message, page: int) -> None:
    try:
        boards = await nc.list_boards()
        if not boards:
            await message.answer("Доступных досок пока нет.")
            return
        total_pages = max(1, (len(boards) + DECK_BOARDS_PER_PAGE - 1) // DECK_BOARDS_PER_PAGE)
        page = min(max(0, page), total_pages - 1)
        start = page * DECK_BOARDS_PER_PAGE
        visible = boards[start:start + DECK_BOARDS_PER_PAGE]
        rows = [[_button(f"{str(board.get('title') or 'Без названия')} (ID {board['id']})",
                         f"d:b:{int(board['id'])}")] for board in visible]
        navigation = []
        if page:
            navigation.append(_button("← Назад", f"d:bp:{page - 1}"))
        if page + 1 < total_pages:
            navigation.append(_button("Дальше →", f"d:bp:{page + 1}"))
        if navigation:
            rows.append(navigation)
        await message.answer(
            f"Выберите доску Deck для просмотра и редактирования карточек. Страница {page + 1} из {total_pages}.",
            reply_markup=_markup(rows),
        )
    except Exception:
        logging.exception("Could not list Deck boards")
        await message.answer("Не удалось получить доски Deck. Проверьте подключение к Nextcloud.")


async def _show_deck_board(message: Message, board_id: int, page: int = 0) -> None:
    try:
        boards = await nc.list_boards()
        board = next((entry for entry in boards if int(entry["id"]) == int(board_id)), None)
        if not board:
            await message.answer("Доска недоступна. Откройте /tasks и выберите другую.")
            return
        stacks = await nc.list_stacks(board_id)
    except Exception:
        logging.exception("Could not list Deck cards")
        await message.answer("Не удалось загрузить задачи этой доски.")
        return
    cards: list[tuple[dict, dict]] = []
    for stack in stacks:
        stack_cards = [card for card in (stack.get("cards") or [])
                       if isinstance(card, dict) and not card.get("deletedAt") and not card.get("archived")]
        cards.extend((stack, card) for card in stack_cards)
    total_pages = max(1, (len(cards) + DECK_CARDS_PER_PAGE - 1) // DECK_CARDS_PER_PAGE)
    page = min(max(0, page), total_pages - 1)
    start = page * DECK_CARDS_PER_PAGE
    visible_cards = cards[start:start + DECK_CARDS_PER_PAGE]
    rows: list[list[InlineKeyboardButton]] = []
    for stack, card in visible_cards:
        due = nc.format_due_date(card.get("duedate"), timezone_name=os.getenv("MEETING_TIMEZONE", "Europe/Moscow"))
        done = " ✓" if card.get("done") else ""
        stack_title = str(stack.get("title") or "Колонка")[:12]
        rows.append([_button(f"{str(card.get('title') or 'Без названия')[:26]} · {stack_title} · {due[:16]}{done}",
                             f"d:c:{board_id}:{int(stack['id'])}:{int(card['id'])}")])
    navigation = []
    if page:
        navigation.append(_button("← Назад", f"d:p:{board_id}:{page - 1}"))
    if page + 1 < total_pages:
        navigation.append(_button("Дальше →", f"d:p:{board_id}:{page + 1}"))
    if navigation:
        rows.append(navigation)
    rows.append([_button("↩ Назад к доскам", "d:back")])
    await message.answer(
        f"Доска «{str(board.get('title') or '')}»: {len(cards)} карточек. "
        f"Страница {page + 1} из {total_pages}. Выберите карточку для просмотра и правки.",
        reply_markup=_markup(rows),
    )


async def _show_deck_card(message: Message, board_id: int, stack_id: int, card_id: int) -> None:
    try:
        card = await nc.get_card(board_id, stack_id, card_id)
    except Exception:
        logging.exception("Could not open Deck card")
        await message.answer("Карточка недоступна: проверьте права или не была ли она перемещена.")
        return
    timezone_name = os.getenv("MEETING_TIMEZONE", "Europe/Moscow")
    due = nc.format_due_date(card.get("duedate"), timezone_name=timezone_name)
    state = "выполнена" if card.get("done") else "не выполнена"
    body = (f"Карточка: {str(card.get('title') or '')[:250]}\n"
            f"Срок: {due}\nСостояние: {state}\n\n"
            f"{str(card.get('description') or 'Описание отсутствует')[:2500]}")
    rows = [
        [_button("Изменить название", f"d:e:{board_id}:{stack_id}:{card_id}:title")],
        [_button("Изменить описание", f"d:e:{board_id}:{stack_id}:{card_id}:description")],
        [_button("Изменить срок", f"d:e:{board_id}:{stack_id}:{card_id}:duedate")],
        [_button("↩ Назад к карточкам", f"d:l:{board_id}")],
    ]
    await message.answer(body, reply_markup=_markup(rows))


@router.callback_query(F.data == "d:back")
async def deck_back_callback(query: CallbackQuery) -> None:
    if not query.from_user or not _authorized(query.from_user.id) or not query.message:
        return
    await query.answer()
    await _show_deck_boards(query.message, 0)


@router.callback_query(F.data.startswith("d:bp:"))
async def deck_boards_page_callback(query: CallbackQuery) -> None:
    if not query.from_user or not _authorized(query.from_user.id) or not query.message:
        return
    await query.answer()
    await _show_deck_boards(query.message, int(query.data.rsplit(":", 1)[1]))


@router.callback_query(F.data.startswith("d:p:"))
async def deck_cards_page_callback(query: CallbackQuery) -> None:
    if not query.from_user or not _authorized(query.from_user.id) or not query.message:
        return
    _, _, board_id, page = query.data.split(":")
    await query.answer()
    await _show_deck_board(query.message, int(board_id), int(page))


@router.callback_query(F.data == "d:nop")
async def deck_noop_callback(query: CallbackQuery) -> None:
    await query.answer()


@router.callback_query(F.data.startswith("d:b:"))
async def deck_board_callback(query: CallbackQuery) -> None:
    if not query.from_user or not _authorized(query.from_user.id) or not query.message:
        return
    await query.answer()
    await _show_deck_board(query.message, int(query.data.rsplit(":", 1)[1]))


@router.callback_query(F.data.startswith("d:l:"))
async def deck_list_callback(query: CallbackQuery) -> None:
    if not query.from_user or not _authorized(query.from_user.id) or not query.message:
        return
    await query.answer()
    await _show_deck_board(query.message, int(query.data.rsplit(":", 1)[1]))


@router.callback_query(F.data.startswith("d:c:"))
async def deck_card_callback(query: CallbackQuery) -> None:
    if not query.from_user or not _authorized(query.from_user.id) or not query.message:
        return
    await query.answer()
    _, _, board_id, stack_id, card_id = query.data.split(":")
    await _show_deck_card(query.message, int(board_id), int(stack_id), int(card_id))


@router.callback_query(F.data.startswith("d:e:"))
async def deck_edit_callback(query: CallbackQuery) -> None:
    if not query.from_user or not _authorized(query.from_user.id) or not query.message:
        return
    _, _, board_id, stack_id, card_id, field = query.data.split(":")
    _deck_edit_requests[query.from_user.id] = {
        "board_id": int(board_id), "stack_id": int(stack_id), "card_id": int(card_id), "field": field,
    }
    labels = {"title": "Название", "description": "Описание", "duedate": "Срок"}
    hint = " Например: 15.10.2026, завтра в 13:00 или ISO; '-' убирает срок." if field == "duedate" else ""
    await query.answer()
    await query.message.answer(
        f"Пришлите новое значение поля «{labels[field]}».{hint} /cancel — отмена.",
        reply_markup=ForceReply(selective=True),
    )
    await query.message.answer("Вернуться без изменений:", reply_markup=_markup([[
        _button("↩ Назад к карточке", f"d:cancel:{board_id}:{stack_id}:{card_id}")
    ]]))


@router.callback_query(F.data.startswith("r:cancelinput:"))
async def cancel_item_edit_callback(query: CallbackQuery) -> None:
    if not query.from_user or not _authorized(query.from_user.id) or not query.message:
        return
    item_id = query.data.rsplit(":", 1)[1]
    store.clear_edit_request(query.from_user.id)
    await query.answer("Возврат")
    item = store.get_item(item_id, query.from_user.id)
    if item:
        await query.message.answer(_item_text(item), reply_markup=_item_buttons(item))


@router.callback_query(F.data.startswith("d:cancel:"))
async def cancel_deck_edit_callback(query: CallbackQuery) -> None:
    if not query.from_user or not _authorized(query.from_user.id) or not query.message:
        return
    _, _, board_id, stack_id, card_id = query.data.split(":")
    _deck_edit_requests.pop(query.from_user.id, None)
    await query.answer("Возврат")
    await _show_deck_card(query.message, int(board_id), int(stack_id), int(card_id))


@router.message(Command("cancel"))
async def cancel_command(message: Message) -> None:
    deck_request = _deck_edit_requests.pop(message.from_user.id, None) if message.from_user else None
    if deck_request:
        await message.answer("Изменение отменено. Возвращаю к карточке.")
        await _show_deck_card(message, deck_request["board_id"], deck_request["stack_id"], deck_request["card_id"])
        return
    if message.from_user:
        request = store.get_edit_request(message.from_user.id)
        store.clear_edit_request(message.from_user.id)
        if request:
            item = store.get_item(request["item_id"], message.from_user.id)
            await message.answer("Редактирование отменено. Возвращаю к предложению.")
            if item:
                await message.answer(_item_text(item), reply_markup=_item_buttons(item))
            return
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
    rows.append([_button("↩ Назад к предложению", f"r:item:{item_id}")])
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
        hint = " Например: 15.10.2026 в 14:00 или 2026-10-15T14:00+03:00."
    elif field == "due_date":
        hint = " Например: 15.10.2026, завтра в 13:00 или 2026-10-15T18:00+03:00; '-' убирает срок."
    elif field == "keywords":
        hint = " Укажите слова через запятую; '-' очищает список."
    elif field == "tags":
        hint = " Укажите теги через запятую; '-' очищает список."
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
    deck_request = _deck_edit_requests.pop(message.from_user.id, None)
    if deck_request:
        value = (message.text or "").strip()
        if not value or len(value) > (12_000 if deck_request["field"] == "description" else 1_000):
            _deck_edit_requests[message.from_user.id] = deck_request
            await message.answer("Значение пустое или слишком длинное. Попробуйте ещё раз.")
            return
        field = deck_request["field"]
        try:
            card = await nc.get_card(deck_request["board_id"], deck_request["stack_id"], deck_request["card_id"])
            if field == "duedate":
                due = None if value == "-" else nc.normalise_due_date(
                    value, timezone_name=os.getenv("MEETING_TIMEZONE", "Europe/Moscow")
                )
                changes = {"duedate": due}
            elif field == "title":
                changes = {"title": value}
            else:
                changes = {"description": value}
            await nc.update_card(deck_request["board_id"], deck_request["stack_id"], card, changes)
        except (ValueError, nc.NextcloudError) as exc:
            _deck_edit_requests[message.from_user.id] = deck_request
            await message.answer(f"Не удалось изменить карточку: {exc}")
            return
        except Exception:
            logging.exception("Could not update Deck card")
            _deck_edit_requests[message.from_user.id] = deck_request
            await message.answer("Не удалось изменить карточку. Проверьте права на доске и попробуйте снова.")
            return
        await message.answer("Карточка обновлена.")
        await _show_deck_card(message, deck_request["board_id"], deck_request["stack_id"], deck_request["card_id"])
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
                value = nc.normalise_due_date(value, timezone_name=os.getenv("MEETING_TIMEZONE", "Europe/Moscow"))
            except (ValueError, TypeError):
                await message.answer("Укажите срок, например 15.10.2026, завтра в 13:00 или 2026-10-15T18:00+03:00.")
                return
    if request["field"] == "keywords":
        value = [] if value == "-" else [part.strip() for part in value.split(",") if part.strip()]
        if len(value) > 8 or any(len(part) > 40 for part in value):
            await message.answer("Укажите до 8 слов через запятую, каждое до 40 символов; '-' очищает список.")
            return
    if request["field"] in {"start", "end"}:
        try:
            parsed = nc.parse_event_time(value, timezone_name=os.getenv("MEETING_TIMEZONE", "Europe/Moscow"))
            value = parsed.isoformat(timespec="minutes")
        except (ValueError, TypeError):
            await message.answer("Укажите дату и время, например 15.10.2026 в 14:00 или 2026-10-15T14:00+03:00.")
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
    request = store.get_edit_request(query.from_user.id)
    if not store.commit_edit(query.from_user.id, parts[2], parts[3]):
        await query.answer('Предпросмотр устарел или правка уже сохранена.', show_alert=True)
        return
    if request and request['field'] == 'due_date':
        item = store.get_item(parts[2],query.from_user.id)
        store.change_payload(parts[2],query.from_user.id,{'clarification':_updated_clarification(item['payload'],'due_date')})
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
            rows.append([_button("➕ Создать новую доску", f"r:newboard:{item_id}")])
            empty = "Создайте первую доску."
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
        prompt_text = title if rows else empty
        rows.append([_button("↩ Назад к предложению", f"r:item:{item_id}")])
        await query.message.answer(prompt_text, reply_markup=_markup(rows))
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
    await query.message.answer("Вернуться без изменений:", reply_markup=_markup([[
        _button("↩ Назад к предложению", f"r:cancelinput:{item_id}")
    ]]))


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
        selected_board = next((board for board in boards if int(board['id']) == int(board_id)),None)
        if not selected_board:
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
            "clarification": _updated_clarification(item["payload"], "board"),
            "board_title": selected_board["title"], "stack_title": None, "assignee_name": None,
        })
        rows = [[_button(str(stack["title"]), f"r:stack:{item_id}:{stack['id']}")]
                for stack in stacks[:30]]
        rows.append([_button("➕ Создать новую колонку", f"r:newstack:{item_id}")])
        rows.append([_button("↩ Назад к выбору доски", f"r:boards:{item_id}")])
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
    store.change_payload(item_id, query.from_user.id, {"assignee_uid": uid, "assignee_custom": None, "assignee_name":name, "assignee_resolved": True})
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
    try:
        nc.validate_public_url()
    except nc.NextcloudError as exc:
        return str(exc)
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
            nc.normalise_due_date(payload.get("due_date"), timezone_name=os.getenv("MEETING_TIMEZONE", "Europe/Moscow"))
        except (ValueError, TypeError):
            return "Исправьте срок: подойдут 15.10.2026, «завтра в 13:00» или дата ISO; убрать его можно через поле «Срок»."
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
        if not str(item.get("source_name", "")).startswith("Текстовая задача "):
            try:
                await nc.resolve_source_links(item)
            except nc.NextcloudError as exc:
                return str(exc)
    elif item["kind"] == "wiki":
        if not payload.get("collective_id"):
            return "Выберите раздел Wiki."
        if not str(payload.get("body") or "").strip():
            return "Добавьте текст статьи."
        collectives = await nc.list_collectives()
        if not any(int(c["id"]) == int(payload["collective_id"]) for c in collectives):
            return "Выбранный раздел Wiki недоступен боту."
        try:
            await nc.resolve_source_links(item)
        except nc.NextcloudError as exc:
            return str(exc)
    else:
        if not payload.get("calendar_url"):
            return "Выберите календарь."
        try:
            timezone_name = os.getenv("MEETING_TIMEZONE", "Europe/Moscow")
            start = nc.parse_event_time(payload.get("start") or "", timezone_name=timezone_name)
            end = nc.parse_event_time(payload.get("end") or "", timezone_name=timezone_name)
            if end <= start:
                return "Конец встречи должен быть позже начала."
        except (ValueError, TypeError):
            return "Укажите дату и время начала и конца. Время без смещения считается местным по настройке часового пояса."
        calendars = await nc.list_calendars()
        if not any(c["url_path"] == payload["calendar_url"] for c in calendars):
            return "Выбранный календарь недоступен боту."
        try:
            await nc.resolve_source_links(item)
        except nc.NextcloudError as exc:
            return str(exc)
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
