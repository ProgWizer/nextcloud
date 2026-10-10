"""Intake orchestration; transport and model helpers are injected by the app."""
import asyncio
import hashlib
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
from card_draft import draft_from_text
from moderation import ModerationResult


def register(router, backend):
    """Register lightweight phone workflows without loading a second heavy model."""
    queue = []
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
        from review_ui import _deck_edit_requests
        _deck_edit_requests.pop(message.from_user.id,None)
        store.set_input_mode(message.from_user.id,None)
        await message.answer('Ввод отменён. Сохранённые материалы остались.',reply_markup=ui.menu_keyboard())
        store.cancel_ready_actions(message.from_user.id)

    ui.diagnostics_handler = status_handler
    ui.cancel_handler = cancel_handler

    @router.message(F.text.in_(ui.MENU_LABELS))
    async def menu_handler(message: Message):
        if not backend.is_allowed(message):
            await reject_access(message)
            return
        user = message.from_user.id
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
        else:
            await message.answer(ui.home_text(),reply_markup=ui.menu_keyboard())

    async def check_material(material_id, user_id, raw_text, source_name):
        store.update_material(material_id,user_id,status='checking',raw_text=raw_text)
        try:
            policy = await backend.fetch_policy()
            result = await backend.moderate_transcript(raw_text,policy)
        except Exception:
            logging.exception('Local check failed; external processing remains blocked')
            result = ModerationResult(status='review',findings=(),policy_hash=hashlib.sha256(b'policy unavailable').hexdigest()[:12])
        finally:
            await backend.unload_moderator()
        try:
            checked = backend.render_processed_copy(raw_text,result,source_name)
        except Exception:
            logging.exception('Redaction failed; external processing remains blocked')
            result = ModerationResult(status='review',findings=(),policy_hash=result.policy_hash)
            checked = backend.render_processed_copy(raw_text,result,source_name)
        from moderation import mask_obvious_secrets
        checked, guard_hits = mask_obvious_secrets(checked)
        if guard_hits:
            result = ModerationResult(status='review',findings=result.findings,policy_hash=result.policy_hash)
            checked, _ = mask_obvious_secrets(backend.render_processed_copy(raw_text,result,source_name))
        store.update_material(material_id,user_id,status='saving',checked_text=checked,policy_hash=result.policy_hash)
        return checked, result.status

    async def save_local_card(material_id,user_id,text,timecode=''):
        material = store.get_material(material_id,user_id)
        draft = draft_from_text(text,timecode=timecode)
        raw = material['raw_text']
        draft_id = store.save_draft(user_id,material.get('transcript_name') or material['source_name'],raw,draft,
                                    source_recording_name=material.get('recording_name'),
                                    source_kind='text' if material['kind']=='text_card' else 'voice')
        store.update_material(material_id,user_id,draft_id=draft_id)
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
        material_id = store.create_material(user,'Поручение: '+text.splitlines()[0][:60],'text_card')
        store.update_material(material_id,user,raw_text=text,status='draft')
        if store.get_input_mode(user) != 'card':
            await message.answer('Создать карточку из этого текста?',reply_markup=ui.markup([
                [ui.button('Создать черновик',f't:card:{material_id}')],[ui.button('Меню','m:home')]]))
            return
        await create_text_card(message,material_id,user)

    async def create_text_card(message,material_id,user):
        item = store.get_material(material_id,user)
        if not item or item['kind']!='text_card':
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
        claimed = store.claim_generation(parts[1],query.from_user.id,parts[2])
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
        except Exception:
            logging.exception('User-approved protocol request failed; automatic repeat blocked')
            store.generation_attention(claimed['id'],query.from_user.id)
            await progress.edit_text('Не удалось подтвердить получение протокола. Расшифровка сохранена. '
                                     'Повторный внешний запрос заблокирован; администратор должен проверить результат.')

    @router.message(F.document | F.audio | F.voice | F.video | F.video_note)
    async def media_handler(message: Message, bot, *, owner_id=None, attachment_override=None, selected_mode=None, source_recording_name=None):
        if owner_id is None and not backend.is_allowed(message):
            await reject_access(message)
            return
        attachment = attachment_override or backend.get_attachment(message)
        if not attachment:
            await message.answer('Формат не поддерживается. Отправьте M4A, MP3, WAV, OGG, MP4, MOV, MKV или WEBM.')
            return
        user = owner_id or message.from_user.id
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
        if mode is None:
            token = store.save_pending_upload(user,file_id,filename,file_size)
            await message.answer('Что сделать с этой записью?',reply_markup=ui.markup([
                [ui.button('Создать карточку',f'u:card:{token}')],
                [ui.button('Обработать встречу',f'u:meeting:{token}')],
                [ui.button('Меню','m:home')]]))
            return
        kind = 'voice_card' if mode=='card' else 'meeting'
        material_id = store.create_material(user,filename,kind)
        store.set_input_mode(user,None)
        queue.append(material_id)
        store.update_material(material_id,user,status='queued')
        status = await message.answer(f'Запись принята. Позиция в очереди: {len(queue)}. Результат появится в «Моих материалах».')
        stage = 'download'
        started = time.monotonic()
        try:
            # Download inside the lock: several large files must not exhaust /tmp.
            async with backend.job_lock:
                with backend.tempfile.TemporaryDirectory(prefix='meeting-') as temp_dir:
                    directory, source = Path(temp_dir), Path(temp_dir)/backend.safe_filename(filename)
                    async with stage_status(status,'Получаю запись…'):
                        if source_recording_name:
                            await backend.download_from_nextcloud_recording(source_recording_name,source)
                        else:
                            telegram_file = await bot.get_file(file_id)
                            if not telegram_file.file_path:
                                raise RuntimeError('No downloadable file')
                            await bot.download_file(telegram_file.file_path,destination=source)
                    if source.exists() and source.stat().st_size>maximum:
                        stage = 'size'
                        raise ValueError('Запись превышает настроенный предел размера.')
                    stamp = datetime.now(ZoneInfo(os.getenv('MEETING_TIMEZONE','Europe/Moscow'))).strftime('%Y-%m-%d_%H-%M-%S')
                    stamp += '_' + secrets.token_hex(3)
                    original_filename = filename
                    if source_recording_name:
                        prefix = re.match(r'^(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(?:_[0-9a-fA-F]{6})?)_', source_recording_name)
                        if prefix:
                            stamp = prefix.group(1)
                            original_filename = source_recording_name[prefix.end():]
                    original_name = source_recording_name or f'{stamp}_{backend.safe_filename(filename)}'
                    recording_saved = bool(source_recording_name)
                    if not recording_saved:
                        try:
                            store.update_material(material_id, user, status='saving_recording')
                            async with stage_status(status, 'Сохраняю оригинал записи…'):
                                await backend.upload_to_nextcloud(source,os.getenv('NEXTCLOUD_RECORDINGS_FOLDER','Записи встреч'),remote_name=original_name)
                            recording_saved = True
                        except Exception:
                            logging.exception('Original media could not be saved; continue with durable transcript')
                    store.update_material(material_id,user,recording_name=original_name if recording_saved else '')
                    duration = await backend.probe_duration(source) if source.exists() else None
                    estimate = store.estimate_processing_seconds(duration or 0)
                    progress_label = 'Распознаю русскую речь…'
                    if estimate:
                        progress_label += f' Ориентир: {backend.format_elapsed(estimate)}.'
                    await backend.unload_moderator()
                    stage = 'transcription'
                    store.update_material(material_id,user,status='transcribing')
                    recognizer = await backend.get_model()
                    try:
                        async with stage_status(status,progress_label):
                            segments,info = await asyncio.to_thread(backend.transcribe_file,recognizer,source)
                    finally:
                        del recognizer
                        await backend.unload_model()
                    transcript = directory/(backend.safe_stem(filename)+'.md')
                    backend.write_transcript(filename,segments,info.language_probability,transcript)
                    raw = transcript.read_text(encoding='utf-8')
                    store.update_material(material_id,user,raw_text=raw,duration=getattr(info,'duration',None))
                    next_step = ('После проверки появится кнопка «Подготовить протокол» для выделения задач.'
                                 if kind == 'meeting' else 'После проверки покажу черновик карточки.')
                    await status.edit_text('Расшифровка готова. Проверяю текст…\n' + next_step,
                                           reply_markup=ui.markup([[ui.button('Открыть расшифровку',f'm:raw:{material_id}')]]))
                    stage = 'checking'
                    async with stage_status(status,'Проверяю текст…\n' + next_step, ui.markup([[ui.button('Открыть расшифровку',f'm:raw:{material_id}')]])):
                        checked, checked_status = await check_material(material_id,user,raw,filename)
                    async with stage_status(status, 'Проверка завершена. Сохраняю результаты…'):
                        saved, access = await persist_texts(directory, stamp, original_filename, raw, checked,
                                                           material_id, user, recording_saved)
                    store.update_material(material_id,user,cloud_saved=int(saved),cloud_access=int(access),status=checked_status)
                    if duration:
                        store.record_processing_metric(duration,time.monotonic()-started)
                    if kind=='voice_card':
                        stage = 'card'
                        spoken = [segment for segment in segments if segment.text.strip()]
                        if spoken:
                            text = '\n'.join(segment.text.strip() for segment in spoken)
                            draft_id = await save_local_card(material_id,user,text,backend.timestamp(spoken[0].start))
                            # A voice card can cite the first complete segment, including multiline input.
                            task = store.list_items(draft_id,user)[0]
                            store.change_payload(task['id'],user,{'evidence_quote':spoken[0].text.strip()})
                    final = store.get_material(material_id,user)
                    await status.edit_text(ui.material_text(final),reply_markup=ui.material_buttons(final),parse_mode=None)
                    if kind == 'meeting' or not final['draft_id']:
                        completion = 'Обработка встречи завершена.' if kind == 'meeting' else 'Обработка поручения завершена.'
                        await message.answer(completion + '\n\n' + ui.material_text(final),
                                             reply_markup=ui.material_buttons(final),parse_mode=None)
                    if final['draft_id']:
                        from review_ui import send_review_intro
                        await send_review_intro(message,final['draft_id'],user)
        except Exception:
            logging.exception('Local recording pipeline failed')
            store.update_material(material_id,user,status='failed',failure_stage=stage)
            final = store.get_material(material_id,user)
            await status.edit_text(ui.material_text(final),reply_markup=ui.material_buttons(final),parse_mode=None)
        finally:
            if material_id in queue:
                queue.remove(material_id)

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
        upload = store.claim_pending_upload(parts[2],query.from_user.id)
        if not upload:
            await query.answer('Запись уже принята или выбор истёк. Откройте «Мои материалы».',show_alert=True)
            return
        await query.answer('Запись принята.')
        await media_handler(query.message,bot,owner_id=query.from_user.id,
                            attachment_override=(upload['file_id'],upload['filename'],upload['file_size']),selected_mode=parts[1])

    # Keep helpers exposed for narrow integration tests and operational diagnostics.
    backend.start_handler = start_handler
    backend.media_handler = media_handler
    backend.text_handler = text_handler
    backend.menu_handler = menu_handler
    backend.approve_gpt_handler = approve_gpt_handler
    backend.upload_choice_callback = upload_choice_callback
