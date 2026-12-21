"""Sequential restartable local pipeline with best-effort Telegram progress."""
import asyncio
import json
import logging
import os
from pathlib import Path
import time

import material_ui as ui
import local_protocol
import media_jobs as jobs
import miniapp_uploads
import workflow_store as store
from media_limits import MediaLimits,MediaProcessingError


class Messenger:
    def __init__(self, bot, chat_id, original=None):
        self.bot, self.chat_id, self.original = bot, chat_id, original

    async def answer(self, text, **kwargs):
        if not self.chat_id:
            return None
        try:
            if self.original:
                return await self.original.answer(text, **kwargs)
            return await self.bot.send_message(self.chat_id, text, **kwargs)
        except Exception as exc:
            logging.warning('Progress delivery unavailable (%s)', type(exc).__name__)
            return None


class Progress:
    def __init__(self, job, messenger):
        self.job, self.messenger, self.original = job, messenger, None
        self.message_id = job['status_message_id']

    def attach(self, message):
        if message is not None:
            self.original = message
            ident = getattr(message, 'message_id', None)
            if isinstance(ident,int):
                self.message_id = ident
                jobs.set_status_message(self.job['material_id'],self.job['user_id'],ident)

    async def edit_text(self, text, **kwargs):
        if not self.messenger.chat_id:
            return None
        try:
            if self.original:
                return await self.original.edit_text(text, **kwargs)
            if self.message_id:
                return await self.messenger.bot.edit_message_text(text,chat_id=self.messenger.chat_id,
                                                                 message_id=self.message_id,**kwargs)
        except Exception as exc:
            logging.warning('Progress edit unavailable (%s)',type(exc).__name__)
        self.attach(await self.messenger.answer(text, **kwargs))


