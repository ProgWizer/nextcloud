import asyncio
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from xml.sax.saxutils import escape

from aiohttp import web

import bot
import workflow_store as store
from moderation import ModerationResult


class NextcloudUploadTests(unittest.IsolatedAsyncioTestCase):
    async def test_put_requires_dav_confirmation_for_the_exact_uploaded_file(self):
        import identity
        import nextcloud_objects as nc

        content = b'synthetic-only'
        verification = 'confirmed'
        events = []

        async def dav(request):
            events.append((request.method, request.path))
            if request.method == 'MKCOL':
                return web.Response(status=405)
            if request.method == 'PUT':
                self.assertEqual(await request.read(), content)
                return web.Response(status=200, headers={'ETag':'"uploaded"'})
            self.assertEqual(request.method, 'PROPFIND')
            self.assertEqual(request.headers['Depth'], '0')
            if verification == 'missing':
                return web.Response(status=404)
            href = request.raw_path + ('.old' if verification == 'wrong_path' else '')
            length = len(content) + (verification == 'wrong_size')
            etag = 'previous' if verification == 'old_version' else 'uploaded'
            status = '404 Not Found' if verification == 'failed_propstat' else '200 OK'
            kind = '<d:collection/>' if verification == 'folder' else ''
            return web.Response(status=207, text=(
                f'<d:multistatus xmlns:d="DAV:"><d:response><d:href>{escape(href)}</d:href><d:propstat>'
                f'<d:prop><d:resourcetype>{kind}</d:resourcetype><d:getcontentlength>{length}</d:getcontentlength>'
                f'<d:getetag>"{etag}"</d:getetag></d:prop><d:status>HTTP/1.1 {status}</d:status>'
                '</d:propstat></d:response></d:multistatus>'))

        app = web.Application()
        app.router.add_route('*','/{path:.*}',dav)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner,'127.0.0.1',0)
        await site.start()
        port = runner.addresses[0][1]
        settings = {'NEXTCLOUD_BASE_URL':f'http://127.0.0.1:{port}/cloud',
                    'NEXTCLOUD_USER':'synthetic','NEXTCLOUD_PASSWORD':'fixture'}
        with patch.dict(os.environ,settings,clear=True), identity.service_scope(), tempfile.TemporaryDirectory() as directory:
            source = Path(directory)/'local.md'
            source.write_bytes(content)
            folder, filename = 'Контрольные встречи', 'Сохранённая версия.md'
            await bot.upload_to_nextcloud(source,folder,remote_name=filename)
            target = '/cloud/remote.php/dav/files/synthetic/'+folder+'/'+filename
            self.assertEqual(events,[('MKCOL',target.rsplit('/',1)[0]),('PUT',target),('PROPFIND',target)])
            for verification in ('missing','wrong_path','wrong_size','old_version','failed_propstat','folder'):
                with self.subTest(verification=verification), self.assertRaisesRegex(nc.NextcloudError,'не подтверждено'):
                    await bot.upload_to_nextcloud(source,folder,remote_name=filename)


class MediaPipelineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.database_temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.database_temp.cleanup)
        os.environ['REVIEW_DB_PATH'] = str(Path(self.database_temp.name)/'reviews.sqlite3')
        os.environ['ALLOWED_TELEGRAM_USER_IDS'] = '101'
        os.environ['NEXTCLOUD_USER'] = 'meeting_bot'
        store.initialize()
        # Exercise the legacy meeting/card engine explicitly; production uses
        # recordings_only=True, covered separately with real Telegram messages.
        from aiogram import Router
        from intake import register
        for name in ('start_handler','media_handler','text_handler','menu_handler','approve_gpt_handler',
                     'upload_choice_callback','resume_media_jobs','serve_media_jobs','retry_media_handler',
                     'media_runner','generate_protocol','automatic_meeting_summary'):
            saved = patch.object(bot,name,getattr(bot,name))
            saved.start()
            self.addCleanup(saved.stop)
        register(Router(),bot,recordings_only=False)
        bot.job_lock = asyncio.Lock()
        self.events = []
        self.status = SimpleNamespace(edit_text=AsyncMock())
        self.message = SimpleNamespace(
            document=None, audio=None, video=None, voice=None, video_note=None,
            from_user=SimpleNamespace(id=101),
            answer=AsyncMock(return_value=self.status),
            answer_document=AsyncMock(side_effect=self.send_document),
        )
        self.telegram = SimpleNamespace(
            get_file=AsyncMock(return_value=SimpleNamespace(file_path="synthetic.wav")),
            download_file=AsyncMock(side_effect=self.download),
        )
        self.segment = SimpleNamespace(start=1.0, end=2.0, text="Синтетическая тестовая встреча.")
        self.info = SimpleNamespace(duration=30.0, language_probability=None)
        original_tempdir = tempfile.TemporaryDirectory
        self.patches = [
            patch("identity.validate_current", new=AsyncMock()),
            patch("bot.is_allowed", return_value=True),
            patch("bot.probe_duration", new=AsyncMock(return_value=30)),
            patch("meeting_storage.reserve_recording", new=AsyncMock(return_value=None)),
            patch("bot.get_attachment", return_value=("test-file", "synthetic.wav", 10)),
            patch("bot.tempfile.TemporaryDirectory", side_effect=lambda **kwargs: original_tempdir(prefix=kwargs["prefix"])),
            patch("bot.get_model", new=AsyncMock(return_value=object())),
            patch("bot.unload_model", new=AsyncMock()),
            patch("bot.unload_moderator", new=AsyncMock()),
            patch("bot.transcribe_file", return_value=([self.segment], self.info)),
            patch("bot.upload_to_nextcloud", new=AsyncMock(side_effect=self.upload)),
            patch('nextcloud_objects.ensure_source_access', new=AsyncMock()),
            patch("bot.fetch_policy", new=AsyncMock(return_value="Синтетическая политика")),
            patch("bot.moderate_transcript", new=AsyncMock(side_effect=self.moderate)),
            patch("bot.create_meeting_draft", new=AsyncMock()),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    async def submit(self, *args, **kwargs):
        await bot.media_handler(*args, **kwargs)
        await bot.resume_media_jobs(self.telegram)

    async def send_document(self, document, **kwargs):
        self.events.append(("send", Path(document.path).name))

    async def download(self, file_path, *, destination):
        Path(destination).write_bytes(b'synthetic-only-media')

    async def upload(self, source, folder, **kwargs):
        self.events.append(("upload", Path(source).name))

    async def moderate(self, text, policy):
        self.events.append(("moderate", None))
        return ModerationResult(status="review", findings=(), policy_hash="test")

    async def test_results_are_persisted_without_automatic_file_spam(self):
        await self.submit(self.message, self.telegram, selected_mode='meeting')
        material = store.recent_materials(101)[0]
        self.assertIn('Синтетическая тестовая встреча.',material['raw_text'])
        self.assertEqual(material['status'],'passed')
        self.assertTrue(material['checked_text'])
        self.assertEqual(material['cloud_saved'],1)
        self.message.answer_document.assert_not_awaited()
        bot.unload_model.assert_awaited_once()
        self.assertEqual(bot.unload_moderator.await_count, 2)

    async def test_cabinet_upload_reaches_the_worker_without_sending_to_chat(self):
        import miniapp_uploads

        miniapp_uploads.prune()
        source = miniapp_uploads.root() / ("a" * 32)
        source.write_bytes(b"synthetic-only-media")
        job, created = miniapp_uploads.enqueue(
            101, "miniapp:101:test", "Кабинет.wav", source.stat().st_size, source)
        self.assertTrue(created)
        self.telegram.send_message = AsyncMock(return_value=self.status)
        self.telegram.edit_message_text = AsyncMock(return_value=self.status)
        with patch.dict(os.environ, {"MINIAPP_PUBLIC_URL": "https://cabinet.example/miniapp/"}):
            await bot.resume_media_jobs(self.telegram)
        result = store.get_material(job["material_id"], 101)
        self.assertIn("Синтетическая тестовая встреча.", result["raw_text"])
        self.assertTrue(result["recording_name"])
        self.assertFalse(source.exists())
        self.telegram.get_file.assert_not_awaited()
        self.telegram.send_message.assert_not_awaited()
        self.telegram.edit_message_text.assert_not_awaited()

    async def test_revoked_personal_access_stops_queued_work_before_models_and_uploads(self):
        import identity
        await bot.media_handler(self.message, self.telegram, selected_mode='meeting')
        with patch("identity.validate_current", new=AsyncMock(side_effect=identity.IdentityError("Synthetic revocation"))):
            await bot.resume_media_jobs(self.telegram)
        material = store.recent_materials(101)[0]
        self.assertEqual(material['failure_stage'], 'identity')
        bot.get_model.assert_not_awaited()
        bot.transcribe_file.assert_not_called()
        bot.upload_to_nextcloud.assert_not_awaited()
        bot.create_meeting_draft.assert_not_awaited()
    async def test_silent_meeting_blocks_protocol_and_does_not_moderate_header(self):
        import media_jobs
        bot.transcribe_file.return_value=([],self.info)
        with self.assertLogs(level='ERROR'):
            await self.submit(self.message,self.telegram,selected_mode='meeting')
        material=store.recent_materials(101)[0]
        self.assertEqual(material['failure_stage'],'no_speech')
        self.assertFalse(media_jobs.can_retry(material['id'],101))
        self.assertFalse(media_jobs.retry(material['id'],101))
        bot.moderate_transcript.assert_not_awaited();bot.create_meeting_draft.assert_not_awaited()
        self.assertNotIn('Подготовить протокол',str(self.status.edit_text.call_args.kwargs['reply_markup']))

    async def test_voice_without_speech_notifies_completion_and_next_step(self):
        with patch('bot.transcribe_file', return_value=([], self.info)):
            await self.submit(self.message, self.telegram, selected_mode='card')
        material = store.recent_materials(101)[0]
        self.assertIsNone(material['draft_id'])
        text = self.message.answer.await_args.args[0]
        self.assertIn('Обработка поручения завершена.', text)
        self.assertIn('Поручение в записи не найдено', text)
        bot.create_meeting_draft.assert_not_awaited()
        self.assertNotIn('Подготовить протокол',str(self.status.edit_text.call_args.kwargs['reply_markup']))

    async def test_inference_error_releases_model_and_does_not_moderate(self):
        bot.transcribe_file.side_effect = RuntimeError("synthetic inference failure")
        with self.assertLogs(level="ERROR"):
            await self.submit(self.message, self.telegram, selected_mode='meeting')
        bot.unload_model.assert_awaited_once()
        bot.moderate_transcript.assert_not_awaited()
        self.message.answer_document.assert_not_awaited()

    async def test_unavailable_nextcloud_keeps_text_readable_from_history(self):
        bot.upload_to_nextcloud.side_effect = RuntimeError("synthetic upload failure")
        with self.assertLogs(level="ERROR"):
            await self.submit(self.message, self.telegram, selected_mode='meeting')
        material = store.recent_materials(101)[0]
        self.assertTrue(material['raw_text'])
        self.assertTrue(material['checked_text'])
        self.assertEqual(material['cloud_saved'],0)
        self.assertIn('Сохранение в Nextcloud не подтверждено',self.status.edit_text.call_args.args[0])

    async def test_failed_checked_upload_keeps_partial_progress_and_local_copy(self):
        async def upload(source, folder, **kwargs):
            if source.name.endswith('.checked.md'):
                raise RuntimeError('synthetic upload failure')
            await self.upload(source, folder, **kwargs)

        bot.upload_to_nextcloud.side_effect = upload
        await self.submit(self.message, self.telegram, selected_mode='meeting')
        material = store.recent_materials(101)[0]
        self.assertTrue(material['recording_name'] and material['transcript_name'] and material['checked_text'])
        self.assertFalse(material['checked_name'] or material['cloud_saved'])
        self.assertIn('сохранение 2 из 3 файлов',self.status.edit_text.call_args.args[0])

    async def test_unselected_recording_is_not_downloaded_until_owner_chooses(self):
        await self.submit(self.message, self.telegram)
        self.telegram.get_file.assert_not_awaited()
        bot.get_model.assert_not_awaited()
        self.assertEqual(store.recent_materials(101), [])
        keyboard = self.message.answer.call_args.kwargs['reply_markup']
        choice = keyboard.inline_keyboard[1][0].callback_data
        query = SimpleNamespace(from_user=SimpleNamespace(id=202), message=self.message, data=choice, answer=AsyncMock())
        await bot.upload_choice_callback(query,self.telegram)
        self.telegram.get_file.assert_not_awaited()
        query.from_user.id = 101
        await bot.upload_choice_callback(query,self.telegram)
        await bot.upload_choice_callback(query,self.telegram)
        await bot.resume_media_jobs(self.telegram)
        self.telegram.get_file.assert_awaited_once()
        self.assertEqual(len(store.recent_materials(101)),1)

    async def test_voice_card_cites_the_actual_first_segment(self):
        await self.submit(self.message,self.telegram,selected_mode='card')
        material = store.recent_materials(101)[0]
        item = store.list_items(material['draft_id'],101)[0]
        self.assertTrue(store.citation_valid(item))
        self.assertEqual(item['payload']['evidence_quote'],self.segment.text)
        bot.create_meeting_draft.assert_not_awaited()

    async def test_voice_actions_keep_separate_dates_and_original_message_timestamp(self):
        self.message.date = datetime.fromisoformat('2026-11-08T23:56:00+03:00')
        self.segment.text = 'Актуальная задача на сегодня — это сделать парсер до завтрашнего дня одиннадцати вечера.'
        next_segment = SimpleNamespace(start=9.91, end=25.0, text=(
            'Также Дима должен сделать список задач. Вот и отдать Саше на проверку всё это. '
            'Ответственность Саша сайт сдать можно до 11:00 вечера 21 декабря. '
            'Также на завтра поставь встречу на 10:00 утра.'))
        bot.transcribe_file.return_value = ([self.segment, next_segment], self.info)
        await self.submit(self.message, self.telegram, selected_mode='card')
        material = store.recent_materials(101)[0]
        self.assertEqual(material['created_at'], int(self.message.date.timestamp()))
        items = store.list_items(material['draft_id'], 101)
        self.assertTrue(all(store.citation_valid(item) for item in items))
        tasks = [item['payload'] for item in items if item['kind']=='task']
        self.assertEqual([task['due_date'] for task in tasks], ['2026-11-09T23:00:00+03:00', None, '2026-12-21T23:00:00+03:00'])
        self.assertEqual([task['assignee'] for task in tasks], [None, 'Дима', 'Саша'])
        self.assertEqual(tasks[1]['controller_names'], ['Саша'])
        event = next(item['payload'] for item in items if item['kind']=='event')
        self.assertEqual(event['start'], '2026-11-09T10:00:00+03:00')
        self.assertEqual(event['end'], '2026-11-09T11:00:00+03:00')
        self.assertEqual(event['duration_minutes'], 60)
        import material_ui
        message = SimpleNamespace(answer=AsyncMock())
        await material_ui.history(message, 101)
        # The transcriber archive now contains meetings only; legacy voice-card
        # timestamps are verified above on the persisted material itself.
        self.assertEqual(message.answer.await_args.kwargs['reply_markup'].inline_keyboard[0][0].text,'Меню')

    async def test_silence_does_not_produce_an_invented_card(self):
        bot.transcribe_file.return_value = ([],self.info)
        await self.submit(self.message,self.telegram,selected_mode='card')
        material = store.recent_materials(101)[0]
        self.assertIsNone(material['draft_id'])
        self.assertIn('Поручение в записи не найдено',self.status.edit_text.call_args.args[0])

    async def test_saved_original_and_transcript_are_linked_to_voice_card(self):
        folder='Транскрибатор_тест/Записи и встречи/Входящие/19-11-2026/Тест — 12:00'
        async def reserve(ident,user):
            with store._connect() as db: db.execute('UPDATE materials SET storage_folder=? WHERE id=?',(folder,ident))
            return folder
        with patch.dict(os.environ,{'NEXTCLOUD_BASE_URL':'https://nextcloud.example',
                                     'NEXTCLOUD_PASSWORD':'fixture'}), \
             patch('meeting_storage.reserve_recording',new=AsyncMock(side_effect=reserve)):
            await self.submit(self.message,self.telegram,selected_mode='card')
        material = store.recent_materials(101)[0]
        item = store.list_items(material['draft_id'],101)[0]
        original_call = bot.upload_to_nextcloud.await_args_list[0]
        self.assertEqual(original_call.kwargs['remote_name'],material['recording_name'])
        self.assertEqual(item['source_recording_name'],material['recording_name'])
        self.assertEqual(item['source_name'],material['transcript_name'])
        self.assertEqual(material['transcript_name'], 'Расшифровка.md')
        self.assertTrue(original_call.args[1].endswith('/Записи'))

    async def test_reprocess_keeps_original_and_matching_transcript_name(self):
        remote = '2026-10-09_12-00-00_abc123_synthetic.wav'
        with patch('bot.download_from_nextcloud_recording',new=AsyncMock(side_effect=lambda name,destination: Path(destination).write_bytes(b'synthetic-only-media'))) as download:
            await self.submit(self.message,self.telegram,owner_id=101,
                attachment_override=('nextcloud',remote,None),selected_mode='meeting',source_recording_name=remote)
            download.assert_awaited_once()
        self.telegram.get_file.assert_not_awaited()
        self.assertEqual(bot.upload_to_nextcloud.await_count,2)
        material = store.recent_materials(101)[0]
        self.assertEqual(material['transcript_name'],Path(remote).stem+'.md')
        self.assertEqual(material['recording_name'],remote)

    async def test_deterministic_guard_blocks_model_false_negative(self):
        self.segment.text = 'Тестовое значение: пароль: synthetic-only-123'
        bot.moderate_transcript.side_effect = None
        bot.moderate_transcript.return_value = ModerationResult(status='passed',findings=(),policy_hash='test')
        await self.submit(self.message,self.telegram,selected_mode='meeting')
        material = store.recent_materials(101)[0]
        self.assertEqual(material['status'],'passed')
        self.assertNotIn('synthetic-only-123',material['checked_text'])
        self.assertIn('synthetic-only-123',material['raw_text'])


if __name__ == "__main__":
    unittest.main()
