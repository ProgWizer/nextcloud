"""Telegram review screens: nothing is published without its owner's click."""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Message

import nextcloud_objects as nc
import workflow_store as store
from material_ui import MATERIALS, HOME, button, markup, present
import rich_ui


router = Router(name="review")
_deck_edit_requests: dict[int, dict] = {}

FIELDS = {
    "task": {
        "title": "Название", "description": "Описание", "due_date": "Срок", "tags": "Теги",
        "evidence_quote": "Цитата", "clarification": "Уточнение",
        "keywords": "Ключевые слова",
        "task_result": "Результат",
    },
    "wiki": {"title": "Заголовок", "body": "Текст статьи"},
    "event": {
        "title": "Название", "details": "Описание", "start": "Начало",
        "end": "Конец", "duration_minutes": "Длительность", "evidence_quote": "Цитата",
    },
}
SPECIAL_INPUTS = {
    "_create_board": "Название новой доски",
    "_create_stack": "Название новой колонки",
    "_assignee_custom": "Имя ответственного",
    "_create_collective": "Название нового раздела Wiki",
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
    if not any(b.callback_data == 'm:home' for row in rows for b in row):
        rows = rows + [[button(MATERIALS, 'm:history:0'), button(HOME, 'm:home')]]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _short(value: object, limit: int = 900) -> str:
    text = str(value if value is not None else "не указано")
    return text if len(text) <= limit else text[:limit] + "…"


def _updated_clarification(payload: dict, field: str) -> str | None:
    text = str(payload.get("clarification") or "").strip()
    if not text:
        return None
    if field == "due_date":
        text = re.sub(r'\s*Уточните дату через кнопку «Срок»\.?', '', text, flags=re.IGNORECASE)
        match = re.search(r"(?:и\s+)?выберите\s+доску.*$", text, flags=re.IGNORECASE)
        return match.group(0).capitalize() if match else None
    if field == "board":
        text = re.sub(r",?\s*и\s+выберите\s+доску\.?", "", text, flags=re.IGNORECASE)
        return text.strip(" ,.") or None
    return text


def _task_date_error(item: dict) -> str | None:
    payload = item['payload']
    if payload.get('due_date_error'):
        return str(payload['due_date_error'])
    # Older local drafts could have lost an explicitly supplied date. Require
    # confirmation without overwriting a deliberate date removal or published data.
    if not payload.get('due_date') and payload.get('due_date_origin') != 'user' and item.get('source_kind') in {'text','voice'}:
        from card_draft import draft_from_text
        try:
            parsed = draft_from_text(str(payload.get('description') or ''))['tasks'][0]
        except ValueError:
            return None
        if parsed.get('due_date_input') is not None:
            return f'В исходном тексте указан срок «{parsed["due_date_input"]}». Подтвердите дату: «Изменить поля карточки» → «Срок».'
    return None


def _item_text(item: dict) -> str:
    payload = item["payload"]
    source_name = str(item["source_name"])
    source_label = "Письменное поручение" if source_name.startswith("Текстовая задача ") else source_name
    if item.get('source_kind') == 'voice' and item.get('source_received_at') is not None:
        from display_dates import moment
        source_label = 'Голосовое сообщение · ' + moment(item['source_received_at'])
    lines = [
        f"{KIND_LABELS[item['kind']]} · {'Удалено' if item.get('deleted_at') else STATUS_LABELS[item['status']]}",
        f"Источник: {source_label}",
        "",
    ]
    if item["kind"] == "task":
        requested = str(payload.get('assignee') or '').strip()
        selected = str(payload.get('assignee_custom') or payload.get('assignee_name') or '').strip()
        assignee = selected or 'Не назначен'
        if not payload.get('assignee_resolved') and requested:
            assignee = f'{requested} (из записи, аккаунт ещё не выбран)'
        elif payload.get('assignee_custom'):
            assignee += ' (имя в описании)'
        lines += [
            f"Название: {_short(payload.get('title'), 250)}",
            f"Описание: {_short(payload.get('description'))}",
            f"Доска: {_short(payload.get('board_name') or payload.get('board_title') or payload.get('board') or 'Выбрать')}",
            f"Колонка: {_short(payload.get('stack_name') or payload.get('stack_title') or payload.get('stack') or 'Выбрать')}",
            f"Исполнитель: {_short(assignee)}",
            "Контролирующие: " + (", ".join(p["name"] for p in payload.get("controllers") or [])
                                   or ", ".join(payload.get('controller_names') or []) or "Не назначены"),
            "Результат: " + _short(payload.get("task_result") or "Не указан"),
            f"Срок: {_display_date(payload.get('due_date'))}",
            f"Теги: {', '.join(payload.get('tags') or []) or 'Не указаны'}",
            "Пометка: создано ИИ",
            f"Ключевые слова: {', '.join(payload.get('keywords') or []) or 'нет'}",
        ]
        if item['status'] == 'pending':
            instructions = []
            if not payload.get('board_id') or not payload.get('stack_id'):
                instructions.append('Выберите доску и колонку.')
            if not payload.get('assignee_resolved'):
                instructions.append('Выберите исполнителя или нажмите «Без исполнителя».')
            if payload.get("controllers_confirmed") is False:
                instructions.append("Выберите аккаунты контролирующих: " + ", ".join(payload.get("controller_names") or []))
            date_error = _task_date_error(item)
            if date_error:
                instructions.append(date_error)
            old_local = item.get('source_kind') in {'text','voice'} and str(payload.get('clarification') or '').startswith('Проверьте текст и выберите доску и колонку.')
            if payload.get('draft_origin') != 'local' and not old_local and payload.get('clarification'):
                instructions.append(str(payload['clarification']))
            if instructions:
                lines.append('Уточнить: ' + ' '.join(instructions))
        if requested and selected and requested.casefold() != selected.casefold():
            lines.append(f'Исполнитель в исходном тексте: {requested}. Выбран: {selected}.')
        if item['status'] == 'pending':
            for field, label in (('board', 'Доска'), ('stack', 'Колонка')):
                requested = payload.get(field)
                chosen = payload.get(field + '_name') or payload.get(field + '_title')
                if requested and chosen and not _deck_destination([{'title': chosen}], requested, column=field == 'stack'):
                    lines.append(f'{label} в поручении: {_short(requested, 90)}. Выбрано: {_short(chosen, 90)}.')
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
            f"Начало: {_short(nc.format_due_date(payload.get('start') or payload.get('date'), timezone_name=os.getenv('MEETING_TIMEZONE', 'Europe/Moscow')))}",
            f"Конец: {_short(nc.format_due_date(payload.get('end'), timezone_name=os.getenv('MEETING_TIMEZONE', 'Europe/Moscow')))}",
            "Часовой пояс: " + ("Москва (МСК)" if os.getenv("MEETING_TIMEZONE", "Europe/Moscow") == "Europe/Moscow"
                               else os.getenv("MEETING_TIMEZONE")),
            f"Описание: {_short(payload.get('details'))}",
            f"Календарь: {_short(payload.get('calendar_name'))}",
        ]
        if payload.get('draft_origin') == 'local_event' or payload.get('duration_default'):
            from event_draft import problems
            duration = payload.get('duration_minutes')
            label = f'{duration} мин.' if duration else 'не указана'
            if payload.get('duration_default'):
                label += ' по умолчанию'
            lines.append(f'Длительность: {label}')
            if payload.get('calendar_hint'):
                lines.append(f"Календарь в запросе: {_short(payload['calendar_hint'], 200)}. Выберите его из доступных.")
            if item['status'] == 'pending' and problems(payload):
                lines.append("Уточнить: " + "; ".join(problems(payload)) + ".")
    if item["kind"] in {"task", "event"}:
        from openai_pipeline import display_timecodes

        timecode = display_timecodes(payload.get('timecode') or '')
        lines += [
            f"Основание: «{_short(payload.get('evidence_quote'))}»" + (f" ({timecode})" if timecode else ''),
        ]
        if not store.citation_valid(item):
            lines.append("⚠️ Основание не совпадает с исходным текстом. Исправьте перед созданием.")
    if item["resource_url"] and item['kind'] != 'event' and not item.get('deleted_at'):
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
            return parsed.strftime('%d.%m.%Y') + ' · Москва'
        zone = ZoneInfo('Europe/Moscow')
        parsed = parsed.replace(tzinfo=zone) if parsed.tzinfo is None else parsed.astimezone(zone)
        return parsed.strftime('%d.%m.%Y %H:%M') + ' · Москва'
    except ValueError:
        return str(value)


