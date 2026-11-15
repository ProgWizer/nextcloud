"""Preview, confirm and run local checks of a separate corrected meeting copy."""
import logging
import re
import os
import tempfile
import time
from pathlib import Path

from aiogram import F

import material_checks as checks
import material_ui as ui
import rich_ui
import workflow_store as store
from display_dates import moment
from local_check import check_copy
from moderation import ModerationResult


def preview(job, page=0):
    chunks = ui.pages(ui.visible_document(job["candidate"]))
    page = min(max(page, 0), len(chunks) - 1)
    title = 'Текст для повторной проверки'
    subtitle = f'Страница {page + 1} из {len(chunks)}'
    note = ('Проверка выполнится на сервере. Исходная расшифровка сохранится. '
            'Для подготовки протокола потребуется отдельное согласие после успешной проверки.')
    text = f'{title}\n{subtitle}\n\n{chunks[page]}\n\n{note}'
    nav = []
    if page:
        nav.append(ui.button('Назад', f'v:view:{job["id"]}:{page - 1}'))
    if page + 1 < len(chunks):
        nav.append(ui.button('Далее', f'v:view:{job["id"]}:{page + 1}'))
    rows = [nav] if nav else []
    if job["state"] == "preview":
        rows.append([ui.button('Проверить эту версию', f'v:run:{job["id"]}')])
    rows.append([ui.button('К материалу', f'v:cancel:{job["material_id"]}')])
    return text, ui.markup(rows), rich_ui.reading(title, subtitle, chunks[page], note=note)


async def receive_text(message, receipt):
    from miniapp_tools import running_in_cabinet
    user = message.from_user.id
    previous = checks.by_receipt(receipt, user)
    if previous:
        text, keyboard, html = preview(previous)
        await rich_ui.send(message, text, keyboard, html=html)
        return True
    request = checks.input_request(user)
    if not request:
        return False
    if time.time() - request["created_at"] > checks.PREVIEW_TTL:
        checks.clear_input(user)
        await message.answer('Время редактирования истекло. Откройте материал и выберите «Исправить текст».')
        return True
    job = checks.prepare(request["material_id"], user, message.text or "",
                         base_version=request["base_version"], receipt=receipt)
    if not job:
        await message.answer('Версия изменилась или текст пустой/слишком длинный. Откройте материал заново.')
        return True
    if running_in_cabinet.get():
        checks.clear_input(user)
    text, keyboard, html = preview(job)
    await rich_ui.send(message, text, keyboard, html=html)
    return True


def register(router, runner):
    @router.callback_query(F.data.startswith('v:'))
    async def callback(query):
        from miniapp_tools import running_in_cabinet
        cabinet = running_in_cabinet.get()
        if not query.from_user or not query.message or not ui.authorized(query.from_user.id):
            await query.answer('Нет доступа.', show_alert=True)
            return
        user = query.from_user.id
        parts = query.data.split(':')
        if len(parts) < 3:
            await query.answer('Откройте материал заново.')
            return
        action, ident = parts[1:3]
        if action == 'history':
            if not store.get_material(ident, user):
                await query.answer('Материал недоступен.', show_alert=True)
                return
            offset = int(parts[3]) if len(parts) == 4 and parts[3].isdigit() else 0
            saved = checks.history(ident, user, offset)
            rows = []
            versions = []
            states = {'preview': 'Предпросмотр', 'queued': 'В очереди', 'running': 'Проверяется',
                      'done': 'Проверено', 'failed': 'Нужно проверить'}
            for item in saved[:8]:
                date = moment(item['created_at'])
                state = states.get(item["state"], "Сохранено")
                versions.append((date, state))
                rows.append([ui.button(f'{date} · {state}', f'v:saved:{item["id"]}:0')])
            if offset:
                rows.append([ui.button('Назад', f'v:history:{ident}:{max(0, offset - 8)}')])
            if len(saved) > 8:
                rows.append([ui.button('Далее', f'v:history:{ident}:{offset + 8}')])
            rows.append([ui.button('К материалу', f'v:cancel:{ident}')])
            await query.answer()
            title = 'Версии проверки'
            text = title + ('\n\n' + '\n'.join(f'{date} · {state}' for date, state in versions)
                            if versions else '\n\nСохранённых версий пока нет.')
            html = (rich_ui.heading(title) + rich_ui.table(versions, ('Дата', 'Статус'))
                    if versions else rich_ui.screen(text))
            await ui.present(query, text, ui.markup(rows), html=html)
            return
        if action == 'edit':
            if not checks.begin_input(ident, user):
                await query.answer('Материал недоступен для исправления.', show_alert=True)
                return
            store.clear_edit_request(user)
            store.set_input_mode(user, None)
            if not cabinet:
                from review_ui import _deck_edit_requests
                _deck_edit_requests.pop(user, None)
            await query.answer()
            await query.message.answer('Пришлите полный исправленный текст одним сообщением. '
                                       'Перед проверкой покажу сохранённую версию. Отмена: /cancel.')
            return
        if action == 'cancel':
            item = store.get_material(ident, user)
            if not item:
                await query.answer('Материал недоступен.', show_alert=True)
                return
            if not cabinet:
                checks.clear_input(user)
            await query.answer()
            await ui.present(query, ui.material_text(item), ui.material_buttons(item))
            return
        if action == 'clean':
            job = checks.prepare(ident, user)
        else:
            job = checks.get(ident, user)
        if not job:
            await query.answer('Версия недоступна. Откройте материал заново.', show_alert=True)
            return
        if action == 'saved':
            chunks = ui.pages(ui.visible_document(job['result_text'] or job['candidate']))
            page = min(int(parts[3]) if len(parts) == 4 and parts[3].isdigit() else 0, len(chunks) - 1)
            rows = []
            nav = []
            if page:
                nav.append(ui.button('Назад', f'v:saved:{ident}:{page - 1}'))
            if page + 1 < len(chunks):
                nav.append(ui.button('Далее', f'v:saved:{ident}:{page + 1}'))
            if nav:
                rows.append(nav)
            if checks.eligible(store.get_material(job['material_id'], user)):
                rows.append([ui.button('Повторно проверить эту копию', f'v:reuse:{ident}')])
            rows.append([ui.button('К версиям', f'v:history:{job["material_id"]}:0')])
            await query.answer()
            title = 'Сохранённая версия'
            subtitle = f'{moment(job["created_at"])} · Страница {page + 1} из {len(chunks)}'
            await ui.present(query, f'{title}\n{subtitle}\n\n{chunks[page]}', ui.markup(rows),
                             html=rich_ui.reading(title, subtitle, chunks[page]))
            return
        if action == 'reuse':
            job = checks.prepare(job['material_id'], user, checks.body_of_copy(job['result_text'] or job['candidate']))
            if not job:
                await query.answer('Откройте материал заново.', show_alert=True)
                return
            action = 'view'
        if action == 'run':
            if not checks.enqueue(job['id'], user, 0 if cabinet else query.message.chat.id):
                await query.answer('Версия устарела или проверка уже принята. Откройте материал.', show_alert=True)
                return
            runner.wake.set()
            await query.answer('Проверка поставлена в очередь.')
            await ui.send_material(query.message, job['material_id'], user)
        elif action in {'clean', 'view'}:
            page = int(parts[3]) if len(parts) == 4 and parts[3].isdigit() else 0
            await query.answer()
            text, keyboard, html = preview(job, page)
            await ui.present(query, text, keyboard, html=html)
        else:
            await query.answer('Откройте материал заново.')


