"""Intake orchestration; transport and model helpers are injected by the app."""
import asyncio
import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime
import rich_ui
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram import F
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, Message

import material_ui as ui
import workflow_store as store
import media_jobs as jobs
import material_checks
from media_runner import MediaRunner
from card_draft import draft_from_text
from openai_pipeline import InvalidOpenAIKey, UnsupportedOpenAIRegion


def register(router, backend, *, recordings_only=False):
    """Register lightweight phone workflows without loading a second heavy model."""
    ui.reprocess_handler = backend.reprocess_command

    @asynccontextmanager
    async def stage_status(status, label, keyboard=None):
        started = time.monotonic()
        async def heartbeat():
            while True:
                await asyncio.sleep(25)
                elapsed = int(time.monotonic()-started)
                try:
                    await status.edit_text(f'{label}\nПрошло {elapsed} сек. К этому сообщению можно вернуться позже.', reply_markup=keyboard)
                except Exception:
                    logging.warning('Could not update progress message')
        task = asyncio.create_task(heartbeat())
        try:
            try:
                await status.edit_text(label, reply_markup=keyboard)
            except Exception:
                logging.debug('Could not refresh the initial progress message')
            yield
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def reject_access(message):
        await message.answer('Доступ пока не настроен. Откройте /start и передайте свой Telegram ID администратору.')

    @router.callback_query(F.data.regexp(r"^br:(summary|tasks):[A-Za-z0-9_-]{12}:[a-f0-9]{24}$"))
    async def confirm_bitrix_review(query: CallbackQuery):
        await query.answer("Откройте личный чат с «Транскрибатором» в Битрикс24.", show_alert=True)

    @router.message(CommandStart())
    async def start_handler(message: Message, command: CommandObject):
        if not backend.is_allowed(message):
            await message.answer(f'Для доступа передайте администратору свой Telegram ID: {message.from_user.id if message.from_user else "—"}.')
            return
        review = re.fullmatch(r"br_(kb|summary|tasks)_([A-Za-z0-9_-]{12})", command.args or "")
        if review:
            if message.chat.type == "private" and message.chat.id == message.from_user.id:
                await message.answer("Действия с итогами доступны в личном чате с «Транскрибатором» в Битрикс24.")
            return
        project = re.fullmatch(r"project-recordings_([1-9][0-9]{0,11})", command.args or "")
        if project:
            import identity
            from identity_ui import show
            from project_ui import recordings
            try:
                await identity.validate_current()
            except identity.IdentityError:
                await show(message, message.from_user.id)
                return
            try:
                await recordings(message, int(project[1]))
            except Exception as exc:
                logging.warning("Project recordings link unavailable (%s)", type(exc).__name__)
                await message.answer("Проект или его записи сейчас недоступны.")
            return
        if not recordings_only and ui.cabinet_url() and command.args:
            user = message.from_user.id
            if command.args == "cabinet-account":
                from identity_ui import show
                await show(message, user)
                return
            match = re.fullmatch(r"cabinet-record_([A-Za-z0-9_-]{12})", command.args)
            if match:
                import identity
                try:
                    await identity.validate_current()
                except Exception:
                    from identity_ui import show
                    await show(message, user)
                    return
                item = store.get_material(match[1], user)
                if item and item["kind"] == "meeting":
                    await ui.send_material(message, match[1], user)
                else:
                    await message.answer("Эта встреча недоступна.")
                return
        ui.reset_input(message.from_user.id)
        await rich_ui.send(message, ui.home_text(), ui.menu_keyboard())

    @router.message(Command("cabinet"))
    async def cabinet_handler(message: Message):
        if not backend.is_allowed(message):
            await reject_access(message)
            return
        if recordings_only:
            await message.answer('Записи и протоколы доступны здесь, в «Моих материалах».')
            return
        keyboard = ui.cabinet_keyboard()
        if ui.cabinet_paused():
            text = "Кабинет временно закрыт. Расшифровки и протоколы доступны в чате."
        else:
            text = "Кабинет транскрибатора" if keyboard else "Кабинет пока не подключён."
        await message.answer(text, reply_markup=keyboard)

    @router.message(Command('help'))
    async def help_handler(message: Message):
        await rich_ui.send(message, "Помощь\n\n" + ui.help_text(),
                           ui.help_keyboard() if backend.is_allowed(message) else None)

    @router.message(Command('status'))
    async def status_handler(message: Message):
        if not backend.is_allowed(message):
            await reject_access(message)
            return
        await message.answer('Диагностика\nДоступ разрешён.\n'
                             f'Ваш Telegram ID: {message.from_user.id}\n'
                             f'Генератор протокола: {"настроен" if os.getenv("OPENAI_API_KEY","").strip() else "не настроен"}.\n'
                             'Это проверка конфигурации, а не доступности сервисов.')

    @router.message(Command('cancel'))
    async def cancel_handler(message: Message):
        if not backend.is_allowed(message):
            await reject_access(message)
            return
        store.clear_edit_request(message.from_user.id)
        material_checks.clear_input(message.from_user.id)
        from review_ui import _deck_edit_requests
        _deck_edit_requests.pop(message.from_user.id,None)
        store.set_input_mode(message.from_user.id,None)
        await message.answer('Ввод отменён. Сохранённые материалы остались.',reply_markup=ui.menu_keyboard())
        store.cancel_ready_actions(message.from_user.id)

    @router.message(Command('event'))
    async def event_command(message: Message):
        if not backend.is_allowed(message):
            await reject_access(message)
            return
        if recordings_only:
            await message.answer('Этот бот принимает записи и ссылки на встречи.')
            return
        user = message.from_user.id
        from miniapp_tools import cabinet_submission
        submission = cabinet_submission.get()
        if submission:
            await accept_event(message, message.text.split(maxsplit=1)[1].strip(), submission)
            return
        store.clear_edit_request(user)
        store.cancel_ready_actions(user)
        material_checks.clear_input(user)
        from review_ui import _deck_edit_requests
        _deck_edit_requests.pop(user, None)
        store.set_input_mode(user, 'event')
        parts = (message.text or '').split(maxsplit=1)
        text = parts[1].strip() if len(parts) > 1 else ''
        if not text:
            await ui.begin_input(message, user, 'event')
            return
        await accept_event(message, text)

    ui.diagnostics_handler = status_handler
    ui.cancel_handler = cancel_handler

    @router.message(F.text.in_(ui.MENU_LABELS))
    async def menu_handler(message: Message):
        if not backend.is_allowed(message):
            await reject_access(message)
            return
        user = message.from_user.id
        ui.reset_input(user)
        if recordings_only and message.text not in {
            ui.MATERIALS, ui.TRANSCRIPTS, ui.RECORDINGS, ui.MAIN_MENU, ui.MORE, ui.HELP, ui.HOME,
        }:
            await rich_ui.send(message, ui.home_text(), ui.menu_keyboard())
            return
        if message.text == ui.MATERIALS:
            await ui.history(message,user)
        elif message.text == ui.TRANSCRIPTS:
            await ui.history(message, user, transcripts=True)
        elif message.text == ui.RECORDINGS:
            if os.getenv('TELEMOST_SPOOL'):
                from telemost_ui import listing
                await listing(message, user, compact=True)
            else:
                await message.answer('Запись по ссылке сейчас недоступна.',
                                     reply_markup=ui.markup([[ui.button('В главное меню', 'm:home')]]))
        elif message.text in {ui.MAIN_MENU, ui.MORE, ui.TASKS}:
            text, keyboard = ui.section('tasks' if message.text == ui.TASKS else 'more')
            await rich_ui.send(message, text, keyboard)
        elif message.text == ui.HELP:
            await rich_ui.send(message, "Помощь\n\n" + ui.help_text(), ui.help_keyboard())
        elif message.text == ui.CARD:
            await ui.begin_input(message, user, 'card')
        elif message.text == ui.MEETING:
            await ui.begin_input(message, user, 'meeting')
        elif message.text == ui.EVENT:
            await ui.begin_input(message, user, 'event')
        elif message.text in {'Встречи сегодня', 'Свободное время'}:
            from calendar_ui import entry
            await entry(message, user, 'free' if message.text == 'Свободное время' else 'agenda')
        elif message.text == 'Спросить Wiki':
            from wiki_ui import begin
            await begin(message, user)
        else:
            await rich_ui.send(message, ui.home_text(), ui.menu_keyboard())

    async def check_material(material_id, user_id, raw_text, source_name):
        store.update_material(material_id,user_id,status='checking',raw_text=raw_text)
        from local_check import check_copy
        import moderation_checkpoint
        with moderation_checkpoint.scope(user_id, material_id):
            checked, result = await check_copy(backend, raw_text, source_name)
        store.update_material(material_id,user_id,status='saving',checked_text=checked,policy_hash=result.policy_hash,
                              transcript_name='',checked_name='',cloud_saved=0,cloud_access=0,
                              failure_stage=getattr(result,'error_code','') or None)
        return checked, result.status

    async def save_local_card(material_id,user_id,text,*,segments=None):
        material = store.get_material(material_id,user_id)
        from datetime import datetime, timezone
        reference = datetime.fromtimestamp(material['created_at'],timezone.utc)
        if segments:
            from voice_draft import draft_from_voice
            draft = draft_from_voice(segments, reference=reference)
        else:
            draft = draft_from_text(text, reference=reference)
        raw = material['raw_text']
        draft_id = store.save_draft(user_id,material.get('transcript_name') or material['source_name'],raw,draft,
                                    source_recording_name=material.get('recording_name'),
                                    source_kind='text' if material['kind']=='text_card' else 'voice',
                                    material_id=material_id)
        return draft_id

    async def persist_texts(directory, stamp, original_filename, raw, checked, material_id, user, recording_saved):
        saved = recording_saved
        import meeting_storage
        import identity
        material = store.get_material(material_id, user)
        storage_folder = material['storage_folder'] if material else ''
        if not storage_folder and material and not any(material[key] for key in ('recording_name', 'transcript_name', 'checked_name')):
            storage_folder = await meeting_storage.reserve_recording(material_id, user)
        for suffix, content, folder in [('.md', raw, os.getenv('NEXTCLOUD_RAW_FOLDER', 'Транскрибация встреч')),
                                       ('.checked.md', checked, os.getenv('NEXTCLOUD_PROCESSED_FOLDER', 'Выгрузка встреч'))]:
            document = directory / f'{stamp}_{backend.safe_stem(original_filename)}{suffix}'
            document.write_text(content, encoding='utf-8')
            try:
                if storage_folder:
                    meeting_storage.require_service_account()
                    name = 'Расшифровка.md' if suffix == '.md' else 'Проверенная расшифровка.md'
                    with identity.service_scope():
                        await backend.upload_to_nextcloud(document, meeting_storage.artifact_folder(storage_folder, name),
                                                          remote_name=name)
                else:
                    await backend.upload_to_nextcloud(document, folder)
                    name = document.name
                field = 'transcript_name' if suffix == '.md' else 'checked_name'
                store.update_material(material_id, user, **{field: name})
            except Exception as exc:
                saved = False
                logging.warning('Archive material=%s file=%s error=%s HTTP=%s',
                                material_id, suffix, type(exc).__name__, getattr(exc,'status',None))
        access = False
        if saved and storage_folder:
            try:
                import project_file_access
                actor = identity.credentials()
                board_id = meeting_storage.project_for(material_id)
                import bitrix_access
                import web_access
                scoped = material['kind']=='meeting' and web_access.enabled() and web_access.meeting_mode(material)!='legacy'
                if scoped or bitrix_access.private_folder(storage_folder):
                    access = await bitrix_access.sync(store.get_material(material_id, user), actor.uid)
                elif meeting_storage.department_storage(storage_folder):
                    access = await project_file_access.recording_access(storage_folder, actor.uid, grant=True)
                elif board_id:
                    access = await project_file_access.sync(actor.base, board_id, storage_folder.rsplit('/Встречи/', 1)[0], user)
                else:
                    access = await project_file_access.share_inbox(storage_folder, actor.uid)
            except Exception:
                logging.warning('Project file access deferred')
        elif saved:
            import nextcloud_objects as nc
            try:
                for key, default in [('NEXTCLOUD_RECORDINGS_FOLDER', 'Записи встреч'),
                                     ('NEXTCLOUD_RAW_FOLDER', 'Транскрибация встреч'),
                                     ('NEXTCLOUD_PROCESSED_FOLDER', 'Выгрузка встреч')]:
                    await nc.ensure_source_access(os.getenv(key, default))
                access = True
            except Exception:
                logging.warning('Source files saved, but owner access not confirmed')
        return saved, access

    @router.message(F.text)
    async def text_handler(message: Message):
        text = message.text or ''
        if recordings_only:
            if not backend.is_allowed(message):
                await reject_access(message)
                return
            from protocol_edit import receive
            if not text.startswith('/') and await receive(message, text):
                return
            from telegram_receipts import text_key
            from material_check_ui import receive_text
            if not text.startswith('/') and await receive_text(message, text_key(message,message.from_user.id)):
                return
            await message.answer('Пришлите ссылку на встречу, аудио или видео.', reply_markup=ui.menu_keyboard())
            return
        if text.startswith('/') and text.split()[0].split('@')[0] != '/task':
            raise SkipHandler()
        if not backend.is_allowed(message):
            await reject_access(message)
            return
        from telegram_receipts import text_key
        from miniapp_tools import cabinet_submission
        submission = cabinet_submission.get()
        if submission:
            user, text = message.from_user.id, message.text.split(maxsplit=1)[1].strip()
            material, _ = store.admit_text(user, submission, text)
            if material["raw_text"] != text:
                await message.answer("Запрос уже был использован для другого черновика.")
                return
            await create_text_card(message, material["id"], user)
            return
        if text.startswith('/') and len(text.split(maxsplit=1)) == 1:
            user = message.from_user.id
            ui.reset_input(user)
            await ui.begin_input(message, user, 'card')
            return
        submission_key = text_key(message,message.from_user.id)
        from report_ui import consume_text as receive_direction
        if await receive_direction(message):
            return
        from personal_task_ui import consume_text
        if await consume_text(message):
            return
        from calendar_ui import consume_text as receive_calendar_input
        if await receive_calendar_input(message):
            return
        from wiki_ui import consume_text as receive_wiki_question
        if await receive_wiki_question(message):
            return
        from material_check_ui import receive_text
        if await receive_text(message, submission_key):
            return
        previous = store.text_by_receipt(message.from_user.id,submission_key)
        if previous:
            if store.is_text_event(previous) and not previous['draft_id']:
                await create_text_event(message, previous)
                return
            await message.answer(ui.material_text(previous),reply_markup=ui.material_buttons(previous),parse_mode=None)
            return
        if store.get_edit_request(message.from_user.id):
            raise SkipHandler()
        from review_ui import _deck_edit_requests
        if message.from_user.id in _deck_edit_requests:
            raise SkipHandler()
        user, text = message.from_user.id, (message.text or '').strip()
        if text.startswith('/task'):
            text = text.partition(' ')[2].strip()
            store.set_input_mode(user,'card')
        if not text or len(text)>12_000:
            await message.answer('Пришлите поручение длиной до 12 000 символов.')
            return
        if store.get_input_mode(user) == 'meeting':
            await message.answer('Для встречи нужен аудио или видеофайл. Для текста нажмите «Создать карточку».')
            return
        if store.get_input_mode(user) == 'event':
            await accept_event(message, text)
            return
        material, created = store.admit_text(user,submission_key,text,received_at=int(message.date.timestamp()))
        material_id = material['id']
        if store.get_input_mode(user) != 'card':
            await message.answer('Создать карточку из этого текста?',reply_markup=ui.markup([
                [ui.button('Создать черновик',f't:card:{material_id}')],[ui.button('Меню','m:home')]]))
            return
        await create_text_card(message,material_id,user)

    async def accept_event(message, text, submission=None):
        if not text or len(text) > 12000:
            await message.answer('Пришлите запрос длиной от 1 до 12000 символов.')
            return
        from telegram_receipts import text_key
        material, _ = store.admit_text(message.from_user.id, submission or text_key(message, message.from_user.id),
                                      text, kind='text_event', received_at=int(message.date.timestamp()))
        if not store.is_text_event(material):
            await message.answer('Это сообщение уже сохранено как поручение. Для события отправьте новый запрос.')
            return
        if submission and material["raw_text"] != text:
            await message.answer("Запрос уже был использован для другого черновика.")
            return
        await create_text_event(message, material)

    async def create_text_event(message, material):
        from event_draft import draft_from_text as event_from_text
        from review_ui import send_review_intro
        user = material['user_id']
        if not material['draft_id']:
            # Relative dates refer to reception, including recovery after a restart.
            reference = datetime.fromtimestamp(material['created_at'], ZoneInfo(os.getenv('MEETING_TIMEZONE', 'Europe/Moscow')))
            draft = event_from_text(material['raw_text'], reference=reference)
            draft_id = store.save_draft(user, material['source_name'], material['raw_text'], draft,
                                        source_kind='text', material_id=material['id'])
        else:
            draft_id = material['draft_id']
        from miniapp_tools import cabinet_submission
        if not cabinet_submission.get():
            store.set_input_mode(user, None)
        await send_review_intro(message, draft_id, user)

    @router.callback_query(F.data.startswith('t:event:'))
    async def text_event_callback(query: CallbackQuery):
        if recordings_only:
            await query.answer('Действие недоступно в транскрибаторе.', show_alert=True)
            return
        if not query.from_user or not ui.authorized(query.from_user.id) or not query.message:
            return
        material = store.get_material(query.data.split(':', 2)[2], query.from_user.id)
        if not store.is_text_event(material):
            await query.answer('Событие недоступно.', show_alert=True)
            return
        await query.answer()
        await create_text_event(query.message, material)

    async def create_text_card(message,material_id,user):
        item = store.get_material(material_id,user)
        if not item or item['kind']!='text_card' or store.is_text_event(item):
            return
        if not item['draft_id']:
            draft_id = await save_local_card(material_id,user,item['raw_text'])
        else:
            draft_id = item['draft_id']
        from miniapp_tools import cabinet_submission
        if not cabinet_submission.get():
            store.set_input_mode(user,None)
        from review_ui import send_review_intro
        await send_review_intro(message,draft_id,user)

    @router.callback_query(F.data.startswith('t:card:'))
    async def text_card_callback(query: CallbackQuery):
        if recordings_only:
            await query.answer('Действие недоступно в транскрибаторе.', show_alert=True)
            return
        if not query.from_user or not ui.authorized(query.from_user.id) or not query.message:
            await query.answer('Нет доступа.',show_alert=True)
            return
        material_id = query.data.split(':',2)[2]
        if not store.get_material(material_id,query.from_user.id):
            await query.answer('Материал недоступен.',show_alert=True)
            return
        await query.answer()
        await create_text_card(query.message,material_id,query.from_user.id)

    @router.callback_query(F.data.regexp(r'^gpt2?:'))
    async def approve_gpt_handler(query: CallbackQuery):
        if not query.from_user or not ui.authorized(query.from_user.id) or not query.message:
            await query.answer('Нет доступа.',show_alert=True)
            return
        parts = query.data.split(':')
        if len(parts)!=3:
            await query.answer('Откройте встречу через «Мои материалы» и подтвердите заново.',show_alert=True)
            return
        material = store.get_material(parts[1],query.from_user.id)
        if parts[0] == 'gpt' and material and material['kind'] == 'meeting':
            await query.answer('Откройте встречу → «Другие действия» → «Создать суммаризацию».', show_alert=True)
            return
        if not material or not ui.manual_protocol_available(material):
            await query.answer('Протокол сейчас недоступен.', show_alert=True)
            return
        try:
            import telegram_protocol_jobs
            claimed = telegram_protocol_jobs.enqueue(parts[1],query.from_user.id,parts[2],query.message.chat.id)
        except store.MaterialNeedsLocalReview:
            await query.answer('В очищенной копии остались денежные суммы. Откройте встречу в «Моих материалах» '
                               'и нажмите «Проверить очищенный текст».', show_alert=True)
            return
        if not claimed:
            await query.answer('Подтверждение устарело или запрос уже выполнялся. Откройте итог встречи.',show_alert=True)
            return
        try:
            await query.answer('Суммаризация добавлена в очередь.')
        except Exception:
            logging.warning('Could not display summary progress')
        media_runner.wake.set()

    async def generate_protocol(claimed, channel):
        import stage_metrics
        stage_metrics.begin(claimed['user_id'],claimed['id'],'protocol')
        try:
            return await _generate_protocol_body(claimed,channel)
        finally:
            saved=store.get_material(claimed['id'],claimed['user_id'])
            stage_metrics.end(claimed['user_id'],claimed['id'],'protocol','done' if saved and saved['generation_state']=='done' else 'error')

    async def _generate_protocol_body(claimed, channel):
        user = claimed['user_id']
        progress = None
        try:
            progress = await channel.answer('Суммаризация запущена.')
        except Exception:
            logging.warning('Could not display summary progress')
        try:
            if progress is not None:
                async with stage_status(progress,'Готовлю протокол…'):
                    import web_templates
                    draft,usage = await web_templates.generate(backend,claimed)
            else:
                import web_templates
                draft,usage = await web_templates.generate(backend,claimed)
            if recordings_only:
                from openai_pipeline import render_recording_summary
                markdown = render_recording_summary(draft)
            else:
                markdown = backend.render_draft_markdown(draft,usage)
            publication = draft
            if recordings_only:
                publication = draft | {'tasks': [], 'calendar_events': [], 'wiki_draft': {
                    'title': ui.source_label(claimed) + ' — ' + ui.moment(claimed['created_at']),
                    'body': 'Файлы встречи в Nextcloud.',
                }}
            draft_id = store.save_draft(user,claimed['source_name'],claimed['checked_text'],publication,
                                       source_recording_name=claimed.get('recording_name'))
            finished = store.finish_generation(claimed['id'],user,draft_id,markdown)
            protocol_saved = False
            if finished:
                import protocol_storage
                protocol_saved = await protocol_storage.sync_one(claimed['id'], user)
            if not finished:
                message = ('Не удалось закрепить протокол в записи встречи. Откройте материал и проверьте его; '
                           'повторный запрос к модели автоматически не выполняется.')
            elif protocol_saved:
                message = 'Протокол готов и сохранён в папке встречи Nextcloud.'
            else:
                message = 'Протокол готов. Сохранение в Nextcloud повторится автоматически.'
            try:
                if progress is not None:
                    await progress.edit_text(message)
                else:
                    await channel.answer(message)
            except Exception:
                logging.warning('Could not display summary result')
            if finished:
                from review_ui import publish_project_article
                try:
                    await publish_project_article(channel, draft_id, user)
                except Exception as exc:
                    logging.warning("Project Wiki notification unavailable (%s)", type(exc).__name__)
            try:
                await ui.send_material(channel,claimed['id'],user)
            except Exception:
                logging.warning('Could not display the saved meeting material')
            logging.info('Protocol completed: model=%s input_tokens=%s output_tokens=%s',usage.get('model'),usage.get('input_tokens'),usage.get('output_tokens'))
        except UnsupportedOpenAIRegion:
            logging.warning('OpenAI rejected protocol generation from the deployment region')
            store.generation_attention(claimed['id'],user,failure_stage='openai_region')
            await channel.answer(ui.PROTOCOL_REGION_UNAVAILABLE)
        except InvalidOpenAIKey:
            logging.warning('OpenAI rejected the configured API key')
            store.generation_attention(claimed['id'],user,failure_stage='openai_auth')
            await channel.answer(ui.PROTOCOL_KEY_UNAVAILABLE)
        except Exception:
            logging.exception('Protocol request failed; automatic repeat blocked')
            store.generation_attention(claimed['id'],user)
            await channel.answer('Не удалось подтвердить получение протокола. Расшифровка сохранена. '
                                     'Повторный внешний запрос заблокирован; администратор должен проверить результат.')

    backend.automatic_meeting_summary = recordings_only
    media_runner = MediaRunner(backend,stage_status,check_material,persist_texts,save_local_card)
    backend.generate_protocol = generate_protocol

    @router.message(F.document | F.audio | F.voice | F.video | F.video_note)
    async def media_handler(message: Message, bot, *, owner_id=None, attachment_override=None,
                            selected_mode=None, source_recording_name=None, upload_id=None, received_at=None):
        from miniapp_tools import running_in_cabinet
        cabinet = running_in_cabinet.get()
        if owner_id is None and not backend.is_allowed(message):
            await reject_access(message)
            return
        user = owner_id or message.from_user.id
        if user not in backend.allowed_user_ids():
            await reject_access(message)
            return
        if owner_id is None and message.document:
            from protocol_edit import receive_document

            if await receive_document(message, bot):
                return
        attachment = attachment_override or backend.get_attachment(message)
        if not attachment:
            await message.answer('Формат не поддерживается. Отправьте M4A, MP3, WAV, OGG, MP4, MOV, MKV или WEBM.')
            return
        chat_id = 0 if cabinet else getattr(getattr(message,'chat',None),'id',user)
        message_id = getattr(message,'message_id',None)
        message_date = getattr(message, 'date', None)
        if received_at is None and not upload_id and isinstance(message_date, datetime):
            received_at = int(message_date.timestamp())
        submission_key = (f'upload:{upload_id}' if upload_id else
                          f'telegram:{user}:{chat_id}:{message_id}' if isinstance(message_id,int) and not source_recording_name
                          else f'local:{user}:{secrets.token_urlsafe(12)}')
        if upload_id:
            upload = jobs.pending_upload(upload_id,user)
            if upload and upload.get('submission_key'):
                submission_key = upload['submission_key']
        previous = jobs.by_submission_key(user,submission_key)
        if previous:
            material = store.get_material(previous['material_id'],user)
            await message.answer(ui.material_text(material),reply_markup=ui.material_buttons(material),parse_mode=None)
            return
        from review_ui import _deck_edit_requests
        if not recordings_only and not cabinet and (store.get_edit_request(user) or user in _deck_edit_requests):
            await message.answer('Сначала сохраните правку или отправьте /cancel. Затем прикрепите запись.')
            return
        file_id,filename,file_size = attachment
        maximum = int(os.getenv('MAX_MEDIA_BYTES',str(500*1024*1024)))
        if file_size and file_size>maximum:
            await message.answer(f'Файл слишком большой. Максимум: {maximum//(1024*1024)} МБ.')
            return
        mode = 'meeting' if recordings_only else selected_mode or store.get_input_mode(user)
        if mode is None and any(getattr(message, field, None) for field in ('audio', 'video', 'document')):
            mode = 'meeting'
        if mode == 'event':
            await message.answer('Для отдельного события пришлите текст с названием, датой и временем. '
                                 'Чтобы расшифровать запись, нажмите «Отменить» и прикрепите файл заново.')
            return
        if mode is None:
            token = store.save_pending_upload(user,file_id,filename,file_size,submission_key=submission_key,
                                              received_at=received_at)
            await message.answer('Это запись встречи или голосовое поручение?',reply_markup=ui.markup([
                [ui.button('Создать задачу из голоса',f'u:card:{token}')],
                [ui.button('Расшифровать встречу',f'u:meeting:{token}')]]))
            return
        if mode not in {'card','meeting'}:
            return
        kind = 'voice_card' if mode=='card' else 'meeting'
        tz = ZoneInfo(os.getenv('MEETING_TIMEZONE','Europe/Moscow'))
        source_time = datetime.fromtimestamp(received_at, tz) if received_at is not None else datetime.now(tz)
        stamp = source_time.strftime('%Y-%m-%d_%H-%M-%S')
        stamp += '_' + secrets.token_hex(3)
        original_filename = filename
        if source_recording_name:
            prefix = re.match(r'^(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(?:_[0-9a-fA-F]{6})?)_', source_recording_name)
            if prefix:
                stamp,original_filename = prefix.group(1),source_recording_name[prefix.end():]
        caption = " ".join((getattr(message, 'caption', None) or "").split())[:160]
        source_name = caption if recordings_only and kind == 'meeting' and caption else filename
        try:
            job, created = jobs.enqueue(user,submission_key=submission_key,chat_id=chat_id,
                file_id=file_id,file_size=file_size,source_name=source_name,kind=kind,
                original_filename=original_filename,stamp=stamp,
                recording_target=source_recording_name or f'{stamp}_{backend.safe_filename(filename)}',
                source_recording_name=source_recording_name or '',upload_id=upload_id,clear_input=not cabinet,
                received_at=received_at)
        except jobs.QueueFull:
            await message.answer('Ваша очередь заполнена. Дождитесь обработки принятых записей и отправьте новую позже.')
            return
        if not job:
            await message.answer('Выбор уже завершён или устарел. Проверьте «Мои расшифровки» или «Черновики».')
            return
        if created:
            if cabinet:
                media_runner.wake.set()
                await message.answer("Запись в очереди. Статус доступен в разделе «Записи».")
            else:
                await media_runner.accept(job,message,bot)

    @router.callback_query(F.data.startswith('m:retry:'))
    async def retry_media_handler(query: CallbackQuery, bot):
        from miniapp_tools import running_in_cabinet
        cabinet = running_in_cabinet.get()
        parts = query.data.split(':')
        if (not query.from_user or not ui.authorized(query.from_user.id) or not query.message or len(parts)!=3):
            await query.answer('Нет доступа.',show_alert=True)
            return
        user = query.from_user.id
        if recordings_only:
            item = store.get_material(parts[2], user)
            if not item or item['kind'] != 'meeting':
                await query.answer('Запись недоступна.', show_alert=True)
                return
        if not jobs.retry(parts[2],user,cabinet=cabinet):
            await query.answer('Запись уже обрабатывается или продолжение недоступно.',show_alert=True)
            return
        await query.answer('Продолжаю обработку.')
        if cabinet:
            media_runner.wake.set()
            await query.message.answer("Запись снова в очереди. Статус доступен в разделе «Записи».")
            return
        job = jobs.get(parts[2],user)
        await media_runner.accept(job,query.message,bot)

    @router.callback_query(F.data.startswith('u:'))
    async def upload_choice_callback(query: CallbackQuery, bot):
        parts = query.data.split(':')
        if (not query.from_user or not ui.authorized(query.from_user.id) or not query.message
            or len(parts)!=3 or parts[1] not in {'card','meeting'}):
            await query.answer('Нет доступа.',show_alert=True)
            return
        if recordings_only and parts[1] != 'meeting':
            await query.answer('Поручения перенесены из транскрибатора.', show_alert=True)
            return
        if not recordings_only and store.get_edit_request(query.from_user.id):
            await query.answer('Сначала завершите редактирование карточки.',show_alert=True)
            return
        upload = jobs.pending_upload(parts[2],query.from_user.id)
        if not upload:
            await query.answer('Запись уже принята или выбор истёк. Проверьте «Мои материалы».',show_alert=True)
            return
        await media_handler(query.message,bot,owner_id=query.from_user.id,
                            attachment_override=(upload['file_id'],upload['filename'],upload['file_size']),selected_mode=parts[1],
                            upload_id=parts[2], received_at=upload['source_sent_at'] or upload['created_at'])
        # The durable queue is committed even if Telegram's callback has expired.
        try:
            await query.answer('Выбор принят.')
        except Exception as exc:
            logging.warning('Upload callback notification unavailable (%s)',type(exc).__name__)

    # Keep helpers exposed for narrow integration tests and operational diagnostics.
    from material_check_ui import register as register_checks
    register_checks(router, media_runner)
    backend.start_handler = start_handler
    backend.media_handler = media_handler
    backend.text_handler = text_handler
    backend.menu_handler = menu_handler
    backend.approve_gpt_handler = approve_gpt_handler
    backend.upload_choice_callback = upload_choice_callback
    backend.resume_media_jobs = media_runner.drain
    backend.serve_media_jobs = media_runner.serve
    backend.retry_media_handler = retry_media_handler
    backend.media_runner = media_runner
