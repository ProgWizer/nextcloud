import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot
import workflow_store as store
from moderation import ModerationResult


class MediaPipelineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.database_temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.database_temp.cleanup)
        os.environ['REVIEW_DB_PATH'] = str(Path(self.database_temp.name)/'reviews.sqlite3')
        os.environ['ALLOWED_TELEGRAM_USER_IDS'] = '101'
        store.initialize()
        bot.job_lock = asyncio.Lock()
        self.events = []
        self.status = SimpleNamespace(edit_text=AsyncMock())
        self.message = SimpleNamespace(
            from_user=SimpleNamespace(id=101),
            answer=AsyncMock(return_value=self.status),
            answer_document=AsyncMock(side_effect=self.send_document),
        )
        self.telegram = SimpleNamespace(
            get_file=AsyncMock(return_value=SimpleNamespace(file_path="synthetic.wav")),
            download_file=AsyncMock(),
        )
        self.segment = SimpleNamespace(start=1.0, end=2.0, text="Синтетическая тестовая встреча.")
        self.info = SimpleNamespace(duration=30.0, language_probability=1.0)
        original_tempdir = tempfile.TemporaryDirectory
        self.patches = [
            patch("bot.is_allowed", return_value=True),
            patch("bot.get_attachment", return_value=("test-file", "synthetic.wav", 10)),
            patch("bot.tempfile.TemporaryDirectory", side_effect=lambda **kwargs: original_tempdir(prefix=kwargs["prefix"])),
            patch("bot.get_model", new=AsyncMock(return_value=object())),
            patch("bot.unload_model", new=AsyncMock()),
            patch("bot.unload_moderator", new=AsyncMock()),
            patch("bot.transcribe_file", return_value=([self.segment], self.info)),
            patch("bot.upload_to_nextcloud", new=AsyncMock(side_effect=self.upload)),
            patch("bot.fetch_policy", new=AsyncMock(return_value="Синтетическая политика")),
            patch("bot.moderate_transcript", new=AsyncMock(side_effect=self.moderate)),
            patch("bot.create_meeting_draft", new=AsyncMock()),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    async def send_document(self, document, **kwargs):
        self.events.append(("send", Path(document.path).name))

    async def upload(self, source, folder):
        self.events.append(("upload", Path(source).name))

    async def moderate(self, text, policy):
        self.events.append(("moderate", None))
        return ModerationResult(status="review", findings=(), policy_hash="test")

    async def test_results_are_persisted_without_automatic_file_spam(self):
        await bot.media_handler(self.message, self.telegram, selected_mode='meeting')
        material = store.recent_materials(101)[0]
        self.assertIn('Синтетическая тестовая встреча.',material['raw_text'])
        self.assertEqual(material['status'],'review')
        self.assertTrue(material['checked_text'])
        self.assertEqual(material['cloud_saved'],1)
        self.message.answer_document.assert_not_awaited()
        bot.unload_model.assert_awaited_once()
        self.assertEqual(bot.unload_moderator.await_count, 2)
        bot.create_meeting_draft.assert_not_awaited()
        self.assertNotIn('Подготовить протокол',str(self.status.edit_text.call_args.kwargs['reply_markup']))

    async def test_inference_error_releases_model_and_does_not_moderate(self):
        bot.transcribe_file.side_effect = RuntimeError("synthetic inference failure")
        with self.assertLogs(level="ERROR"):
            await bot.media_handler(self.message, self.telegram, selected_mode='meeting')
        bot.unload_model.assert_awaited_once()
        bot.moderate_transcript.assert_not_awaited()
        self.message.answer_document.assert_not_awaited()

    async def test_unavailable_nextcloud_keeps_text_readable_from_history(self):
        bot.upload_to_nextcloud.side_effect = RuntimeError("synthetic upload failure")
        with self.assertLogs(level="ERROR"):
            await bot.media_handler(self.message, self.telegram, selected_mode='meeting')
        material = store.recent_materials(101)[0]
        self.assertTrue(material['raw_text'])
        self.assertTrue(material['checked_text'])
        self.assertEqual(material['cloud_saved'],0)
        self.assertIn('сохранение в Nextcloud не подтверждено',self.status.edit_text.call_args.args[0])

    async def test_unselected_recording_is_not_downloaded_until_owner_chooses(self):
        await bot.media_handler(self.message, self.telegram)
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
        self.telegram.get_file.assert_awaited_once()
        self.assertEqual(len(store.recent_materials(101)),1)

    async def test_voice_card_cites_the_actual_first_segment(self):
        await bot.media_handler(self.message,self.telegram,selected_mode='card')
        material = store.recent_materials(101)[0]
        item = store.list_items(material['draft_id'],101)[0]
        self.assertTrue(store.citation_valid(item))
        self.assertEqual(item['payload']['evidence_quote'],self.segment.text)
        bot.create_meeting_draft.assert_not_awaited()

    async def test_silence_does_not_produce_an_invented_card(self):
        bot.transcribe_file.return_value = ([],self.info)
        await bot.media_handler(self.message,self.telegram,selected_mode='card')
        material = store.recent_materials(101)[0]
        self.assertIsNone(material['draft_id'])
        self.assertIn('Поручение в записи не найдено',self.status.edit_text.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
