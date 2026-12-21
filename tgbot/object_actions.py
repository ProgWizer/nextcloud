"""Confirmed, durable edits and deletion of individual Nextcloud objects."""
import hashlib
import json
import logging
import os
import re
import xml.etree.ElementTree as ET
from urllib.parse import parse_qs, quote, urlparse

from aiogram import F, Router
from aiogram.types import CallbackQuery

import material_ui as ui
import nextcloud_objects as nc
import workflow_store as store

router = Router(name='object_actions')


def fingerprint(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def deck_resource(board_id, stack_id, card_id) -> dict:
    return {'type': 'task', 'board_id': int(board_id), 'stack_id': int(stack_id), 'card_id': int(card_id)}


def published_resource(item: dict) -> dict:
    if item['status'] != 'done' or item.get('deleted_at'):
        raise ValueError('Объект недоступен для удаления.')
    expected = urlparse(nc._public_url('/'))
    actual = urlparse((item.get('resource_url') or '').split(' (UID:', 1)[0])
    def origin(value):
        return value.scheme, value.hostname, value.port or (443 if value.scheme == 'https' else 80)
    if origin(actual) != origin(expected) or not actual.path.startswith(expected.path.rstrip('/') + '/apps/'):
        raise ValueError('Ссылка относится к другому адресу Nextcloud. Откройте актуальный объект в Nextcloud или через «Задачи в Deck».')
    payload = item['payload']
    if item['kind'] == 'task':
        match = re.search(r'#/board/(\d+)/card/(\d+)', item.get('resource_url') or '')
        if not match or int(match[1]) != int(payload['board_id']):
            raise ValueError('Не удалось определить карточку. Откройте её через «Задачи в Deck».')
        return deck_resource(payload['board_id'], payload['stack_id'], match[2])
    if item['kind'] == 'wiki':
        values = parse_qs(urlparse(item.get('resource_url') or '').query).get('fileId', [])
        if len(values) != 1 or not values[0].isdigit():
            raise ValueError('Не удалось определить страницу. Откройте её в Nextcloud.')
        return {'type': 'wiki', 'collective_id': int(payload['collective_id']), 'page_id': int(values[0])}
    return {'type': 'event', 'calendar_url': str(payload['calendar_url']), 'item_id': item['id']}


async def snapshot(resource: dict) -> dict:
    if resource['type'] == 'task':
        boards = await nc.list_boards()
        if not any(int(b['id']) == resource['board_id'] for b in boards):
            raise ValueError('Нет права изменять эту доску. Откройте актуальный список.')
        card = await nc.get_card(resource['board_id'], resource['stack_id'], resource['card_id'])
        if card.get('deletedAt'):
            raise ValueError('Карточка уже удалена.')
        if card.get('stackId') is not None and int(card['stackId']) != resource['stack_id']:
            raise ValueError('Карточка перемещена. Откройте её в актуальной колонке.')
        version = {k: card.get(k) for k in ('id', 'title', 'description', 'duedate', 'done', 'archived', 'lastModified', 'stackId', 'assignedUsers', 'ETag')}
        return {'title': str(card.get('title') or 'Без названия'), 'version': fingerprint(version), 'card': card}
    if resource['type'] == 'wiki':
        collectives = await nc.list_collectives()
        if not any(int(c['id']) == resource['collective_id'] for c in collectives):
            raise ValueError('Нет права изменять этот раздел Wiki.')
        result = await nc._json('GET', f"{nc.COLLECTIVES_PATH}/collectives/{resource['collective_id']}/pages")
        pages = result.get('pages', []) if isinstance(result, dict) else []
        page = next((p for p in pages if int(p.get('id', -1)) == resource['page_id']), None)
        if not page or page.get('trashTimestamp'):
            raise ValueError('Страница уже удалена или недоступна.')
        if int(page.get('parentId', 0)) == 0 or any(int(p.get('parentId', -1)) == resource['page_id'] for p in pages):
            raise ValueError('Страница содержит раздел или вложенные страницы. Управляйте ими в Nextcloud.')
        return {'title': str(page.get('title') or 'Без названия'), 'version': fingerprint(page)}
    if resource['type'] != 'event':
        raise ValueError('Неизвестный тип объекта.')
    calendars = await nc.list_calendars(require_delete=True)
    if not any(c['url_path'] == resource['calendar_url'] for c in calendars):
        raise ValueError('Нет права изменять этот календарь.')
    if not re.fullmatch(r'[A-Za-z0-9_-]+', resource['item_id']):
        raise ValueError('Некорректный идентификатор события.')
    path = resource['calendar_url'] + quote('meeting-' + resource['item_id'] + '.ics', safe='')
    body = b'<d:propfind xmlns:d="DAV:"><d:prop><d:getetag/></d:prop></d:propfind>'
    _, raw = await nc._request('PROPFIND', path, data=body,
                              extra_headers={'Depth': '0', 'Content-Type': 'application/xml'}, expected=(207,))
    etag = ET.fromstring(raw).findtext('.//{DAV:}getetag')
    if not etag:
        raise ValueError('Не удалось проверить версию события.')
    return {'title': 'Созданная встреча в календаре', 'version': etag, 'path': path}


async def stage_deck_edit(message, user_id: int, resource: dict, changes: dict) -> None:
    current = await snapshot(resource)
    token = store.stage_object_action(user_id, 'edit', resource, {'version': current['version'], 'changes': changes})
    if not token:
        await message.answer('Предыдущая операция требует проверки. Обратитесь к администратору.', reply_markup=ui.help_keyboard())
        return
    field, value = next(iter(changes.items()))
    labels = {'title': 'Название', 'description': 'Описание', 'duedate': 'Срок', 'task_result': 'Результат'}
    if field == 'duedate':
        value = nc.format_due_date(value, timezone_name=os.getenv('MEETING_TIMEZONE', 'Europe/Moscow'))
    await message.answer(f"Предпросмотр правки карточки «{current['title']}»\n{labels[field]}: {value}\n\nСохранить изменение?",
                         reply_markup=ui.markup([[ui.button('Сохранить', f'o:confirm:{token}')],
                                                 [ui.button('Отменить', f'o:cancel:{token}')]]), parse_mode=None)


def allowed(query) -> bool:
    return bool(query.from_user and ui.authorized(query.from_user.id) and query.message)


@router.callback_query(F.data.startswith('o:'))
async def action_callback(query: CallbackQuery, *, recordings_only=False) -> None:
    if not allowed(query):
        await query.answer('Нет доступа.', show_alert=True)
        return
    parts, user_id = query.data.split(':'), query.from_user.id
    if len(parts) < 3:
        await query.answer('Откройте объект заново.')
        return
    action = parts[1]
    accepted_kinds = {'conference_recording', 'conference_import', 'telemost_recording',
                      'zoom_recording'} if recordings_only else None
    if action == 'cancel':
        if not store.cancel_object_action(parts[2], user_id, accepted_kinds=accepted_kinds):
            await query.answer('Действие недоступно или уже завершено.', show_alert=True)
            return
        await query.answer('Отменено.')
        await query.message.answer('Изменения не применены. Вернитесь к объекту или откройте список.', reply_markup=ui.help_keyboard())
        return
    if action == 'confirm':
        claimed = store.claim_object_action(parts[2], user_id, accepted_kinds=accepted_kinds)
        if not claimed:
            await query.answer('Подтверждение истекло или уже использовано. Откройте объект заново.', show_alert=True)
            return
        await query.answer('Проверяю объект…')
        if claimed['kind'] == 'protocol_links':
            from protocol_links import confirm
            await confirm(query, claimed, parts[2])
            return
        if claimed['kind'] == 'project_summary':
            from project_summary import confirm
            await confirm(query, claimed, parts[2])
            return
        if claimed['kind'] == 'conference_recording':
            from conference_ui import confirm
            await confirm(query, claimed, parts[2])
            return
        if claimed['kind'] == 'conference_import':
            from conference_ui import confirm_import
            await confirm_import(query, claimed, parts[2])
            return
        if claimed['kind'] == 'telemost_recording':
            from telemost_ui import confirm
            await confirm(query, claimed, parts[2])
            return
        if claimed['kind'] == 'zoom_recording':
            from zoom_ui import confirm
            await confirm(query, claimed, parts[2])
            return
        if claimed['kind'] == 'conference_attendance':
            from attendance_ui import confirm
            await confirm(query, claimed, parts[2])
            return
        if claimed['kind'] not in {'task_control', 'task_roles', 'edit', 'delete'}:
            store.finish_object_action(parts[2], 'cancelled')
            await query.message.answer('Действие больше не поддерживается. Откройте объект заново.')
            return
        try:
            current = await snapshot(claimed['resource'])
        except Exception:
            store.finish_object_action(parts[2], 'cancelled')
            await query.message.answer('Не удалось проверить объект и права. Изменения не применены. Откройте объект заново.', reply_markup=ui.help_keyboard())
            return
        if current['version'] != claimed['value']['version']:
            store.finish_object_action(parts[2], 'cancelled')
            await query.message.answer('Объект изменился после предпросмотра. Откройте его заново и повторно проверьте действие.', reply_markup=ui.help_keyboard())
            return
        resource = claimed['resource']
        write_started = False
        try:
            if claimed['kind'] == 'task_control':
                import identity
                import task_control
                import task_schema
                import personal_tasks
                uid = identity.credentials().uid
                if uid != claimed['value']['actor_uid']:
                    raise ValueError('Аккаунт подтверждающего изменился.')
                meta, changes = task_control.transition(current['card'], uid, claimed['value']['action'],
                                                         comment=claimed['value'].get('comment', ''))
                if claimed['value']['action'] == 'submit':
                    members = {p['uid'] for p in task_schema.people(await nc.list_board_users(resource['board_id']), limit=10_000)}
                    if any(p['uid'] not in members for p in meta['controllers']):
                        raise ValueError('Проверьте доступ контролирующих к проекту.')
                write_started = True
                await nc.update_card(resource['board_id'], resource['stack_id'], current['card'], changes, task_metadata=meta)
                saved = await nc.get_card(resource['board_id'], resource['stack_id'], resource['card_id'])
                _, _, saved_meta = task_schema.parse(saved.get('description'))
                if (not saved_meta or saved_meta.get('control') != meta['control']
                        or task_control.content_hash(saved, saved_meta) != meta['control']['content_hash']
                        or bool(saved.get('done')) != bool(changes['done'])):
                    raise ValueError('Сохранение результата контроля не подтверждено.')
                personal_tasks.record_control(parts[2], resource, uid, claimed['value']['action'], meta['control'])
                text = task_control.LABELS[meta['control']['state']] + '.'
            elif claimed['kind'] == 'task_roles':
                import task_schema
                board_id, stack_id = resource['board_id'], resource['stack_id']
                selected = task_schema.people(claimed['value']['controllers'])
                users = {p['uid']: p for p in task_schema.people(await nc.list_board_users(board_id), limit=10_000)}
                if any(p['uid'] not in users for p in selected):
                    store.finish_object_action(parts[2], 'cancelled')
                    await query.message.answer('Участник больше не имеет доступа к доске. Изменения не применены.')
                    return
                _, _, meta = task_schema.parse(current['card'].get('description'))
                boards, stacks = await nc.list_boards(), await nc.list_stacks(board_id)
                board = next(b for b in boards if int(b['id']) == board_id)
                stack = next(s for s in stacks if int(s['id']) == stack_id)
                meta = meta or task_schema.metadata()
                meta.update(project=str(board.get('title') or ''), stage=str(stack.get('title') or ''))
                meta['controllers'] = [users[p['uid']] for p in selected]
                write_started = True
                await nc.update_card(board_id, stack_id, current['card'], {}, task_metadata=meta)
                text = 'Контролирующие и таблица карточки сохранены.'
            elif claimed['kind'] == 'edit':
                write_started = True
                await nc.update_card(resource['board_id'], resource['stack_id'], current['card'], claimed['value']['changes'])
                text = 'Карточка обновлена.'
            elif resource['type'] == 'task':
                write_started = True
                await nc._request('DELETE', f"{nc.DECK_PATH}/boards/{resource['board_id']}/stacks/{resource['stack_id']}/cards/{resource['card_id']}", expected=(200, 204))
                text = 'Карточка удалена. Материалы встречи сохранены.'
            elif resource['type'] == 'wiki':
                write_started = True
                await nc._json('DELETE', f"{nc.COLLECTIVES_PATH}/collectives/{resource['collective_id']}/pages/{resource['page_id']}")
                text = 'Статья перемещена в корзину Wiki. Материалы встречи сохранены.'
            else:
                write_started = True
                await nc._request('DELETE', current['path'], extra_headers={'If-Match': current['version']}, expected=(204,))
                text = 'Событие удалено из календаря. Материалы встречи сохранены.'
        except Exception:
            if not write_started:
                store.finish_object_action(parts[2], 'cancelled')
                await query.message.answer('Не удалось проверить поля и участников доски. Изменения не отправлены. Откройте карточку заново.',
                                           reply_markup=ui.help_keyboard())
                return
            logging.warning('Object action outcome unconfirmed; automatic repeat blocked')
            store.finish_object_action(parts[2], 'attention')
            await query.message.answer('Результат операции не подтверждён. Проверьте объект в Nextcloud; повтор заблокирован до проверки администратором.', reply_markup=ui.help_keyboard())
            return
        store.finish_object_action(parts[2], 'done')
        await query.message.answer(text, reply_markup=ui.help_keyboard())
        return
    item_id = None
    try:
        if action == 'item' and len(parts) == 3:
            item = store.get_item(parts[2], user_id)
            if not item:
                raise ValueError('Объект недоступен.')
            resource, item_id = published_resource(item), item['id']
        elif action == 'deck' and len(parts) == 5:
            resource = deck_resource(*parts[2:])
        else:
            raise ValueError('Откройте объект заново.')
        current = await snapshot(resource)
        token = store.stage_object_action(user_id, 'delete', resource, {'version': current['version'], 'item_id': item_id})
        if not token:
            raise ValueError('Предыдущая операция требует проверки администратором.')
    except Exception as exc:
        await query.answer('Не удалось открыть действие.', show_alert=True)
        await query.message.answer(str(exc) if isinstance(exc, (ValueError, nc.NextcloudError)) else 'Объект недоступен. Откройте актуальный список.', reply_markup=ui.help_keyboard())
        return
    await query.answer()
    consequence = 'Событие будет удалено из календаря.' if resource['type'] == 'event' else 'Объект будет удалён из Nextcloud.'
    await query.message.answer(f"Удалить «{current['title']}»?\n\n{consequence}\nИсходные файлы встречи и история останутся. Подтверждение действует 10 минут.",
                              reply_markup=ui.markup([[ui.button('Да, удалить', f'o:confirm:{token}')],
                                                      [ui.button('Отменить', f'o:cancel:{token}')]]), parse_mode=None)