class MediaRunner:
    def __init__(self, backend, stage_status, check_material, persist_texts, save_local_card):
        self.backend = backend
        self.stage_status, self.check_material = stage_status, check_material
        self.persist_texts, self.save_local_card = persist_texts, save_local_card
        self.contexts = {}
        self.wake = asyncio.Event()

    async def accept(self, job, message, bot):
        messenger = Messenger(bot,job['chat_id'],message)
        status = Progress(job,messenger)
        self.contexts[job['material_id']] = (messenger,status)
        self.wake.set()
        material = store.get_material(job['material_id'], job['user_id'])
        destination = ('«Мои расшифровки»' if material and material['kind'] == 'meeting'
                       else '«Черновики и предложения» в меню команд слева')
        status.attach(await messenger.answer(f'Запись принята. Позиция в очереди: {jobs.position(job["material_id"])}. '
                                            f'Результат появится в разделе {destination}.'))
        current = jobs.get(job['material_id'],job['user_id'])
        if current and current['state']=='done':
            final = store.get_material(job['material_id'],job['user_id'])
            await status.edit_text(ui.material_text(final),reply_markup=ui.material_buttons(final),parse_mode=None)

    async def drain(self, bot):
        async with self.backend.job_lock:
            while True:
                import material_checks
                from material_check_ui import process as process_check
                review = material_checks.claim_next(self.backend.allowed_user_ids())
                if review:
                    import identity
                    with identity.acting_as(review['user_id']):
                        try:
                            await identity.validate_current()
                        except Exception:
                            from moderation import ModerationResult
                            material_checks.finish(review, review['candidate'], ModerationResult('review', (), 'unavailable'),
                                                   error_code='identity')
                        else:
                            await process_check(review, self.backend, Messenger(bot, review['chat_id']))
                    continue
                import telegram_protocol_jobs
                if await telegram_protocol_jobs.process_next(self.backend,bot):
                    continue
                ran_protocol = await local_protocol.process_next(self.backend.allowed_user_ids, self.backend.unload_moderator)
                job = jobs.claim_next(self.backend.allowed_user_ids())
                if not job:
                    if ran_protocol:
                        continue
                    for ident,(_,status) in list(self.contexts.items()):
                        current = jobs.get(ident,status.job['user_id'])
                        if not current or current['state'] not in {'queued','running'}:
                            self.contexts.pop(ident,None)
                    return
                context = self.contexts.pop(job['material_id'],None)
                if context is None:
                    messenger = Messenger(bot,job['chat_id'])
                    context = messenger, Progress(job,messenger)
                import identity
                with identity.acting_as(job['user_id']):
                    try:
                        await identity.validate_current()
                    except Exception:
                        jobs.finish(job, 'failed', failure_stage='identity')
                        await context[0].answer('Выберите «Подключить личный Nextcloud» в меню команд слева. '
                                                'Затем откройте запись и нажмите «Продолжить обработку».')
                        continue
                    await self.process(job,*context)

    async def serve(self, bot):
        while True:
            self.wake.clear()
            await self.drain(bot)
            try:
                await asyncio.wait_for(self.wake.wait(),3)
            except asyncio.TimeoutError:
                pass

    async def process(self, job, message, status):
        backend = self.backend
        ident, user = job['material_id'],job['user_id']
        started = time.monotonic()
        stage = job['phase']
        performed_asr = False
        try:
            material = store.get_material(ident,user)
            if not material:
                raise RuntimeError('Missing local material')
            automatic = material['kind'] == 'meeting' and getattr(backend, 'automatic_meeting_summary', False)
            if automatic:
                import automatic_summary
                automatic_summary.enroll(ident)
            from bitrix_schedule import is_recording
            bitrix = is_recording(ident)
            import conference_import
            import telemost_jobs
            import zoom_jobs
            talk_source = None
            telemost_source = None
            zoom_source = None
            if job['file_id'] == conference_import.SOURCE:
                stage = 'access'
                talk_source = await conference_import.source(job)
            elif job['file_id'] == telemost_jobs.SOURCE:
                stage = 'access'
                telemost_source = await telemost_jobs.source(job)
            elif job['file_id'] == zoom_jobs.SOURCE:
                stage = 'access'
                zoom_source = await zoom_jobs.source(job)
            with backend.tempfile.TemporaryDirectory(prefix='meeting-') as temp_dir:
                directory = Path(temp_dir)
                source = directory / backend.safe_filename(job['original_filename'])
                checkpoint = json.loads(job['transcript_json']) if job['transcript_json'] else None
                if job['phase']!='finalizing':
                    if checkpoint is None or not material['recording_name']:
                        stage = 'download'
                        jobs.checkpoint(job,stage)
                        async with self.stage_status(status,'Получаю запись…'):
                            remote = material['recording_name'] or job['source_recording_name']
                            if talk_source and not remote:
                                from talk_recording_files import download
                                await download(talk_source, source)
                            elif remote:
                                if material['storage_folder']:
                                    import identity
                                    import meeting_storage
                                    meeting_storage.require_service_account()
                                    with identity.service_scope():
                                        await backend.download_from_nextcloud_recording(remote, source,
                                                                                       folder=meeting_storage.artifact_folder(material['storage_folder'], remote))
                                else:
                                    await backend.download_from_nextcloud_recording(remote,source)
                            elif telemost_source is not None:
                                await asyncio.to_thread(telemost_jobs.copy_recording, telemost_source, source, job['file_size'])
                            elif zoom_source is not None:
                                await asyncio.to_thread(zoom_jobs.copy_recording, zoom_source, source, job['file_size'])
                            elif job['file_id'].startswith(miniapp_uploads.PREFIX):
                                await asyncio.to_thread(miniapp_uploads.copy, job, source)
                            else:
                                telegram_file = await message.bot.get_file(job['file_id'])
                                if not telegram_file.file_path:
                                    raise RuntimeError('No downloadable file')
                                await message.bot.download_file(telegram_file.file_path,destination=source)
                        maximum = int(os.getenv('MAX_MEDIA_BYTES',str(500*1024*1024)))
                        if not source.is_file() or source.stat().st_size == 0:
                            raise RuntimeError('Downloaded recording is empty')
                        if source.stat().st_size > maximum:
                            stage = 'size'
                            raise ValueError('Recording exceeds configured size')
                    recording_saved = bool(material['recording_name'] or job['source_recording_name'])
                    recording_name = material['recording_name'] or job['source_recording_name'] or job['recording_target']
                    if not recording_saved and source.is_file():
                        jobs.checkpoint(job,'recording')
                        try:
                            store.update_material(ident,user,status='saving_recording')
                            async with self.stage_status(status,'Сохраняю оригинал записи…'):
                                import identity
                                import meeting_storage
                                target = await meeting_storage.reserve_recording(ident, user)
                                if target:
                                    recording_name = 'Запись' + source.suffix.lower()
                                    meeting_storage.require_service_account()
                                    with identity.service_scope():
                                        await backend.upload_to_nextcloud(source, meeting_storage.artifact_folder(target, recording_name),
                                                                          remote_name=recording_name)
                                else:
                                    await backend.upload_to_nextcloud(source,os.getenv('NEXTCLOUD_RECORDINGS_FOLDER','Записи встреч'),
                                                                      remote_name=job['recording_target'])
                            recording_saved = True
                        except Exception as exc:
                            logging.error('Original upload unavailable (%s)',type(exc).__name__)
                    if recording_saved:
                        persisted = store.update_material(ident,user,recording_name=recording_name)
                        if persisted:
                            miniapp_uploads.release(job)
                            from meeting_storage import department_storage
                            current = store.get_material(ident, user)
                            folder = current.get('storage_folder') if current else None
                            import web_access
                            scoped = current and current['kind']=='meeting' and web_access.enabled() and web_access.meeting_mode(current)!='legacy'
                            if not scoped and department_storage(folder) and not current['cloud_access']:
                                try:
                                    import identity
                                    from project_file_access import recording_access
                                    if await recording_access(folder, identity.credentials().uid, grant=True):
                                        store.update_material(ident, user, cloud_access=1)
                                except Exception as exc:
                                    logging.warning('Early recording access deferred (%s)', type(exc).__name__)
                    if checkpoint is None:
                        stage = 'transcription'
                        jobs.checkpoint(job,stage)
                        duration = await backend.probe_duration(source)
                        if duration and duration>MediaLimits.from_env().duration_seconds:
                            raise MediaProcessingError('duration')
                        estimate = store.estimate_processing_seconds(duration or 0)
                        label = 'Распознаю русскую речь…'
                        if estimate:
                            label += f' Ориентир: {backend.format_elapsed(estimate)}.'
                        await backend.unload_moderator()
                        store.update_material(ident,user,status='transcribing')
                        recognizer = await backend.get_model()
                        try:
                            async with self.stage_status(status,label):
                                separate_voices = telemost_source is not None and Path('/voice/jobs').is_dir()
                                options = {'diarize': True} if (bitrix or automatic) and not separate_voices else {}
                                import asr_checkpoint
                                with asr_checkpoint.scope(user,ident):
                                    segments,info = await asyncio.to_thread(backend.transcribe_file,recognizer,source,**options)
                        finally:
                            del recognizer
                            await backend.unload_model()
                        if material['kind']=='meeting' and not any(s.text.strip() for s in segments):
                            raise MediaProcessingError('no_speech')
                        transcript = directory/'transcript.md'
                        backend.write_transcript(material['source_name'],segments,info.language_probability,transcript)
                        raw = transcript.read_text(encoding='utf-8')
                        if warning := getattr(info,'warning',''):
                            raw = '> '+warning+'\n\n'+raw
                            transcript.write_text(raw,encoding='utf-8')
                        checkpoint = {'segments':[{'start':s.start,'end':s.end,'text':s.text} for s in segments],
                                      'duration':getattr(info,'duration',duration)}
                        jobs.checkpoint(job,'checking',transcript=checkpoint,raw_text=raw,duration=checkpoint['duration'])
                        if separate_voices:
                            try:
                                import voice_spool,app_settings
                                if await asyncio.to_thread(app_settings.preference,'speakers','automatic'):
                                    await asyncio.to_thread(voice_spool.enqueue,ident,source,checkpoint['segments'],raw)
                            except Exception as error:
                                logging.warning('Voice handoff unavailable (%s)',type(error).__name__)
                        performed_asr = True
                    material = store.get_material(ident,user)
                    raw = material['raw_text']
                    if not raw:
                        raise RuntimeError('Missing transcript checkpoint')
                    next_step = ('После проверки можно будет создать протокол вручную.' if material['capture_partial'] else 'После проверки бот подготовит суммаризацию автоматически.' if bitrix or automatic else
                                 'После проверки появится кнопка «Создать суммаризацию».'
                                 if material['kind']=='meeting' else 'После проверки покажу черновик карточки.')
                    if job['phase']=='saving' and job['checked_status']=='passed' and material.get('checked_text') and not performed_asr:
                        checked, checked_status=material['checked_text'],'passed'
                    else:
                        stage = 'checking'
                        jobs.checkpoint(job,stage)
                        async with self.stage_status(status,'Расшифровка готова. Проверяю текст…\n'+next_step,
                                                     ui.markup([[ui.button('Открыть расшифровку',f'm:raw:{ident}')]])):
                            import stage_metrics
                            with stage_metrics.measure(user,ident,'checking'):
                                checked, checked_status = await self.check_material(ident,user,raw,material['source_name'])
                    stage='saving'
                    jobs.checkpoint(job,'saving',checked_status=checked_status)
                    import stage_metrics
                    stage_metrics.begin(user,ident,'saving')
                    async with self.stage_status(status,'Проверка завершена. Сохраняю результаты…'):
                        saved, access = await self.persist_texts(directory,job['stamp'],job['original_filename'],
                                                               raw,checked,ident,user,recording_saved)
                    store.update_material(ident,user,cloud_saved=int(saved),cloud_access=int(access))
                    if saved and material.get('failure_stage')=='saving':
                        store.update_material(ident,user,failure_stage=None)
                    failure = store.get_material(ident,user).get('failure_stage')
                    if checked_status == 'review' and str(failure or '').startswith('moderation_'):
                        # Keep the ASR checkpoint. A later explicit retry resumes
                        # the incomplete local scan, never retranscribes audio.
                        raise MediaProcessingError(failure)
                    if material['kind']=='meeting' and checked_status=='passed' and not saved:
                        logging.warning('Archive incomplete material=%s saved=%s access=%s', ident, saved, access)
                        if jobs.defer_save(job):
                            stage_metrics.end(user,ident,'saving','error')
                            try:
                                await status.edit_text(ui.material_text(store.get_material(ident,user))+
                                    '\nПовторим сохранение файлов в Nextcloud автоматически.',
                                    reply_markup=None,parse_mode=None)
                            except Exception as exc:
                                logging.warning('Archive progress unavailable (%s)',type(exc).__name__)
                            return
                        raise RuntimeError('Nextcloud archive retries exhausted')
                    jobs.checkpoint(job,'finalizing',checked_status=checked_status)
                else:
                    checked_status = job['checked_status']
                    if checked_status not in {'passed','review','flagged'} or not material['checked_text']:
                        raise RuntimeError('Incomplete final checkpoint')
                if material['kind']=='voice_card':
                    stage = 'card'
                    if checkpoint is None:
                        raise RuntimeError('Missing voice transcript checkpoint')
                    spoken = [s for s in (checkpoint or {}).get('segments',[]) if s['text'].strip()]
                    if spoken:
                        segments = [(s['text'].strip(), backend.timestamp(s['start']).split('.',1)[0]) for s in spoken]
                        await self.save_local_card(ident, user, '', segments=segments)
                jobs.finish(job,checked_status,failure_stage=store.get_material(ident,user).get('failure_stage'))
                if material['kind']=='meeting':
                    try:
                        import meeting_storage
                        if not meeting_storage.project_for(ident):
                            await meeting_storage.normalize_inbox(ident, user)
                        await meeting_storage.finalize_project(ident, user)
                    except Exception as exc:
                        logging.warning('Project file relocation deferred (%s)', type(exc).__name__)
                    try:
                        import bookstack_staging
                        import identity
                        import meeting_storage
                        bookstack_staging.stage(ident, identity.credentials().base,
                                                meeting_storage.project_for(ident))
                    except Exception as exc:
                        logging.warning('BookStack destination staging deferred (%s)', type(exc).__name__)
                import stage_metrics
                stage_metrics.end(user,ident,'saving')
                if performed_asr and checkpoint.get('duration'):
                    store.record_processing_metric(checkpoint['duration'],time.monotonic()-started)
                final = store.get_material(ident,user)
                if final['kind'] == 'meeting':
                    ready = checked_status == 'passed' and bool(final['checked_text'])
                    result = 'Расшифровка готова' if ready else 'Расшифровка требует проверки'
                    if final['capture_partial']:
                        result += ' · полнота записи не подтверждена' if final.get('capture_reason')=='call_closed' else ' · неполная запись'
                    if status.message_id or status.original:
                        progress_text = result if final['cloud_saved'] else ui.material_text(final)
                        await status.edit_text(progress_text, parse_mode=None)
                    keyboard = (ui.material_buttons(final) if ready else
                                ui.markup([[ui.button('Открыть результат', f'm:open:{ident}')]]))
                    await message.answer(f'{result}.\n{ui.source_label(final)} · {ui.moment(final["created_at"])}', reply_markup=keyboard,
                                         parse_mode=None)
                else:
                    await status.edit_text(ui.material_text(final),reply_markup=ui.material_buttons(final),parse_mode=None)
                    if not final['draft_id']:
                        await message.answer('Обработка поручения завершена.\n\n'+ui.material_text(final),
                                             reply_markup=ui.material_buttons(final),parse_mode=None)
                if final['draft_id']:
                    from review_ui import send_review_intro
                    try:
                        await send_review_intro(message,final['draft_id'],user)
                    except Exception as exc:
                        logging.warning('Saved draft notification unavailable (%s)',type(exc).__name__)
        except Exception as exc:
            import stage_metrics
            stage_metrics.fail(user,ident)
            if isinstance(exc,MediaProcessingError):stage=exc.stage
            logging.error('Local recording stage %s failed (%s)',stage,type(exc).__name__)
            current = jobs.get(ident,user)
            if current and current['state']=='running':
                jobs.finish(job,'failed',failure_stage=stage)
            final = store.get_material(ident,user)
            if final:
                await status.edit_text(ui.material_text(final),reply_markup=ui.material_buttons(final),parse_mode=None)
