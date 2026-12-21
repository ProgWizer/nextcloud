import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

import bookstack_publish as publisher
import bitrix_review as review


class BookStackPublishTests(unittest.IsolatedAsyncioTestCase):
    config = {"token_id": "synthetic", "token_secret": "synthetic-secret", "book_id": 7, "chapter_id": None}
    title = "Планёрка — 18-11-2026 11:00"
    body = "## Краткие итоги\nОбсудили тестирование."

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        env = patch.dict(os.environ, {"REVIEW_DB_PATH": str(Path(self.temp.name) / "test.sqlite3")})
        env.start()
        self.addCleanup(env.stop)
        acl=patch('bookstack_access.require_admin',new=AsyncMock())
        acl.start();self.addCleanup(acl.stop)

    def digest(self, config=None):
        return publisher.digest_for(self.title, self.body, config or self.config)

    async def test_confirmed_publish_creates_one_page_and_duplicate_returns_same_link(self):
        responses = [{"id": 7, "name": publisher.BOOK}, {"id": 80, "book_id": 7, "name": self.title},
                     {"id": 7, "name": publisher.BOOK}]
        with patch.object(publisher, "request", new=AsyncMock(side_effect=responses)) as request:
            first = await publisher.publish("meeting", self.title, self.body, self.config, self.digest())
            second = await publisher.publish("meeting", self.title, self.body, self.config, self.digest())
        self.assertEqual(first, second)
        self.assertEqual(publisher.published_url("meeting"), publisher.BASE + "/link/80")
        posts = [call for call in request.await_args_list if call.args[2] == "POST"]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0].kwargs["payload"], {"book_id": 7, "name": self.title, "markdown": self.body})

    async def test_timeout_is_not_retried_and_no_duplicate_page_is_created(self):
        responses = [{"id": 7, "name": publisher.BOOK}, TimeoutError(), {"id": 7, "name": publisher.BOOK}]
        with patch.object(publisher, "request", new=AsyncMock(side_effect=responses)) as request:
            with self.assertRaises(TimeoutError):
                await publisher.publish("meeting", self.title, self.body, self.config, self.digest())
            with self.assertRaisesRegex(ValueError, "прошлой выгрузки"):
                await publisher.publish("meeting", self.title, self.body, self.config, self.digest())
        self.assertEqual(sum(call.args[2] == "POST" for call in request.await_args_list), 1)
        self.assertIsNone(publisher.published_url("meeting"))

    async def test_other_book_is_rejected_before_page_write(self):
        with patch.object(publisher, "request", new=AsyncMock(return_value={"id": 7, "name": "Другой проект"})) as request:
            with self.assertRaises(ValueError):
                await publisher.publish("meeting", self.title, self.body, self.config, self.digest())
        self.assertEqual(request.await_count, 1)

    async def test_changed_content_requires_new_confirmation(self):
        with patch.object(publisher, "request", new=AsyncMock()) as request:
            with self.assertRaisesRegex(ValueError, "изменились"):
                await publisher.publish("meeting", self.title, self.body + "Правка", self.config, self.digest())
        request.assert_not_awaited()

    async def test_chapter_must_belong_to_approved_book(self):
        config = self.config | {"chapter_id": 9}
        with patch.object(publisher, "request", new=AsyncMock(side_effect=[
                {"id": 7, "name": publisher.BOOK}, {"id": 9, "book_id": 8}])) as request:
            with self.assertRaisesRegex(ValueError, "глава"):
                await publisher.publish("meeting", self.title, self.body, config, self.digest(config))
        self.assertEqual(request.await_count, 2)

    async def test_successful_page_in_requested_chapter(self):
        config = self.config | {"chapter_id": 9}
        with patch.object(publisher, "request", new=AsyncMock(side_effect=[
                {"id": 7, "name": publisher.BOOK}, {"id": 9, "book_id": 7},
                {"id": 80, "book_id": 7, "chapter_id": 9, "name": self.title}])) as request:
            await publisher.publish("meeting", self.title, self.body, config, self.digest(config))
        self.assertEqual(request.await_args.kwargs["payload"]["chapter_id"], 9)
        self.assertNotIn("book_id", request.await_args.kwargs["payload"])

    async def test_configure_verifies_book_and_encrypts_token_without_creating_pages(self):
        with patch.object(publisher, "request", new=AsyncMock(side_effect=[
                {"total": 1, "data": [{"id": 7}]}, {"id": 7, "name": publisher.BOOK}])) as request, \
             patch.object(publisher.identity, "seal", return_value="encrypted") as seal:
            await publisher.configure("test-id", "test-secret")
        self.assertEqual(seal.call_args.args[2]["token_secret"], "test-secret")
        with publisher.store._connect() as db:
            self.assertEqual(db.execute("SELECT secret FROM bookstack_connection").fetchone()[0], "encrypted")
        self.assertTrue(all(call.args[2] == "GET" for call in request.await_args_list))

    async def test_missing_book_explains_accepted_token_but_no_accessible_destination(self):
        with patch.object(publisher, "request", new=AsyncMock(return_value={"total": 0, "data": []})), \
             patch.object(publisher.identity, "seal") as seal:
            with self.assertRaisesRegex(ValueError, "Токен принят, но книга"):
                await publisher.configure("test-id", "test-secret")
        seal.assert_not_called()

    def test_document_help_is_removed_and_material_links_are_preserved(self):
        content = ("# Итоги встречи на проверку\nПроверьте поручения.\n\n# Протокол встречи\n"
                   + self.body + "\n\n## Материалы встречи\n[Запись](https://nextcloud.test/f/1)\n"
                   "После сохранения вернитесь в личный чат Битрикс24. Инструкция.\n")
        title, body = publisher.content_for({"source_name": self.title}, content)
        self.assertEqual(title, self.title)
        self.assertIn("https://nextcloud.test/f/1", body)
        self.assertNotIn("Проверьте поручения", body)
        self.assertNotIn("После сохранения", body)

    def test_destination_is_in_confirmation_digest(self):
        self.assertNotEqual(self.digest(), self.digest(self.config | {"chapter_id": 9}))

    def test_missing_connection_has_actionable_message(self):
        with self.assertRaisesRegex(ValueError, "API-токен"):
            publisher.connection()

    def test_project_and_datetime_follow_nextcloud_folder(self):
        row = {"source_name": "Планёрка", "storage_folder":
               "Транскрибатор_тест/Записи и встречи/Логистика/19-11-2026/Планёрка — 11:00"}
        title, body = publisher.content_for(row, "# Протокол встречи\n" + self.body)
        self.assertEqual(title, "19-11-2026 11:00 — Планёрка")
        self.assertEqual(publisher.project_for(row), "Логистика")
        self.assertIn("Проект: **Логистика**", body)

    async def test_project_chapter_is_created_inside_the_approved_book(self):
        publisher.initialize()
        config = self.config | {"project_name": "Логистика"}
        with patch.object(publisher, "request", new=AsyncMock(side_effect=[
                {"total": 0, "data": []}, {"id": 15, "book_id": 7, "name": "Логистика"}])) as api:
            ident = await publisher.project_chapter(None, config)
        self.assertEqual(ident, 15)
        self.assertEqual(api.await_args.args[2:4], ("POST", "chapters"))
        self.assertEqual(api.await_args.kwargs["payload"], {"book_id": 7, "name": "Логистика"})

    async def test_existing_project_chapter_is_reused(self):
        publisher.initialize()
        with patch.object(publisher, "request", new=AsyncMock(return_value={"total": 1, "data": [
                {"id": 15, "book_id": 7, "name": "Логистика"}]})) as api:
            self.assertEqual(await publisher.project_chapter(None, self.config | {"project_name": "Логистика"}), 15)
        api.assert_awaited_once()

    async def test_update_and_project_move_use_existing_page_id(self):
        with patch.object(publisher, "request", new=AsyncMock(side_effect=[
                {"id": 7, "name": publisher.BOOK}, {"id": 80, "book_id": 7, "name": self.title}])):
            await publisher.publish("meeting", self.title, self.body, self.config, self.digest())
        config = self.config | {"page_id": 80, "page_version": "version1", "project_name": "Логистика"}
        body = self.body + "\nСохранённые правки."
        with patch.object(publisher, "request", new=AsyncMock(side_effect=[
                {"id": 7, "name": publisher.BOOK},
                {"id": 80, "book_id": 7, "updated_at": "version1"},
                {"total": 1, "data": [{"id": 15, "book_id": 7, "name": "Логистика"}]},
                {"id": 80, "book_id": 7, "chapter_id": 15, "name": self.title}])) as api:
            link = await publisher.publish("meeting", self.title, body, config,
                                           publisher.digest_for(self.title, body, config))
        self.assertEqual(link, publisher.BASE + "/link/80")
        self.assertEqual(api.await_args.args[2:4], ("PUT", "pages/80"))
        self.assertEqual(api.await_args.kwargs["payload"]["chapter_id"], 15)
        self.assertEqual(api.await_args.kwargs["payload"]["markdown"], body)

    async def test_concurrent_bookstack_edit_rejects_stale_preview(self):
        with patch.object(publisher, "request", new=AsyncMock(side_effect=[
                {"id": 7, "name": publisher.BOOK}, {"id": 80, "book_id": 7, "name": self.title}])):
            await publisher.publish("meeting", self.title, self.body, self.config, self.digest())
        config = self.config | {"page_id": 80, "page_version": "old"}
        with patch.object(publisher, "request", new=AsyncMock(side_effect=[
                {"id": 7, "name": publisher.BOOK}, {"id": 80, "book_id": 7, "updated_at": "new"}])) as api:
            with self.assertRaisesRegex(ValueError, "изменилась"):
                await publisher.publish("meeting", self.title, self.body + "Правка", config,
                                        publisher.digest_for(self.title, self.body + "Правка", config))
        self.assertTrue(all(call.args[2] == "GET" for call in api.await_args_list))

    async def test_explicit_project_change_moves_same_page_without_republishing_text(self):
        publisher.initialize()
        with publisher.store._connect() as db:
            db.execute("INSERT INTO bookstack_publications VALUES('meeting','old','published',80,?,1)",
                       (publisher.BASE + "/link/80",))
        row = {"storage_folder": "Транскрибатор_тест/Записи и встречи/Логистика/19-11-2026/Планёрка — 11:00"}
        with patch.object(publisher, "connection", return_value=self.config), \
             patch.object(publisher, "request", new=AsyncMock(side_effect=[
                 {"id": 7, "name": publisher.BOOK}, {"id": 80, "book_id": 7, "chapter_id": 3},
                 {"total": 1, "data": [{"id": 15, "book_id": 7, "name": "Логистика"}]},
                 {"id": 80, "book_id": 7, "chapter_id": 15}])) as api:
            await publisher.move_published("meeting", row)
        self.assertEqual(api.await_args.args[2:4], ("PUT", "pages/80"))
        self.assertEqual(api.await_args.kwargs["payload"], {"chapter_id": 15})
        self.assertEqual(publisher.published_url("meeting"), publisher.BASE + "/link/80")

    async def test_chapter_permission_error_does_not_block_later_retry(self):
        config = self.config | {"project_name": "Логистика"}
        with patch.object(publisher, "request", new=AsyncMock(side_effect=[
                {"id": 7, "name": publisher.BOOK}, {"total": 0, "data": []},
                publisher.RequestRejected(403, "No permission")])):
            with self.assertRaises(publisher.RequestRejected):
                await publisher.publish("meeting", self.title, self.body, config,
                                        publisher.digest_for(self.title, self.body, config))
        with publisher.store._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM bookstack_publications").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM bookstack_chapters").fetchone()[0], 0)

    async def test_bitrix_preview_does_not_publish_without_confirmation(self):
        document = "# Протокол встречи\n" + self.body
        with patch.object(review, "review_data", new=AsyncMock(return_value=({"source_name": self.title}, document))), \
             patch.object(publisher, "prepare_destination", new=AsyncMock(return_value=self.config)), \
             patch.object(publisher, "publish", new=AsyncMock()) as publish, \
             patch.object(review.notices, "api", new=AsyncMock(return_value=123)) as api:
            await review.handle(None, "base", "103", "kb", "abcdefgh1234", message_id="42")
        publish.assert_not_awaited()
        message = api.await_args.args[3]
        self.assertIn(publisher.BOOK, message["MESSAGE"])
        self.assertEqual(message["KEYBOARD"]["BUTTONS"][0]["TEXT"], "Подтвердить выгрузку")
        self.assertEqual(api.await_args.args[2], "im.message.update")

    async def test_bitrix_confirmation_publishes_latest_document(self):
        document = "# Протокол встречи\n" + self.body
        with patch.object(review, "review_data", new=AsyncMock(return_value=({"source_name": self.title}, document))), \
             patch.object(publisher, "prepare_destination", new=AsyncMock(return_value=self.config)), \
             patch.object(publisher, "publish", new=AsyncMock(return_value=publisher.BASE + "/link/80")) as publish, \
             patch.object(review.notices, "api", new=AsyncMock(return_value=123)) as api:
            await review.handle(None, "base", "103", "kb", "abcdefgh1234", self.digest(), message_id="42")
        publish.assert_awaited_once()
        self.assertEqual(publish.await_args.args[2], self.body)
        self.assertIn("/link/80", api.await_args.args[3]["MESSAGE"])

    async def test_bitrix_stale_confirmation_does_not_publish(self):
        document = "# Протокол встречи\n" + self.body + "\nПравка организатора."
        with patch.object(review, "review_data", new=AsyncMock(return_value=({"source_name": self.title}, document))), \
             patch.object(publisher, "prepare_destination", new=AsyncMock(return_value=self.config)), \
             patch.object(publisher, "publish", new=AsyncMock()) as publish, \
             patch.object(review.notices, "api", new=AsyncMock(return_value=123)) as api:
            await review.handle(None, "base", "103", "kb", "abcdefgh1234", self.digest(), message_id="42")
        publish.assert_not_awaited()
        self.assertIn("изменились", api.await_args.args[3]["MESSAGE"])
