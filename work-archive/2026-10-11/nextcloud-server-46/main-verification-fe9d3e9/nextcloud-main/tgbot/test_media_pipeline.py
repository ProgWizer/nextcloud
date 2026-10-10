import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot
from moderation import ModerationResult


class MediaPipelineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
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

    async def test_raw_result_arrives_before_upload_and_moderation(self):
        await bot.media_handler(self.message, self.telegram)
        self.assertEqual(self.events[0], ("send", "synthetic.md"))
        self.assertLess(self.events.index(("send", "synthetic.md")), self.events.index(("moderate", None)))
        self.assertEqual(self.events[-1], ("send", "synthetic.checked.md"))
        bot.unload_model.assert_awaited_once()
        self.assertEqual(bot.unload_moderator.await_count, 2)
        bot.create_meeting_draft.assert_not_awaited()
        self.assertIsNone(self.message.answer_document.call_args.kwargs["reply_markup"])

    async def test_inference_error_releases_model_and_does_not_moderate(self):
        bot.transcribe_file.side_effect = RuntimeError("synthetic inference failure")
        with self.assertLogs(level="ERROR"):
            await bot.media_handler(self.message, self.telegram)
        bot.unload_model.assert_awaited_once()
        bot.moderate_transcript.assert_not_awaited()
        self.message.answer_document.assert_not_awaited()

    async def test_unavailable_nextcloud_does_not_delay_raw_delivery(self):
        bot.upload_to_nextcloud.side_effect = RuntimeError("synthetic upload failure")
        with self.assertLogs(level="ERROR"):
            await bot.media_handler(self.message, self.telegram)
        self.assertEqual(self.events[0], ("send", "synthetic.md"))
        self.assertEqual(self.message.answer_document.await_count, 2)
        self.assertIn("Не удалось сохранить исходник", self.status.edit_text.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
