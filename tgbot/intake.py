"""Intake orchestration; transport and model helpers are injected by the app."""
import asyncio
import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram import F
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, Message

import material_ui as ui
import workflow_store as store
import media_jobs as jobs
import material_checks
from media_runner import MediaRunner
from card_draft import draft_from_text
from openai_pipeline import InvalidOpenAIKey, UnsupportedOpenAIRegion


def register(router, backend):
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
                    await status.edit_text(f'{label}\nПрошло {elapsed} сек. Можно вернуться позже через «Мои материалы».', reply_markup=keyboard)
                except Exception:
                    logging.warning('Could not update progress message')
        task = asyncio.create_task(heartbeat())
        try:
            await status.edit_text(label, reply_markup=keyboard)
            yield
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def reject_access(message):
        await message.answer('Доступ пока не настроен. Откройте /start и передайте свой Telegram ID администратору.')

    @router.message(CommandStart())
    async def start_handler(message: Message):
        if not backend.is_allowed(message):
            await message.answer(f'Для доступа передайте администратору свой Telegram ID: {message.from_user.id if message.from_user else "—"}.')
            return
        store.clear_edit_request(message.from_user.id)
        material_checks.clear_input(message.from_user.id)
        store.cancel_ready_actions(message.from_user.id)
        from review_ui import _deck_edit_requests
        _deck_edit_requests.pop(message.from_user.id,None)
        store.set_input_mode(message.from_user.id,None)
        await message.answer(ui.home_text(),reply_markup=ui.menu_keyboard())

    @router.message(Command('help'))
    async def help_handler(message: Message):
        await message.answer(ui.help_text(),reply_markup=ui.help_keyboard() if backend.is_allowed(message) else None)

    @router.message(Command('status'))
    async def status_handler(message: Message):
        if not backend.is_allowed(message):
            await reject_access(message)
            return
        await message.answer('Диагностика\nДоступ разрешён.\n'
                             f'Ваш Telegram ID: {message.from_user.id}\n'
                             f'Локальная модель: {os.getenv("OLLAMA_MODEL","qwen3.5:4b-q4_K_M")}\n'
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

    EVENT_PROMPT = ('Новое событие\n\nПришлите название, дату, время и длительность. Например:\n'
                    'Обсуждение проекта; начало: завтра в 14:00; длительность: 45 минут; календарь: Работа.\n'
                    'Или отдельно: дата: 21.10.2026; время: 14:00.\n'
                    'Календарь выберите из доступных в черновике. Создание — после подтверждения. '
                    'Запись встречи не требуется.')

    @router.message(Command('event'))
    async def event_command(message: Message):
        if not backend.is_allowed(message):
            await reject_access(message)
            return
        user = message.from_user.id
        store.clear_edit_request(user)
        store.cancel_ready_actions(user)
        material_checks.clear_input(user)
        from review_ui import _deck_edit_requests
        _deck_edit_requests.pop(user, None)
        store.set_input_mode(user, 'event')
        parts = (message.text or '').split(maxsplit=1)
        text = parts[1].strip() if len(parts) > 1 else ''
        if not text:
            await message.answer(EVENT_PROMPT, reply_markup=ui.menu_keyboard())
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
        material_checks.clear_input(user)
        store.cancel_ready_actions(user)
        store.clear_edit_request(user)
        from review_ui import _deck_edit_requests
        _deck_edit_requests.pop(user,None)
        store.set_input_mode(user,None)
        if message.text == ui.MATERIALS:
            await ui.history(message,user)
        elif message.text == ui.HELP:
            await message.answer(ui.help_text(),reply_markup=ui.help_keyboard())
        elif message.text == ui.CARD:
            store.set_input_mode(user,'card')
            await message.answer('Новая карточка\n\nНапишите поручение или отправьте голос.\n'
                                 'Можно указать: доска: Маркетинг; исполнитель: Анна; срок: 2026-10-15.\n'
                                 'Поля можно будет изменить перед созданием.',reply_markup=ui.menu_keyboard())
        elif message.text == ui.MEETING:
            store.set_input_mode(user,'meeting')
            await message.answer('Отправьте аудио или видео встречи.\n'
                                 'Получите расшифровку с таймкодами, очищенный текст и предложения действий.\n'
                                 'Протокол через внешний сервис готовится после отдельного согласия.',reply_markup=ui.menu_keyboard())
        elif message.text == ui.EVENT:
            store.set_input_mode(user, 'event')
            await message.answer(EVENT_PROMPT, reply_markup=ui.menu_keyboard())
        elif message.text in {'Встречи сегодня', 'Свободное время'}:
            from calendar_ui import entry
            await entry(message, user, 'free' if message.text == 'Свободное время' else 'agenda')
        elif message.text == 'Спросить Wiki':
            from wiki_ui import begin
            await begin(message, user)
        else:
            await message.answer(ui.home_text(),reply_markup=ui.menu_keyboard())

    async def check_material(material_id, user_id, raw_text, source_name):
        store.update_material(material_id,user_id,status='checking',raw_text=raw_text)
        from local_check import check_copy
        checked, result = await check_copy(backend, raw_text, source_name)
        store.update_material(material_id,user_id,status='saving',checked_text=checked,policy_hash=result.policy_hash,
                              transcript_name='',checked_name='',cloud_saved=0,cloud_access=0)
        return checked, result.status

    async def save_local_card(material_id,user_id,text,timecode='',*,evidence_quote=None):
        material = store.get_material(material_id,user_id)
        draft = draft_from_text(text,timecode=timecode)
        if evidence_quote is not None and draft.get('tasks'):
            draft['tasks'][0]['evidence_quote'] = evidence_quote
        raw = material['raw_text']
        draft_id = store.save_draft(user_id,material.get('transcript_name') or material['source_name'],raw,draft,
                                    source_recording_name=material.get('recording_name'),
                                    source_kind='text' if material['kind']=='text_card' else 'voice',
                                    material_id=material_id)
        return draft_id

    async def persist_texts(directory, stamp, original_filename, raw, checked, material_id, user, recording_saved):
        saved = recording_saved
        for suffix, content, folder in [('.md', raw, os.getenv('NEXTCLOUD_RAW_FOLDER', 'Транскрибация встреч')),
                                       ('.checked.md', checked, os.getenv('NEXTCLOUD_PROCESSED_FOLDER', 'Выгрузка встреч'))]:
            document = directory / f'{stamp}_{backend.safe_stem(original_filename)}{suffix}'
            document.write_text(content, encoding='utf-8')
            try:
                await backend.upload_to_nextcloud(document, folder)
                field = 'transcript_name' if suffix == '.md' else 'checked_name'
                store.update_material(material_id, user, **{field: document.name})
            except Exception:
                saved = False
                logging.warning('Material persists in SQLite; cloud upload failed')
        access = False
        if saved:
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
        if text.startswith('/') and text.split()[0].split('@')[0] != '/task':
            raise SkipHandler()
        if not backend.is_allowed(message):
            await reject_access(message)
            return
        from telegram_receipts import text_key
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
        material, created = store.admit_text(user,submission_key,text)
        material_id = material['id']
        if store.get_input_mode(user) != 'card':
            await message.answer('Создать карточку из этого текста?',reply_markup=ui.markup([
                [ui.button('Создать черновик',f't:card:{material_id}')],[ui.button('Меню','m:home')]]))
            return
        await create_text_card(message,material_id,user)

    async def accept_event(message, text):
        if not text or len(text) > 12000:
            await message.answer('Пришлите запрос длиной от 1 до 12000 символов.')
            return
        from telegram_receipts import text_key
        material, _ = store.admit_text(message.from_user.id, text_key(message, message.from_user.id),
                                      text, kind='text_event', received_at=int(message.date.timestamp()))
        if not store.is_text_event(material):
            await message.answer('Это сообщение уже сохранено как поручение. Для события отправьте новый запрос.')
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
        store.set_input_mode(user, None)
        await send_review_intro(message, draft_id, user)

    @router.callback_query(F.data.startswith('t:event:'))
    async def text_event_callback(query: CallbackQuery):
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
        store.set_input_mode(user,None)
        from review_ui import send_review_intro
        await send_review_intro(message,draft_id,user)

    @router.callback_query(F.data.startswith('t:card:'))
    async def text_card_callback(query: CallbackQuery):
        if not query.from_user or not ui.authorized(query.from_user.id) or not query.message:
            await query.answer('Нет доступа.',show_alert=True)
            return
        material_id = query.data.split(':',2)[2]
        if not store.get_material(material_id,query.from_user.id):
            await query.answer('Материал недоступен.',show_alert=True)
            return
        await query.answer()
        await create_text_card(query.message,material_id,query.from_user.id)

    @router.callback_query(F.data.startswith('gpt:'))
    async def approve_gpt_handler(query: CallbackQuery):
        if not query.from_user or not ui.authorized(query.from_user.id) or not query.message:
            await query.answer('Нет доступа.',show_alert=True)
            return
        parts = query.data.split(':')
        if len(parts)!=3:
            await query.answer('Откройте встречу через «Мои материалы» и подтвердите заново.',show_alert=True)
            return
        material = store.get_material(parts[1],query.from_user.id)
        if (not material or material['kind']!='meeting' or not os.getenv('OPENAI_API_KEY','').strip()
            or len(material['checked_text'])>int(os.getenv('OPENAI_MAX_INPUT_CHARS','100000'))):
            await query.answer('Протокол сейчас недоступен.',show_alert=True)
            return
        try:
            claimed = store.claim_generation(parts[1],query.from_user.id,parts[2])
        except store.MaterialNeedsLocalReview:
            await query.answer('В очищенной копии остались денежные суммы. Откройте встречу в «Моих материалах» '
                               'и нажмите «Проверить очищенный текст».', show_alert=True)
            return
        if not claimed:
            await query.answer('Подтверждение устарело или запрос уже выполнялся. Откройте итог встречи.',show_alert=True)
            return
        await query.answer('Согласие принято.')
        progress = await query.message.answer('Готовлю протокол…')
        try:
            async with stage_status(progress,'Готовлю протокол. Карточки и страницы ещё не создаются…'):
                draft,usage = await backend.create_meeting_draft(claimed['checked_text'])
            markdown = backend.render_draft_markdown(draft,usage)
            draft_id = store.save_draft(query.from_user.id,claimed.get('transcript_name') or claimed['source_name'],claimed['checked_text'],draft,
                                       source_recording_name=claimed.get('recording_name'))
            store.finish_generation(claimed['id'],query.from_user.id,draft_id,markdown)
            await progress.edit_text('Протокол готов. Проверьте предложения перед созданием.')
            await ui.send_material(query.message,claimed['id'],query.from_user.id)
            logging.info('Protocol completed: model=%s input_tokens=%s output_tokens=%s',usage.get('model'),usage.get('input_tokens'),usage.get('output_tokens'))
        except UnsupportedOpenAIRegion:
            logging.warning('OpenAI rejected protocol generation from the deployment region')
            store.generation_attention(claimed['id'],query.from_user.id,failure_stage='openai_region')
            await progress.edit_text(ui.PROTOCOL_REGION_UNAVAILABLE)
        except InvalidOpenAIKey:
            logging.warning('OpenAI rejected the configured API key')
            store.generation_attention(claimed['id'],query.from_user.id,failure_stage='openai_auth')
            await progress.edit_text(ui.PROTOCOL_KEY_UNAVAILABLE)
        except Exception:
            logging.exception('User-approved protocol request failed; automatic repeat blocked')
            store.generation_attention(claimed['id'],query.from_user.id)
            await progress.edit_text('Не удалось подтвердить получение протокола. Расшифровка сохранена. '
                                     'Повторный внешний запрос заблокирован; администратор должен проверить результат.')

    media_runner = MediaRunner(backend,stage_status,check_material,persist_texts,save_local_card)

    @router.message(F.document | F.audio | F.voice | F.video | F.video_note)
    async def media_handler(message: Message, bot, *, owner_id=None, attachment_override=None,
                            selected_mode=None, source_recording_name=None, upload_id=None):
        if owner_id is None and not backend.is_allowed(message):
            await reject_access(message)
            return
        user = owner_id or message.from_user.id
        if user not in backend.allowed_user_ids():
            await reject_access(message)
            return
        attachment = attachment_override or backend.get_attachment(message)
        if not attachment:
            await message.answer('Формат не поддерживается. Отправьте M4A, MP3, WAV, OGG, MP4, MOV, MKV или WEBM.')
            return
        chat_id = getattr(getattr(message,'chat',None),'id',user)
        message_id = getattr(message,'message_id',None)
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
        if store.get_edit_request(user) or user in _deck_edit_requests:
            await message.answer('Сейчас редактируется поле карточки. Отмените ввод кнопкой «Меню» перед новой записью.')
            return
        file_id,filename,file_size = attachment
        maximum = int(os.getenv('MAX_MEDIA_BYTES',str(500*1024*1024)))
        if file_size and file_size>maximum:
            await message.answer(f'Файл слишком большой. Максимум: {maximum//(1024*1024)} МБ.')
            return
        mode = selected_mode or store.get_input_mode(user)
        if mode == 'event':
            await message.answer('Для отдельного события пришлите текст с названием, датой и временем. '
                                 'Для обработки записи выберите «Обработать встречу».')
            return
        if mode is None:
            token = store.save_pending_upload(user,file_id,filename,file_size,submission_key=submission_key)
            await message.answer('Что сделать с этой записью?',reply_markup=ui.markup([
                [ui.button('Создать карточку',f'u:card:{token}')],
                [ui.button('Обработать встречу',f'u:meeting:{token}')],
                [ui.button('Меню','m:home')]]))
            return
        if mode not in {'card','meeting'}:
            return
        kind = 'voice_card' if mode=='card' else 'meeting'
        stamp = datetime.now(ZoneInfo(os.getenv('MEETING_TIMEZONE','Europe/Moscow'))).strftime('%Y-%m-%d_%H-%M-%S')
        stamp += '_' + secrets.token_hex(3)
        original_filename = filename
        if source_recording_name:
            prefix = re.match(r'^(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(?:_[0-9a-fA-F]{6})?)_', source_recording_name)
            if prefix:
                stamp,original_filename = prefix.group(1),source_recording_name[prefix.end():]
        try:
            job, created = jobs.enqueue(user,submission_key=submission_key,chat_id=chat_id,
                file_id=file_id,file_size=file_size,source_name=filename,kind=kind,
                original_filename=original_filename,stamp=stamp,
                recording_target=source_recording_name or f'{stamp}_{backend.safe_filename(filename)}',
                source_recording_name=source_recording_name or '',upload_id=upload_id)
        except jobs.QueueFull:
            await message.answer('Ваша очередь заполнена. Дождитесь обработки принятых записей и отправьте новую позже.')
            return
        if not job:
            await message.answer('Выбор записи уже завершён или устарел. Откройте «Мои материалы».')
            return
        if created:
            await media_runner.accept(job,message,bot)

    @router.callback_query(F.data.startswith('m:retry:'))
    async def retry_media_handler(query: CallbackQuery, bot):
        parts = query.data.split(':')
        if (not query.from_user or not ui.authorized(query.from_user.id) or not query.message or len(parts)!=3):
            await query.answer('Нет доступа.',show_alert=True)
            return
        user = query.from_user.id
        if not jobs.retry(parts[2],user):
            await query.answer('Запись уже обрабатывается или продолжение недоступно.',show_alert=True)
            return
        await query.answer('Продолжаю обработку.')
        job = jobs.get(parts[2],user)
        await media_runner.accept(job,query.message,bot)

    @router.callback_query(F.data.startswith('u:'))
    async def upload_choice_callback(query: CallbackQuery, bot):
        parts = query.data.split(':')
        if (not query.from_user or not ui.authorized(query.from_user.id) or not query.message
            or len(parts)!=3 or parts[1] not in {'card','meeting'}):
            await query.answer('Нет доступа.',show_alert=True)
            return
        if store.get_edit_request(query.from_user.id):
            await query.answer('Сначала завершите редактирование карточки.',show_alert=True)
            return
        upload = jobs.pending_upload(parts[2],query.from_user.id)
        if not upload:
            await query.answer('Запись уже принята или выбор истёк. Откройте «Мои материалы».',show_alert=True)
            return
        await media_handler(query.message,bot,owner_id=query.from_user.id,
                            attachment_override=(upload['file_id'],upload['filename'],upload['file_size']),selected_mode=parts[1],
                            upload_id=parts[2])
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
