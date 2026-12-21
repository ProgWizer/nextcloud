from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import publication_ui as ui


class PublicationUITests(IsolatedAsyncioTestCase):
    def setUp(self):
        acl=patch('bookstack_access.require_admin',new=AsyncMock())
        acl.start();self.addCleanup(acl.stop)
        self.query = SimpleNamespace(message=SimpleNamespace(chat=SimpleNamespace(type="private", id=101), answer=AsyncMock()),
                                     from_user=SimpleNamespace(id=101))
        self.item = {"id": "abcdefghijkl", "status": "passed", "generation_state": "done", "cloud_saved": 1, "protocol_text": "# Протокол встречи\n\n## Краткие итоги\nИтоги.",
                     "source_name": "Планёрка", "user_id": 101}
        self.config = {"book_id": 71, "project_name": "Входящие"}

    async def test_telegram_preview_does_not_publish_before_confirmation(self):
        with patch.object(ui.bookstack, "prepare_destination", new=AsyncMock(return_value=self.config)), \
             patch.object(ui.folder_wiki, "reviewed_text", new=AsyncMock(return_value=self.item["protocol_text"])), \
             patch.object(ui.bookstack, "publish", new=AsyncMock()) as publish, \
             patch("material_ui.present", new=AsyncMock()) as present:
            await ui.handle(self.query, self.item, ["m", "bookstack", self.item["id"]])
        publish.assert_not_awaited()
        keyboard = present.await_args.args[2]
        self.assertEqual(keyboard.inline_keyboard[0][0].text, "Подтвердить выгрузку")
        self.assertLessEqual(len(keyboard.inline_keyboard[0][0].callback_data.encode()), 64)

    async def test_confirmed_telegram_publish_works_without_a_bitrix_event(self):
        title, body = ui.bookstack.content_for(self.item, self.item["protocol_text"])
        digest = ui.bookstack.digest_for(title, body, self.config)
        with patch.object(ui.bookstack, "prepare_destination", new=AsyncMock(return_value=self.config)), \
             patch.object(ui.folder_wiki, "reviewed_text", new=AsyncMock(return_value=self.item["protocol_text"])), \
             patch.object(ui.bookstack, "publish", new=AsyncMock(return_value="https://bookstack.test/link/1")) as publish, \
             patch("material_ui.present", new=AsyncMock()) as present:
            await ui.handle(self.query, self.item, ["m", "bookstack", self.item["id"], digest])
        publish.assert_awaited_once()
        self.assertEqual(present.await_args.args[2].inline_keyboard[0][0].url, "https://bookstack.test/link/1")

    async def test_stale_confirmation_opens_fresh_preview(self):
        with patch.object(ui.bookstack, "prepare_destination", new=AsyncMock(return_value=self.config)), \
             patch.object(ui.folder_wiki, "reviewed_text", new=AsyncMock(return_value=self.item["protocol_text"])), \
             patch.object(ui.bookstack, "publish", new=AsyncMock()) as publish, \
             patch("material_ui.present", new=AsyncMock()) as present:
            await ui.handle(self.query, self.item, ["m", "bookstack", self.item["id"], "stale"])
        publish.assert_not_awaited()
        self.assertIn("изменились", present.await_args.args[1])