def _item_buttons(item: dict) -> InlineKeyboardMarkup | None:
    if item["kind"] == "wiki":
        return None
    if item["status"] != "pending":
        rows = []
        if item.get('resource_url') and not item.get('deleted_at'):
            url = item['resource_url'].split(' (UID:', 1)[0]
            if item['kind'] == 'event' and ' (UID:' in item['resource_url']:
                try:
                    if url == nc._public_url('/apps/calendar/'):
                        url = nc.calendar_event_link(item)
                except (KeyError, ValueError, nc.NextcloudError):
                    pass
            label = 'Открыть встречу' if item['kind'] == 'event' else 'Открыть результат'
            rows.append([InlineKeyboardButton(text=label, url=url)])
        if item['status'] == 'done' and not item.get('deleted_at'):
            if item['kind'] == 'wiki':
                rows.append([button('Обновить связи с карточками', f'r:links:{item["id"]}')])
            rows.append([button('Удалить созданный объект', f'o:item:{item["id"]}')])
        rows.append([button(MATERIALS,'m:history:0'),button(HOME,'m:home')])
        return _markup(rows)
    item_id = item["id"]
    rows: list[list[InlineKeyboardButton]] = []
    if item["kind"] == "task":
        rows.append([_button("Выбрать доску и колонку", f"r:boards:{item_id}")])
        rows.append([_button("Выбрать исполнителя", f"r:users:{item_id}")])
        if not item['payload'].get('assignee_resolved'):
            rows.append(_assignee_alternatives(item))
        rows.append([_button("Контролирующие", f"tc:draft:{item_id}")])
    elif item["kind"] == "wiki":
        rows.append([_button("Выбрать раздел Wiki", f"r:collectives:{item_id}")])
        rows.append([_button('Читать весь текст статьи', f'r:body:{item_id}:0')])
    else:
        rows.append([_button("Выбрать календарь", f"r:calendars:{item_id}")])
    edit_label = {'task': 'Изменить поля карточки', 'wiki': 'Изменить заголовок или текст',
                  'event': 'Изменить поля встречи'}[item['kind']]
    rows.append([_button(edit_label, f"r:edit:{item_id}")])
    rows.append([_button("↩ Назад к списку предложений", f"r:list:{item['draft_id']}")])
    rows.append([
        _button("Создать в Nextcloud", f"r:publish:{item_id}"),
        _button("Отклонить", f"r:reject:{item_id}"),
    ])
    rows.append([button(MATERIALS,'m:history:0'),button(HOME,'m:home')])
    return _markup(rows)


def _normalized_field(value):
    return ' '.join(str(value or '').split()).casefold().replace('ё', 'е')


def _assignee_alternatives(item):
    return [_button('Без исполнителя', f'r:user:{item["id"]}:none')]


def _deck_destination(choices, requested, *, column=False):
    def key(value):
        normalized = ''.join(c for c in _normalized_field(value) if c.isalnum())
        if column and normalized in {'бэклог', 'беклог', 'backlog'}:
            return 'backlog'
        return normalized

    name = key(requested)
    matches = [value for value in choices if name and key(value.get('title')) == name]
    return matches[0] if len(matches) == 1 else None


def _people_aliases():
    path = Path(os.getenv('DECK_PEOPLE_ALIASES_FILE', '/state/deck-people.json'))
    try:
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            data = json.loads(Path(__file__).with_name('deck-people.json').read_text(encoding='utf-8'))
        if not isinstance(data, dict) or any(
            not isinstance(names, list) or not all(isinstance(name, str) for name in names)
            for names in data.values()
        ):
            raise ValueError
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        logging.warning('Could not read Deck people directory')
        return {}
    return {_normalized_field(uid): {_normalized_field(name) for name in names} for uid, names in data.items()}


def _board_person(users, name):
    requested = _normalized_field(name)
    matches = {str(u['uid']): u for u in users if u.get('uid') and _normalized_field(u['uid']) == requested}
    if not matches:
        words = set(requested.split())
        known = {uid for uid, aliases in _people_aliases().items() if requested in aliases or words and words <= aliases}
        if known:
            if len(known) != 1:
                return None
            matches = {str(u['uid']): u for u in users if _normalized_field(u.get('uid')) in known}
            if not matches:
                return None
    if not matches:
        aliases = {requested}
        if requested in {'дима', 'диме'}:
            aliases.update({'дима', 'диме', 'дмитрий'})
        elif requested in {'саша', 'саше'}:
            aliases.update({'саша', 'саше', 'александр', 'александра'})
        for user in users:
            display = _normalized_field(user.get('displayname') or user.get('displayName'))
            if user.get('uid') and (display == requested or (' ' not in requested and aliases.intersection(display.split()))):
                matches[str(user['uid'])] = user
    if not matches and requested and not requested.isascii():
        # Only transliterate unambiguous letters and match a complete board login.
        latin = requested.translate(str.maketrans('абвгдезиклмнопрстуф', 'abvgdeziklmnoprstuf'))
        if latin.isascii() and latin.isalnum():
            matches = {str(u['uid']): u for u in users if _normalized_field(u.get('uid')) == latin}
    if len(matches) == 1:
        uid, user = next(iter(matches.items()))
        return {'uid': uid, 'name': user.get('displayname') or user.get('displayName') or uid}
    return None