async def process(job, backend, messenger):
    """Called only under the shared ASR/moderator lock. No external generator."""
    checked = job['candidate']
    result = ModerationResult('review', (), 'unavailable')
    remote_name, error_code = '', None
    try:
        checked, result = await check_copy(backend, job['candidate'], job['source_name'])
        if not checks.record_result(job, checked, result):
            return
        # A unique versioned name cannot overwrite the original or an older copy.
        with tempfile.TemporaryDirectory(prefix='meeting-check-') as directory:
            document = Path(directory) / f'{job["material_id"]}_{job["id"]}.checked.md'
            document.write_text(checked, encoding='utf-8')
            material = store.get_material(job['material_id'], job['user_id'])
            storage_folder = material['storage_folder'] if material else ''
            if storage_folder:
                import identity
                import meeting_storage
                meeting_storage.require_service_account()
                with store._connect() as db:
                    version = db.execute("""SELECT count(*) FROM material_checks
                        WHERE material_id=? AND rowid <= (SELECT rowid FROM material_checks WHERE id=?)""",
                                         (job['material_id'], job['id'])).fetchone()[0]
                remote_name = f'Проверенная расшифровка — версия {version + 1}.md'
                with identity.service_scope():
                    await backend.upload_to_nextcloud(document, meeting_storage.artifact_folder(storage_folder, remote_name),
                                                      remote_name=remote_name)
            else:
                await backend.upload_to_nextcloud(document, os.getenv('NEXTCLOUD_PROCESSED_FOLDER', 'Выгрузка встреч'))
                remote_name = document.name
    except Exception as exc:
        error_code = 'review_save'
        logging.warning('Corrected copy remains blocked (%s)', type(exc).__name__)
    applied = checks.finish(job, checked, result, checked_name=remote_name, error_code=error_code)
    if applied:
        item = store.get_material(job['material_id'], job['user_id'])
        if error_code:
            summary = "Не удалось сохранить результат проверки. Попробуйте ещё раз."
        elif item["status"] == "passed":
            summary = "Текст прошёл проверку."
        else:
            summary = "Текст всё ещё требует внимания."
        before, after = job["candidate"].splitlines(), checked.splitlines()
        if before == after:
            summary += "\nТекст этой версии не изменился."
        elif len(before) == len(after):
            changes = []
            for number, (old, new) in enumerate(zip(before, after), 1):
                if old != new:
                    stamp = re.match(r"- \*\*([\d:.]+)[–-]", old)
                    changes.append(stamp[1].split(".")[0] if stamp else f"строка {number}")
            summary += "\nИзменены фрагменты: " + ", ".join(changes[:10])
            if len(changes) > 10:
                summary += f" и ещё {len(changes) - 10}."
        else:
            summary += "\nТекст изменился. Сравните копии в разделе «Версии проверки»."
        await messenger.answer(summary + "\n\n" + ui.material_text(item),
                               reply_markup=ui.material_buttons(item), parse_mode=None)