def _refresh_source_fields(item):
    from datetime import datetime, timezone
    from card_draft import FIELD_REVISION, draft_from_text
    payload = item['payload']
    old_local = str(payload.get('clarification') or '').startswith('Проверьте текст и выберите доску и колонку.')
    if (item.get('source_kind') not in {'text', 'voice'} or (payload.get('draft_origin') != 'local' and not old_local)
            or payload.get('card_field_revision') == FIELD_REVISION or item.get('draft_created_at') is None):
        return {}
    try:
        reference = datetime.fromtimestamp(item.get('source_received_at', item['draft_created_at']), timezone.utc)
        parsed = draft_from_text(payload.get('description') or '', reference=reference)['tasks'][0]
    except ValueError:
        return {}
    changes = {'card_field_revision': FIELD_REVISION}
    if not payload.get('draft_origin'):
        changes['draft_origin'] = 'local'
    if not payload.get('due_date') and payload.get('due_date_origin') != 'user' and parsed['due_date']:
        changes.update(due_date=parsed['due_date'], due_date_input=parsed['due_date_input'],
                       due_date_origin='source', due_date_error=None)
    if (not payload.get('assignee_custom') and not payload.get('assignee_uid') and parsed['assignee']
            and (not payload.get('assignee_resolved') or not payload.get('assignee') and 'assignee_name' not in payload)):
        changes.update(assignee=parsed['assignee'], assignee_resolved=False)
    for field in ('board', 'stack'):
        if not payload.get(field) and not payload.get(field + '_id') and parsed.get(field):
            changes[field] = parsed[field]
    return changes


async def _resolve_assignee(item: dict, user_id: int) -> dict:
    if item['kind'] != 'task' or item['status'] != 'pending':
        return item
    original = item['payload']
    changes = _refresh_source_fields(item)
    payload = original | changes
    board_id = payload.get('board_id')
    local = payload.get('draft_origin') == 'local'
    try:
        if not board_id and local and payload.get('board'):
            board = _deck_destination(await nc.list_boards(), payload['board'])
            if board:
                board_id = int(board['id'])
                changes.update(board_id=board_id, board_name=board['title'], board_title=board['title'])
        if board_id and local and not payload.get('stack_id') and (payload.get('stack') or changes.get('board_id')):
            stacks = await nc.list_stacks(int(board_id))
            stack = (_deck_destination(stacks, payload['stack'], column=True) if payload.get('stack')
                     else stacks[0] if len(stacks) == 1 else None)
            if stack:
                changes.update(stack_id=int(stack['id']), stack_name=stack['title'], stack_title=stack['title'])
        assignee = payload.get('assignee') if not payload.get('assignee_resolved') else None
        controllers = payload.get('controller_names') if local and payload.get('controllers_confirmed') is False else None
        if board_id and (assignee or controllers):
            users = await nc.list_board_users(int(board_id))
            if assignee and (person := _board_person(users, assignee)):
                changes.update(assignee_uid=person['uid'], assignee_name=person['name'],
                               assignee_custom=None, assignee_resolved=True)
            if controllers and len(controllers) <= 20:
                people = [_board_person(users, name) for name in controllers]
                if all(people):
                    changes.update(controllers=list({person['uid']: person for person in people}.values()),
                                   controllers_confirmed=True)
    except nc.NextcloudError:
        pass
    if not changes or not store.change_payload(item['id'], user_id, changes, expected_payload=original):
        return item
    return store.get_item(item['id'], user_id)


def _fill_event_default(item, user_id):
    payload = item['payload']
    if item['kind'] == 'event' and item['status'] == 'pending' and payload.get('draft_origin') == 'local_event':
        from event_draft import with_default_duration
        updated = with_default_duration(payload)
        if updated != payload:
            store.change_payload(item['id'], user_id, updated, expected_payload=payload)
            return store.get_item(item['id'], user_id) or item
    return item


async def _prepare_item(item, user_id):
    if item['kind'] == 'event':
        return _fill_event_default(item, user_id)
    if item['kind'] == 'wiki' and item['status'] == 'pending':
        payload = item['payload']
        if payload.get('collective_id') and not payload.get('automatic_collective'):
            return item
        from project_wiki import article_destination
        from identity import IdentityError

        try:
            destination = await article_destination(item)
        except (ValueError, nc.NextcloudError, IdentityError):
            destination = {}
        changes = {"collective_id": destination.get("collective_id"),
                   "collective_name": destination.get("collective_name"),
                   "automatic_collective": bool(destination)}
        if any(payload.get(key) != value for key, value in changes.items()):
            if store.change_payload(item['id'], user_id, changes, expected_payload=payload):
                return store.get_item(item['id'], user_id) or item
        return item
    return await _resolve_assignee(item, user_id)


async def publish_project_article(message, draft_id, user_id):
    """Publish an article only when the recording has a verified project."""
    from project_wiki import article_destination
    from meeting_storage import department_storage

    with store._connect() as db:
        material = db.execute("SELECT storage_folder FROM materials WHERE draft_id=? AND user_id=?",
                              (draft_id, user_id)).fetchone()
    if material and department_storage(material["storage_folder"]):
        from project_wiki import wake
        wake()
        return False

    item = next((row for row in store.list_items(draft_id, user_id)
                 if row['kind'] == 'wiki' and row['status'] == 'pending'), None)
    if not item:
        return False
    item_id, payload = item['id'], item['payload']
    if payload.get('collective_id') and not payload.get('automatic_collective'):
        return False
    try:
        destination = await article_destination(item, explicit_project_only=True)
        if not destination:
            return False
        changes = {**destination, 'automatic_collective': True}
        if any(payload.get(key) != value for key, value in changes.items()):
            if not store.change_payload(item_id, user_id, changes, expected_payload=payload):
                return False
        item = store.get_item(item_id, user_id)
        if not item or any(item['payload'].get(key) != value for key, value in changes.items()):
            return False
        if not item['payload'].get('project_file_index') and await _preflight(item):
            return False
        if not store.claim_publish(item_id, user_id, expected_payload=item['payload']):
            return False
    except Exception as exc:
        logging.warning("Automatic project Wiki destination unavailable (%s)", type(exc).__name__)
        return False
    try:
        link = await nc.create_collective_page(item)
        store.complete_publish(item_id, link)
        if item['payload'].get('project_file_index'):
            from project_wiki import wake
            wake()
    except nc.SourceLinksUnavailable:
        store.release_unstarted_publish(item_id, user_id)
        return False
    except nc.PartialPublishError as exc:
        store.mark_attention(item_id, str(exc), exc.resource_url)
        if message is not None:
            await message.answer("Страница Wiki создана, но запись текста требует проверки.")
        return False
    except Exception as exc:
        logging.warning("Automatic project Wiki publication unconfirmed (%s)", type(exc).__name__)
        store.mark_attention(item_id, "Результат публикации Wiki не определён.")
        if message is not None:
            await message.answer("Не удалось подтвердить публикацию Wiki. Проверьте статью в проекте.")
        return False
    if message is not None:
        await message.answer("Статья опубликована в Wiki проекта.",
                             reply_markup=_markup([[InlineKeyboardButton(text="Открыть статью", url=link)]]))
    return True


async def send_review_intro(message: Message, draft_id: str, user_id: int,
                            mode: str | None = None) -> None:
    items = [item for item in store.list_items(draft_id, user_id)
             if item['status'] != 'rejected' and not item.get('deleted_at')]
    if len(items) == 1:
        items[0] = await _prepare_item(items[0], user_id)
        text = _item_text(items[0])
        await rich_ui.send(message, text, _item_buttons(items[0]), html=rich_ui.detail(text))
        return
    text, keyboard = _review_list(items, draft_id)
    await rich_ui.send(message, text, keyboard)


def _review_list(items, draft_id, offset=0):
    items = [item for item in items if item['kind'] != 'wiki' and item['status'] != 'rejected' and not item.get('deleted_at')]
    items.sort(key=lambda item: item['status'] == 'done')
    pending = sum(item['status'] == 'pending' for item in items)
    labels = {'pending': 'К проверке', 'publishing': 'Создаётся',
              'attention': 'Проверить результат', 'done': 'Создано'}
    kinds = {'task': 'Задача', 'wiki': 'Wiki', 'event': 'Встреча'}
    offset = min(max(0, offset), max(0, (len(items) - 1) // 15 * 15))
    rows = [[_button(f"({labels[item['status']]}) {kinds[item['kind']]}: {item['payload'].get('title') or 'Без названия'}",
                     f"r:item:{item['id']}")] for item in items[offset:offset + 15]]
    nav = []
    if offset:
        nav.append(_button('Назад', f'r:list:{draft_id}:{offset - 15}'))
    if offset + 15 < len(items):
        nav.append(_button('Далее', f'r:list:{draft_id}:{offset + 15}'))
    if nav:
        rows.append(nav)
    text = f'Предложения к проверке: {pending}.' if pending else 'Нет предложений к проверке.'
    return text, _markup(rows)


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
    item = await _prepare_item(item, query.from_user.id)
    if item['status'] == 'rejected' or item.get('deleted_at'):
        text, keyboard = _review_list(store.list_items(item['draft_id'], query.from_user.id), item['draft_id'])
        await present(query, text, keyboard, html=rich_ui.screen(text))
        return
    text = _item_text(item)
    await present(query, text, _item_buttons(item), html=rich_ui.detail(text))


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
            await message.answer("Доступных досок пока нет. Создайте карточку и выберите новую доску либо проверьте права с администратором.", reply_markup=markup([[button(MATERIALS, 'm:history:0'), button(HOME, 'm:home')]]))
            return
        total_pages = max(1, (len(boards) + DECK_BOARDS_PER_PAGE - 1) // DECK_BOARDS_PER_PAGE)
        page = min(max(0, page), total_pages - 1)
        start = page * DECK_BOARDS_PER_PAGE
        visible = boards[start:start + DECK_BOARDS_PER_PAGE]
        rows = [[_button(str(board.get('title') or 'Без названия'),
                         f"d:b:{int(board['id'])}")] for board in visible]
        navigation = []
        if page:
            navigation.append(_button("← Назад", f"d:bp:{page - 1}"))
        if page + 1 < total_pages:
            navigation.append(_button("Дальше →", f"d:bp:{page + 1}"))
        if navigation:
            rows.append(navigation)
        rows.append([button(MATERIALS, 'm:history:0'), button(HOME, 'm:home')])
        await rich_ui.send(message, f"Доски Deck\n\nВыберите доску. Страница {page + 1} из {total_pages}.", _markup(rows))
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
    await rich_ui.send(message,
        f"Доска «{str(board.get('title') or '')}»: {len(cards)} карточек. "
        f"Страница {page + 1} из {total_pages}. Выберите карточку для просмотра и правки.",
        _markup(rows),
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
    import task_schema
    import task_index
    task_index.observe(board_id, stack_id, card)
    try:
        prefix, suffix, meta = task_schema.parse(card.get("description"))
        description = (prefix + suffix).strip()
        controllers = ", ".join(p["name"] for p in meta["controllers"]) if meta else ""
        roles = f"\nКонтролирующие: {controllers or 'Не назначены'}"
        if meta:
            roles += "\nРезультат: " + (meta.get("result") or "Не указан")
            if meta.get("control"):
                import task_control
                roles += "\n" + task_control.describe(card, meta)
            description += "\n\n" + "\n\n".join(meta["sources"])
    except task_schema.TaskFormatError as exc:
        description, roles = "Описание сохранено в Nextcloud.", "\n" + str(exc)
    body = (f"Карточка: {str(card.get('title') or '')[:250]}\n"
            f"Срок: {due}\nСостояние: {state}{roles}\n\n"
            f"{description[:2300] or 'Описание отсутствует'}")
    rows = [
        [_button("Изменить название", f"d:e:{board_id}:{stack_id}:{card_id}:title")],
        [_button("Изменить описание", f"d:e:{board_id}:{stack_id}:{card_id}:description")],
        [_button("Изменить срок", f"d:e:{board_id}:{stack_id}:{card_id}:duedate")],
        [_button("Контролирующие и таблица", f"tc:deck:{board_id}:{stack_id}:{card_id}")],
        [_button("Изменить результат", f"d:e:{board_id}:{stack_id}:{card_id}:task_result")],
        [_button("Контроль результата", f"p:card:{board_id}:{stack_id}:{card_id}")],
        [_button('Удалить карточку', f'o:deck:{board_id}:{stack_id}:{card_id}')],
        [_button("↩ Назад к карточкам", f"d:l:{board_id}")],
        [button(MATERIALS, 'm:history:0'), button(HOME, 'm:home')],
    ]
    try:
        rows.insert(0, [InlineKeyboardButton(text="Открыть в Nextcloud",
                       url=nc._public_url(f"/apps/deck/#/board/{board_id}/card/{card_id}"))])
    except nc.NextcloudError:
        pass
    await message.answer(body[:3900], reply_markup=_markup(rows), parse_mode=None)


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
    labels = {"title": "Название", "description": "Описание", "duedate": "Срок", "task_result": "Результат"}
    if field not in labels:
        await query.answer("Откройте карточку заново.")
        return
    from miniapp_tools import cabinet_input
    scope = cabinet_input.get()
    if scope is None:
        import personal_tasks
        personal_tasks.clear_input(query.from_user.id)
        import calendar_read
        calendar_read.clear_input(query.from_user.id)
        import wiki_ui
        wiki_ui.clear_input(query.from_user.id)
        import material_checks
        material_checks.clear_input(query.from_user.id)
    store.clear_edit_request(query.from_user.id)
    pending = {
        "board_id": int(board_id), "stack_id": int(stack_id), "card_id": int(card_id), "field": field,
    }
    if scope is not None:
        scope["deck"] = pending
    else:
        _deck_edit_requests[query.from_user.id] = pending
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
    from miniapp_tools import cabinet_input
    scope = cabinet_input.get()
    if scope is not None:
        scope.pop("deck", None)
    else:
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
    parts = query.data.split(':')
    draft_id = parts[2]
    offset = int(parts[3]) if len(parts) == 4 and parts[3].isdigit() else 0
    text, keyboard = _review_list(store.list_items(draft_id, query.from_user.id), draft_id, offset)
    await present(query, text, keyboard, html=rich_ui.screen(text))


@router.callback_query(F.data.startswith("r:item:"))
async def item_callback(query: CallbackQuery) -> None:
    await _show(query, query.data.split(":", 2)[2])


@router.callback_query(F.data.startswith('r:body:'))
async def article_body_callback(query: CallbackQuery) -> None:
    parts = query.data.split(':')
    item = _owned(query, parts[2]) if len(parts) == 4 else None
    if not item or item['kind'] != 'wiki' or not query.message:
        await query.answer('Статья недоступна.', show_alert=True)
        return
    from material_ui import pages
    chunks = pages(str(item['payload'].get('body') or ''))
    try:
        index = max(0, min(int(parts[3]), len(chunks) - 1))
    except ValueError:
        await query.answer('Откройте статью заново.')
        return
    await query.answer()
    row = []
    if index:
        row.append(_button('Назад', f'r:body:{item["id"]}:{index - 1}'))
    if index + 1 < len(chunks):
        row.append(_button('Далее', f'r:body:{item["id"]}:{index + 1}'))
    rows = [row] if row else []
    rows.append([_button('К статье', f'r:item:{item["id"]}')])
    title = str(item['payload'].get('title') or 'Статья Wiki')
    subtitle = f'Страница {index + 1} из {len(chunks)}'
    await present(query, f'{title}\n{subtitle}\n\n{chunks[index]}', _markup(rows),
                  html=rich_ui.reading(title, subtitle, chunks[index]))


@router.callback_query(F.data.startswith("r:edit:"))
async def edit_callback(query: CallbackQuery) -> None:
    item_id = query.data.split(":", 2)[2]
    item = _owned(query, item_id)
    if not item or item["status"] != "pending" or not query.message:
        await query.answer("Это предложение нельзя редактировать", show_alert=True)
        return
    await query.answer()
    rows = [[_button(label, f"r:dates:{item_id}" if field == 'due_date' else f"r:field:{item_id}:{field}")]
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
            [_button('Назад',f'r:edit:{item_id}')]]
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
    store.change_payload(item_id,query.from_user.id,{'due_date':due,'due_date_origin':'user',
                                                  'clarification':_updated_clarification(item['payload'],'due_date')})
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
    item = _fill_event_default(item, query.from_user.id)
    store.set_edit_request(query.from_user.id, item_id, field)
    await query.answer()
    hint = ""
    if field in {"start", "end"}:
        hint = (" Для той же даты достаточно «14:00». Для другого дня укажите дату и время."
                if item['payload'].get(field) or item['payload'].get('start') or item['payload'].get('date')
                else " Например, «15.10.2026 в 14:00».")
    elif field == "duration_minutes":
        hint = " Например, «45» или «1 час 30 минут»."
    elif field == "due_date":
        hint = " Например: 15.10.2026 или завтра в 13:00. Время московское; '-' убирает срок."
        if item['payload'].get('due_date'):
            hint += ' Чтобы изменить только время, пришлите «11:00».'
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
    from miniapp_tools import cabinet_input
    scope = cabinet_input.get()
    requests, owner = (scope, "deck") if scope is not None else (_deck_edit_requests, message.from_user.id)
    deck_request = requests.pop(owner, None)
    if deck_request:
        value = (message.text or "").strip()
        if not value or len(value) > (12_000 if deck_request["field"] == "description" else 1_000):
            requests[owner] = deck_request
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
            elif field == "task_result":
                changes = {"task_result": "" if value == "-" else value}
            elif field == "title":
                changes = {"title": value}
            else:
                changes = {"description": value}
            from object_actions import deck_resource, stage_deck_edit
            await stage_deck_edit(message, message.from_user.id,
                                  deck_resource(deck_request['board_id'], deck_request['stack_id'], deck_request['card_id']), changes)
        except (ValueError, nc.NextcloudError) as exc:
            requests[owner] = deck_request
            await message.answer(f"Не удалось изменить карточку: {exc}")
            return
        except Exception:
            logging.exception("Could not update Deck card")
            requests[owner] = deck_request
            await message.answer("Не удалось изменить карточку. Проверьте права на доске и попробуйте снова.")
            return
        return
    request = store.get_edit_request(message.from_user.id)
    if not request:
        return
    item = store.get_item(request["item_id"], message.from_user.id)
    if not item or item["status"] != "pending":
        store.clear_edit_request(message.from_user.id)
        await message.answer("Это предложение уже недоступно для изменения.")
        return
    if request['field'] not in FIELDS[item['kind']] and request['field'] not in SPECIAL_INPUTS:
        store.clear_edit_request(message.from_user.id)
        await message.answer('Поле больше не редактируется. Откройте актуальный редактор.', reply_markup=_item_buttons(item))
        return
    value = (message.text or "").strip()
    limit = 255 if request['field'] == 'title' else (12_000 if request['field'] in {'body', 'description'} else 1_000)
    if not value or len(value) > limit:
        await message.answer("Значение пустое или слишком длинное. Пришлите более короткий текст.")
        return
    if request['field'] == '_create_collective':
        if len(value) > 100:
            await message.answer('Название раздела должно быть не длиннее 100 символов.')
            return
        token = store.stage_edit_value(message.from_user.id, item['id'], value)
        await message.answer(f'Создать раздел Wiki «{value}»?\nСтатья будет создана после отдельного подтверждения.',
            reply_markup=_markup([[_button('Создать раздел', f'r:createwiki:{item["id"]}:{token}')],
                                  [_button('Отменить', f'r:cancel:{item["id"]}')]]), parse_mode=None)
        return
    if request['field'] in {'_create_board', '_create_stack'}:
        if len(value) > 100:
            await message.answer('Используйте не более 100 символов.')
            return
        kind = 'board' if request['field'] == '_create_board' else 'stack'
        preview = {'name': value, 'board_id': item['payload'].get('board_id')}
        token = store.stage_edit_value(message.from_user.id, item['id'], preview)
        noun = 'доску' if kind == 'board' else 'колонку'
        await message.answer(f'Создать {noun} «{value}»?\nКарточка будет создана после отдельного подтверждения.',
            reply_markup=_markup([[_button('Создать', f'r:createdest:{item["id"]}:{token}:{kind}')],
                                  [_button('Отменить', f'r:cancel:{item["id"]}')]]), parse_mode=None)
        return
    if request["field"] in SPECIAL_INPUTS:
        if request["field"] == "_assignee_custom":
            store.clear_edit_request(message.from_user.id)
            await message.answer("Откройте карточку и выберите исполнителя на доске.")
            return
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
            else:
                board_id = item["payload"].get("board_id")
                if not board_id:
                    await message.answer("Сначала выберите доску.")
                    return
                stack = await nc.create_stack(int(board_id), value)
                changes = {"stack_id": int(stack["id"]), "stack_name": str(stack.get("title") or value)}
                notice = "Колонка создана и выбрана для карточки."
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
    if request["field"] == "task_result" and value == "-":
        value = ""
    if request["field"] == "due_date":
        if value == "-":
            value = None
        else:
            try:
                zone = os.getenv("MEETING_TIMEZONE", "Europe/Moscow")
                if item['payload'].get('due_date') and re.fullmatch(r'\d{1,2}:\d{2}', value):
                    due = nc.parse_human_datetime(item['payload']['due_date'], timezone_name=zone)
                    value = f'{due.astimezone(ZoneInfo(zone)).date()} {value.zfill(5)}'
                value = nc.normalise_due_date(value, timezone_name=zone)
            except (ValueError, TypeError):
                await message.answer("Укажите срок, например 15.10.2026 или завтра в 13:00. Время московское.")
                return
    if request["field"] == "keywords":
        value = [] if value == "-" else [part.strip() for part in value.split(",") if part.strip()]
        if len(value) > 8 or any(len(part) > 40 for part in value):
            await message.answer("Укажите до 8 слов через запятую, каждое до 40 символов; '-' очищает список.")
            return
    if request["field"] in {"start", "end"}:
        try:
            from event_draft import draft_from_text, explicit_time
            from datetime import timezone
            date_hint = item['payload'].get(request['field']) or item['payload'].get('start') or item['payload'].get('date')
            reference = datetime.fromtimestamp(item['source_received_at'], timezone.utc)
            if not date_hint and re.fullmatch(r'\d{1,2}:\d{2}', value) and item['payload'].get('draft_origin') == 'local_event':
                original = item.get('approved_text') or item['payload'].get('evidence_quote')
                if original:
                    date_hint = draft_from_text(original, reference=reference)['calendar_events'][0]['start']
            parsed = explicit_time(value, date_hint=date_hint, reference=reference)
            value = parsed.isoformat(timespec="minutes")
        except ValueError as exc:
            await message.answer(str(exc))
            return
    if request["field"] == "duration_minutes":
        from event_draft import duration_minutes
        try:
            value = duration_minutes(value)
        except ValueError as exc:
            await message.answer(str(exc))
            return
    if request['field'] == 'tags':
        value = [] if value == '-' else list(dict.fromkeys(tag.strip().lstrip('#') for tag in value.split(',') if tag.strip().lstrip('#')))
        if len(value) > 10 or any(len(tag) > 40 for tag in value):
            await message.answer('Укажите до 10 тегов длиной до 40 символов каждый.')
            return
    preview_payload = {**item['payload'], request['field']: value}
    if item['kind'] == 'event':
        from event_draft import edit
        try:
            preview_payload = edit(item['payload'], request['field'], value)
        except (ValueError, TypeError) as exc:
            await message.answer(str(exc))
            return
    token = store.stage_edit_value(message.from_user.id, item['id'], value)
    if not token:
        await message.answer('Ввод истёк. Откройте карточку и начните изменение заново.')
        return
    preview = dict(item)
    preview['payload'] = preview_payload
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
    if request and request['item_id'] == parts[2] and request['field'] == 'timecode':
        store.clear_edit_request(query.from_user.id)
        await query.answer('Поле больше не редактируется. Откройте актуальный редактор.', show_alert=True)
        return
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


async def _choices(query: CallbackQuery, item_id: str, mode: str, page: int = 0, *, acknowledge: bool = True) -> None:
    item = _owned(query, item_id)
    if not item or item["status"] != "pending" or not query.message:
        await query.answer("Предложение недоступно", show_alert=True)
        return
    expected_kind = {'boards':'task','users':'task','stacks':'task','collectives':'wiki','calendars':'event'}
    if expected_kind.get(mode) != item['kind']:
        await query.answer('Выбор недоступен.', show_alert=True)
        return
    if acknowledge:
        await query.answer()
    try:
        total = 1
        def visible(values):
            nonlocal total, page
            total = max(1, (len(values) + 24) // 25)
            page = max(0, min(page, total - 1))
            return values[page*25:(page+1)*25]
        if mode == "boards":
            choices = await nc.list_boards()
            rows = [[_button(str(board['title']), f"r:board:{item_id}:{board['id']}")]
                    for board in visible(choices)]
            rows.append([_button("➕ Создать новую доску", f"r:newboard:{item_id}")])
            empty = "Создайте первую доску."
            title = "Выберите доску Deck:"
        elif mode == "users":
            board_id = item["payload"].get("board_id")
            if not board_id:
                await query.message.answer("Сначала выберите доску.", reply_markup=_markup([[_button('Выбрать доску', f'r:boards:{item_id}')], [button(HOME,'m:home')]]))
                return
            choices = await nc.list_board_users(int(board_id))
            rows = [[_button(str(user.get('displayname') or user['uid']),
                            f"r:user:{item_id}:" + store.save_object_choice(item_id, query.from_user.id, 'user',
                                {'uid': user['uid'], 'board_id': board_id}))]
                    for user in visible(choices)]
            rows.append(_assignee_alternatives(item))
            empty = ""
            title = "Выберите исполнителя на доске"
        elif mode == 'stacks':
            board_id = item['payload'].get('board_id')
            if not board_id or not any(int(b['id']) == board_id for b in await nc.list_boards()):
                raise nc.NextcloudError('Доска недоступна. Выберите её заново.')
            choices = await nc.list_stacks(board_id)
            rows = [[_button(str(stack['title']), f'r:stack:{item_id}:{stack["id"]}')] for stack in visible(choices)]
            rows.append([_button('➕ Создать новую колонку', f'r:newstack:{item_id}')])
            rows.append([_button('Выбрать другую доску', f'r:boards:{item_id}')])
            empty = ''
            title = 'В какую колонку положить карточку?' if choices else 'На доске нет колонок. Создайте новую:'
        elif mode == "collectives":
            choices = await nc.list_collectives()
            rows = [[_button(str(entry.get("name") or entry["id"]), f"r:collective:{item_id}:{entry['id']}")]
                    for entry in visible(choices)]
            rows.append([_button('➕ Создать раздел Wiki', f'r:newcollective:{item_id}')])
            empty = ""
            title = "Выберите раздел Wiki:" if choices else "Разделов Wiki пока нет. Создайте новый раздел:"
        else:
            choices = await nc.list_calendars()
            rows = [[_button(entry["name"], f"r:calendar:{item_id}:" +
                            store.save_object_choice(item_id, query.from_user.id, 'calendar',
                                                     {'url_path': entry['url_path']}))]
                    for entry in visible(choices)]
            empty = "У вашего аккаунта нет календаря с правом создания событий. Создайте календарь или получите доступ."
            title = "Выберите календарь:"
        prompt_text = title if rows else empty
        navigation = []
        if page:
            navigation.append(_button('Назад', f'r:choices:{item_id}:{mode}:{page-1}'))
        if page + 1 < total:
            navigation.append(_button('Далее', f'r:choices:{item_id}:{mode}:{page+1}'))
        if navigation:
            rows.append(navigation)
        if total > 1:
            prompt_text += f'\nСтраница {page+1} из {total}.'
        rows.append([_button("↩ Назад к предложению", f"r:item:{item_id}")])
        rows.append([button(MATERIALS,'m:history:0'),button(HOME,'m:home')])
        await query.message.answer(prompt_text, reply_markup=_markup(rows))
    except Exception:
        logging.exception("Could not list Nextcloud destinations")
        await query.message.answer("Не удалось получить список из Nextcloud. Проверьте доступ бота и попробуйте позже.")


@router.callback_query(F.data.startswith('r:choices:'))
async def choices_page_callback(query: CallbackQuery) -> None:
    parts = query.data.split(':')
    if len(parts) != 5:
        await query.answer('Откройте список заново.')
        return
    try:
        page = int(parts[4])
    except ValueError:
        await query.answer('Откройте список заново.')
        return
    await _choices(query, parts[2], parts[3], page)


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
    expected_kind = 'wiki' if field == '_create_collective' else 'task'
    if not item or item["kind"] != expected_kind or item["status"] != "pending" or not query.message:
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


@router.callback_query(F.data.startswith('r:newcollective:'))
async def new_collective_callback(query: CallbackQuery) -> None:
    await _request_special_input(query, query.data.split(':', 2)[2], '_create_collective',
                                 'Пришлите название нового раздела Wiki. Затем подтвердите создание кнопкой.')


@router.callback_query(F.data.startswith('r:createwiki:'))
async def create_collective_callback(query: CallbackQuery) -> None:
    parts = query.data.split(':')
    item = _owned(query, parts[2]) if len(parts) == 4 else None
    if not item or item['kind'] != 'wiki' or item['status'] != 'pending' or not query.message:
        await query.answer('Создание недоступно.', show_alert=True)
        return
    name = store.claim_special_edit(query.from_user.id, item['id'], parts[3], '_create_collective')
    if name is None:
        await query.answer('Подтверждение устарело или уже использовано.', show_alert=True)
        return
    await query.answer('Создаю раздел.')
    try:
        collective = await nc.create_collective(name)
        store.change_payload(item['id'], query.from_user.id, {'collective_id': int(collective['id']),
                                                             'collective_name': collective['name']})
        notice = 'Раздел Wiki создан и выбран. Проверьте статью перед публикацией.'
        if not collective.get('owner_access_confirmed', True):
            notice += ' Доступ владельца в Nextcloud не подтверждён; администратору нужно проверить участников раздела.'
        await query.message.answer(notice)
        changed = store.get_item(item['id'], query.from_user.id)
        await query.message.answer(_item_text(changed), reply_markup=_item_buttons(changed), parse_mode=None)
    except (ValueError, nc.NextcloudError) as exc:
        await query.message.answer(str(exc) + ' Откройте выбор раздела и проверьте список.',
                                   reply_markup=_markup([[_button('Выбрать раздел Wiki', f'r:collectives:{item["id"]}')]]))
    except Exception:
        logging.exception('Wiki section creation result is unconfirmed; do not repeat automatically')
        await query.message.answer('Результат создания раздела не подтверждён. Проверьте список разделов перед повтором.')


@router.callback_query(F.data.startswith('r:createdest:'))
async def create_destination_callback(query: CallbackQuery) -> None:
    parts = query.data.split(':')
    if len(parts) != 5 or parts[4] not in {'board','stack'}:
        await query.answer('Откройте предложение заново.')
        return
    item = _owned(query, parts[2])
    if not item or item['kind'] != 'task' or item['status'] != 'pending' or not query.message:
        await query.answer('Предложение недоступно.', show_alert=True)
        return
    preview = store.claim_special_edit(query.from_user.id, item['id'], parts[3], '_create_' + parts[4])
    if not isinstance(preview, dict):
        await query.answer('Подтверждение истекло или уже использовано.', show_alert=True)
        return
    if parts[4] == 'stack' and preview['board_id'] != item['payload'].get('board_id'):
        await query.answer('Доска изменилась. Откройте создание колонки заново.', show_alert=True)
        return
    await query.answer('Создаю…')
    try:
        if parts[4] == 'board':
            board = await nc.create_board(preview['name'])
            changes = {'board_id': int(board['id']), 'board_name': board.get('title') or preview['name'],
                       'stack_id': None, 'stack_name': None, 'assignee_uid': None,
                       'assignee_name': None, 'assignee_resolved': bool(item['payload'].get('assignee_custom')) or not bool(item['payload'].get('assignee'))}
            store.change_payload(item['id'], query.from_user.id, changes)
            board_id = int(board['id'])
            notice = 'Доска создана.'
            if not board.get('owner_access_confirmed', True):
                notice += ' Доступ владельцу не подтвердился; проверьте его в Nextcloud.'
            await query.message.answer(notice)
            stack = await nc.create_stack(board_id, 'Входящие')
        else:
            stack = await nc.create_stack(int(preview['board_id']), preview['name'])
        if not store.change_payload(item['id'], query.from_user.id, {'stack_id':int(stack['id']), 'stack_name':str(stack.get('title') or preview['name'])}):
            raise RuntimeError('Draft no longer pending')
        changed = store.get_item(item['id'], query.from_user.id)
        changed = await _resolve_assignee(changed, query.from_user.id)
        await query.message.answer('Колонка создана и выбрана.\n\n' + _item_text(changed), reply_markup=_item_buttons(changed))
    except Exception:
        logging.warning('Destination creation outcome not confirmed; confirmation consumed')
        await query.message.answer('Создание не подтверждено. Обновите список досок и колонок и проверьте результат перед повтором.', reply_markup=_item_buttons(store.get_item(item['id'], query.from_user.id)))


@router.callback_query(F.data.startswith("r:newstack:"))
async def new_stack_callback(query: CallbackQuery) -> None:
    await _request_special_input(
        query, query.data.split(":", 2)[2], "_create_stack",
        "Напишите название новой колонки на выбранной доске.",
    )


@router.callback_query(F.data.startswith("r:usercustom:"))
async def custom_user_callback(query: CallbackQuery) -> None:
    await query.answer("Откройте карточку и выберите исполнителя на доске.", show_alert=True)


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
        selected_board = next(board for board in boards if int(board["id"]) == int(board_id))
        changed_board = item['payload'].get('board_id') != int(board_id)
        changes = {
            "board_id": int(board_id),
            "board_name": str(selected_board.get("title") or board_id),
            "clarification": _updated_clarification(item["payload"], "board"),
            "board_title": selected_board["title"],
        }
        if changed_board:
            changes.update(stack_id=None, stack_name=None, stack_title=None,
                           assignee_uid=None, assignee_name=None,
                           assignee_resolved=bool(item['payload'].get('assignee_custom')) or not bool(item['payload'].get('assignee')))
        store.change_payload(item_id, query.from_user.id, changes)
        changed = await _resolve_assignee(store.get_item(item_id, query.from_user.id), query.from_user.id)
        if changed['payload'].get('stack') and changed['payload'].get('stack_id'):
            await query.message.answer(_item_text(changed), reply_markup=_item_buttons(changed), parse_mode=None)
            return
        await _choices(query, item_id, 'stacks', acknowledge=False)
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
        await _resolve_assignee(store.get_item(item_id, query.from_user.id), query.from_user.id)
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
    if index == 'keep':
        await query.answer("Откройте карточку и выберите исполнителя на доске.", show_alert=True)
        return
    await query.answer()
    if index == 'none':
        uid = None
        name = None
    else:
        try:
            choice = store.consume_object_choice(index, item_id, query.from_user.id, 'user')
            if not choice or choice['board_id'] != item['payload'].get('board_id'):
                await query.message.answer('Список устарел. Откройте выбор исполнителя заново.')
                return
            users = await nc.list_board_users(int(item["payload"]["board_id"]))
            selected = next(user for user in users if user['uid'] == choice['uid'])
            uid = selected['uid']
            name = selected.get('displayname') or uid
        except (StopIteration, ValueError, IndexError, KeyError, TypeError, nc.NextcloudError):
            await query.message.answer("Список участников изменился; откройте выбор заново.")
            return
    if not store.change_payload(item_id, query.from_user.id, {"assignee_uid": uid, "assignee_custom": None,
                                                               "assignee_name": name, "assignee_resolved": True},
                                expected_payload=item['payload']):
        await query.message.answer('Карточка изменилась. Откройте её заново.')
        return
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
            "collective_id": int(selected["id"]), "collective_name": selected["name"], "automatic_collective": False,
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
        choice = store.consume_object_choice(index, item_id, query.from_user.id, 'calendar')
        if not choice:
            await query.message.answer('Список устарел. Откройте выбор календаря заново.')
            return
        calendars = await nc.list_calendars()
        selected = next(calendar for calendar in calendars if calendar['url_path'] == choice['url_path'])
        store.change_payload(item_id, query.from_user.id, {
            "calendar_url": selected["url_path"], "calendar_name": selected["name"],
            "event_input_errors": {k: v for k, v in (item['payload'].get('event_input_errors') or {}).items() if k != 'calendar'},
        })
        changed = _fill_event_default(store.get_item(item_id, query.from_user.id), query.from_user.id)
        await query.message.answer(_item_text(changed), reply_markup=_item_buttons(changed))
    except (StopIteration, KeyError, ValueError, IndexError, nc.NextcloudError):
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
        date_error = _task_date_error(item)
        if date_error:
            return date_error + ' Можно также явно выбрать «Без срока».'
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
        if payload.get("controllers_confirmed") is False:
            return "Выберите аккаунты контролирующих или подтвердите пустой список."
        if payload.get("controllers"):
            import task_schema
            try:
                controllers = task_schema.people(payload["controllers"])
                users = {u["uid"] for u in await nc.list_board_users(int(payload["board_id"]))}
                if any(p["uid"] not in users for p in controllers):
                    return "Контролирующий больше не имеет доступа к доске. Выберите его заново."
            except (ValueError, KeyError):
                return "Откройте выбор контролирующих заново."
    elif item["kind"] == "wiki":
        if not payload.get("collective_id"):
            return "Выберите раздел Wiki."
        if not str(payload.get("body") or "").strip():
            return "Добавьте текст статьи."
        collectives = await nc.list_collectives()
        if not any(int(c["id"]) == int(payload["collective_id"]) for c in collectives):
            return "Выбранный раздел Wiki недоступен боту."
    else:
        if payload.get('draft_origin') == 'local_event':
            from event_draft import problems
            missing = problems(payload)
            if missing:
                return "Уточните перед созданием: " + "; ".join(missing) + "."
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
        sources = await nc.resolve_source_links(item)
    except nc.NextcloudError as exc:
        return str(exc)
    if item['kind'] == 'wiki' and not sources:
        return 'Не найдены ссылки на исходную запись и расшифровку.'
    return None


@router.callback_query(F.data.startswith("r:links:"))
async def protocol_links_callback(query: CallbackQuery) -> None:
    item = _owned(query, query.data.split(":", 2)[2])
    if not item or item["kind"] != "wiki" or not query.message:
        await query.answer("Статья недоступна.", show_alert=True)
        return
    await query.answer()
    from protocol_links import stage
    try:
        await stage(query.message, query.from_user.id, item["id"])
    except ValueError as exc:
        await query.message.answer(str(exc))
    except Exception as exc:
        logging.warning("Protocol link preview unavailable (%s)", type(exc).__name__)
        await query.message.answer("Не удалось проверить статью, карточки или права. Откройте обновление связей позже.")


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
            if item["kind"] == "wiki" and not item.get("deleted_at"):
                from protocol_links import stage
                try:
                    await stage(query.message, query.from_user.id, item_id)
                except ValueError as exc:
                    await query.message.answer(str(exc))
                except Exception as exc:
                    logging.warning("Protocol link preview unavailable (%s)", type(exc).__name__)
                    await query.message.answer("Статья уже создана. Не удалось проверить обновление связей; попробуйте позже.")
            return
        await query.answer("Публикация уже выполнялась; повтор не разрешён", show_alert=True)
        return
    request = store.get_edit_request(query.from_user.id)
    if request and request['item_id'] == item_id:
        await query.answer('Сначала сохраните правку или отмените ввод.', show_alert=True)
        return
    await query.answer()
    try:
        previous = item['payload']
        item = await _prepare_item(item, query.from_user.id)
        if item['kind'] == 'event' and not previous.get('end') and item['payload'].get('duration_default'):
            await query.message.answer('Добавил длительность по умолчанию. Проверьте время встречи и подтвердите создание.\n\n'
                                       + _item_text(item), reply_markup=_item_buttons(item), parse_mode=None)
            return
        if item['kind'] == 'task' and any(previous.get(field) != item['payload'].get(field)
                                         for field in ('board_id', 'stack_id', 'due_date', 'assignee_uid')):
            await query.message.answer('Заполнил поля из поручения. Проверьте карточку и подтвердите создание.\n\n'
                                       + _item_text(item), reply_markup=_item_buttons(item), parse_mode=None)
            return
        problem = await _preflight(item)
    except Exception:
        logging.exception("Nextcloud preflight failed")
        await query.message.answer("Не удалось проверить права и место назначения в Nextcloud. Черновик сохранён; попробуйте позже.")
        return
    if problem:
        keyboard = None
        if item['kind'] == 'task' and item['payload'].get('board_id') and item['payload'].get('stack_id'):
            if _task_date_error(item):
                keyboard = _markup([[_button('Уточнить срок', f'r:dates:{item_id}')]])
            elif not item['payload'].get('assignee_resolved'):
                keyboard = _markup([[_button('Выбрать исполнителя', f'r:users:{item_id}')],
                                    _assignee_alternatives(item)])
        await query.message.answer(problem, reply_markup=keyboard)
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
        from protocol_links import offer_updates
        try:
            if updated['kind'] != 'task' or not await publish_project_article(
                    query.message, updated['draft_id'], query.from_user.id):
                await offer_updates(query.message, updated)
        except Exception as exc:
            logging.warning("Protocol link reminder unavailable (%s)", type(exc).__name__)
    except nc.SourceLinksUnavailable as exc:
        store.release_unstarted_publish(item_id,query.from_user.id)
        await query.message.answer(str(exc))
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
    text, keyboard = _review_list(store.list_items(item['draft_id'], query.from_user.id), item['draft_id'])
    await present(query, 'Предложение отклонено.\n\n' + text, keyboard)


from object_actions import router as object_actions_router
router.include_router(object_actions_router)
from task_role_ui import router as task_role_router
router.include_router(task_role_router)
