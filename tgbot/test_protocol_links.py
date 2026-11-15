"""Real publication/link confirmation paths with synthetic Deck and WebDAV."""
import asyncio
import copy
from datetime import datetime, timezone
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher, F, Router
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from identity_ui import IdentityMiddleware
import nextcloud_objects as nc
import object_actions as actions
import protocol_links as links
import review_ui as review
from test_phone_flow import SyntheticSession
import workflow_store as store

BASE = "https://cloud.example"
URL = BASE + "/apps/collectives/Проекты/Протокол?fileId=801"


class ManagedSectionTests(unittest.TestCase):
    def test_old_transcript_processing_date_is_rendered_in_moscow(self):
        from display_dates import transcript_dates

        self.assertEqual(transcript_dates("- Дата обработки: 2026-11-15 13:59:27 +0000"),
                         "- Дата обработки: 15.11.2026 16:59 МСК")

    def test_replace_preserves_manual_content_and_is_idempotent(self):
        previous = links.section([]).rstrip("\n")
        first = links.replace_section("# Статья\n\nРучное дополнение\n", links.section([]))
        before = first + "\nПоследняя ручная строка без перевода"
        changed = links.replace_section(before, links.section([{
            "title": "Задача", "url": BASE+"/apps/deck/#/board/1/card/11", "board_id": 1, "card_id": 11, "board_name": "Проект"}]), previous)
        self.assertTrue(changed.startswith("# Статья\n\nРучное дополнение\n"))
        self.assertTrue(changed.endswith("\nПоследняя ручная строка без перевода"))
        self.assertNotIn(links.PREFIX, changed)
        self.assertIn('доска «Проект»', changed)

    def test_manual_corruption_unknown_version_and_duplicate_blocks_are_preserved(self):
        section = links.section([])
        original = links.PREFIX + "v1:" + links.digest(section) + " -->\n" + section + links.END
        documents = (original.replace("пока нет", "здесь есть"), original.replace(":v1:", ":v99:"),
                     original+original, links.PREFIX+"partial", links.END)
        for document in documents:
            with self.subTest(document=document[:90]), self.assertRaises(ValueError):
                links.replace_section(document, links.section([]))

    def test_native_titles_cannot_inject_markdown_links(self):
        text = links.section([{"title": "Тест](https://other.example)\n<script>",
                               "url": BASE+"/apps/deck/#/board/1/card/11", "card_id": 11, "board_id": 1, "board_name": "Проект"}])
        self.assertIn(r"Тест\]", text)
        self.assertIn(r"\<script\>", text)
        self.assertIn("доска «Проект»", text)


class ProtocolLinkFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        env = patch.dict(os.environ, {"REVIEW_DB_PATH": str(Path(temporary.name)/"state.sqlite3"),
                          "ALLOWED_TELEGRAM_USER_IDS": "101,202", "NEXTCLOUD_PUBLIC_URL": BASE}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        store.initialize()
        draft = store.save_draft(101, "meeting.md", "- 00:01 Подготовить план", {
            "tasks": [{"title": "Первое предложение"}, {"title": "Второе предложение"}],
            "wiki_draft": {"title": "Протокол", "body": "Итоги встречи"}, "calendar_events": [],
        }, source_recording_name="meeting.ogg")
        items = store.list_items(draft, 101)
        self.tasks = [item for item in items if item["kind"] == "task"]
        self.wiki = next(item for item in items if item["kind"] == "wiki")
        for task in self.tasks:
            store.change_payload(task["id"], 101, {"board_id": 1, "stack_id": 2})
        self.assertTrue(store.claim_publish(self.wiki["id"], 101))
        store.complete_publish(self.wiki["id"], URL)
        self.wiki = store.get_item(self.wiki["id"], 101)
        self.text = "# Протокол\n\nРучное дополнение владельца.\n"
        self.version = 1
        self.cards, self.puts, self.posts = {}, [], []
        self.page = {"id": 801, "title": "Протокол", "parentId": 800, "filePath": "", "fileName": "Протокол.md"}
        self.collectives = [{"id": 5, "name": "Проекты", "canEdit": True}]
        # Actual payload destination is chosen by the owner before publication.
        with store._connect() as db:
            import json
            value = {**self.wiki["payload"], "collective_id": 5, "collective_name": "Проекты"}
            db.execute("UPDATE items SET payload_json=? WHERE id=?", (json.dumps(value), self.wiki["id"]))
        self.wiki = store.get_item(self.wiki["id"], 101)
        replacements = {
            "list_collectives": AsyncMock(side_effect=lambda: copy.deepcopy(self.collectives)),
            "list_boards": AsyncMock(return_value=[{"id": 1, "title": "Проект"}]),
            "list_stacks": AsyncMock(side_effect=lambda board: [{"id": 9, "cards": list(copy.deepcopy(self.cards).values())}]),
            "_json": AsyncMock(side_effect=self.json_request), "_request": AsyncMock(side_effect=self.request),
            "_configuration": lambda: (BASE, "person", "synthetic"),
            "resolve_source_links": AsyncMock(return_value=["Запись: "+BASE+"/f/1", "Расшифровка: "+BASE+"/f/2"]),
        }
        for name, value in replacements.items():
            patcher = patch.object(nc, name, new=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.query = SimpleNamespace(from_user=SimpleNamespace(id=101),
            message=SimpleNamespace(answer=AsyncMock()), answer=AsyncMock(), data="")

    async def json_request(self, method, path, **kwargs):
        if method == "POST":
            self.posts.append((path, kwargs))
            return {"page": copy.deepcopy(self.page)}
        if path.endswith("/pages"):
            return {"pages": [{"id": 800, "parentId": 0, "fileName": "Readme.md"}, copy.deepcopy(self.page)]}
        if path.endswith("user_folder"):
            return {"user_folder": "/.Collectives"}
        raise AssertionError((method, path))

    async def request(self, method, path, **kwargs):
        if method == "GET":
            return 200, self.text.encode(), {"ETag": f'"v{self.version}"'}
        self.assertEqual(method, "PUT")
        expected = kwargs.get("extra_headers", {}).get("If-Match")
        if expected is not None and expected != f'"v{self.version}"':
            raise nc.NextcloudError("Synthetic conflict", status=412)
        self.puts.append((path, kwargs))
        self.text = kwargs["data"].decode()
        self.version += 1
        return 204, b""

    def publish_task(self, number=0, card_id=11):
        task = self.tasks[number]
        self.assertTrue(store.claim_publish(task["id"], 101))
        store.complete_publish(task["id"], f"{BASE}/apps/deck/#/board/1/card/{card_id}")
        self.cards[card_id] = {"id": card_id, "title": f"Настоящее название {card_id}", "stackId": 9}
        return store.get_item(task["id"], 101)

    async def stage(self):
        await links.stage(self.query.message, 101, self.wiki["id"])
        return self.query.message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data

    async def confirm(self, button, *, user=101):
        query = SimpleNamespace(from_user=SimpleNamespace(id=user), message=self.query.message,
                                answer=AsyncMock(), data=button)
        await actions.action_callback(query)

    async def test_article_first_then_phased_cards_update_same_page_without_duplicates(self):
        # Uses actual page-creation code with the same later refresh path.
        await nc.create_collective_page(self.wiki)
        self.assertEqual(len(self.posts), 1)
        self.assertNotIn("/card/11", self.text)
        self.assertIn("без подтверждённой публикации: 2", self.text)
        self.publish_task()
        button = await self.stage()
        self.assertNotIn("/card/11", self.text)  # preview does not write
        await self.confirm(button)
        self.assertIn("доска «Проект»", self.text)
        self.assertIn("Настоящее название 11", self.text)
        self.publish_task(1, 12)
        await self.confirm(await self.stage())
        self.assertNotIn(links.PREFIX, self.text)
        self.assertEqual(self.text.count("/card/11)"), 1)
        self.assertEqual(self.text.count("/card/12)"), 1)
        self.assertEqual(len(self.posts), 1)
        count = len(self.puts)
        await links.stage(self.query.message, 101, self.wiki["id"])
        self.assertEqual(len(self.puts), count)
        self.assertIn("уже актуальны", self.query.message.answer.await_args.args[0])

    async def test_automatic_project_publication_requires_verified_destination_and_runs_once(self):
        draft = store.save_draft(101, "meeting.md", "Согласованный текст", {
            "wiki_draft": {"title": "Итоги", "body": "Краткий итог"},
        })
        with patch("project_wiki.article_destination", new=AsyncMock(return_value={})) as destination:
            self.assertFalse(await review.publish_project_article(self.query.message, draft, 101))
            destination.assert_awaited_once()
        with patch("project_wiki.article_destination", new=AsyncMock(
                   return_value={"collective_id": 5, "collective_name": "Проекты"})):
            self.assertTrue(await review.publish_project_article(self.query.message, draft, 101))
            self.assertFalse(await review.publish_project_article(self.query.message, draft, 101))
        self.assertEqual(len(self.posts), 1)

    async def test_article_created_after_cards_has_actual_ids_immediately(self):
        self.publish_task()
        await nc.create_collective_page(self.wiki)
        self.assertIn("доска «Проект»", self.text)
        self.assertIn("## Полная расшифровка после проверки", self.text)
        self.assertIn("Подготовить план", self.text)

    async def test_native_move_and_rename_are_reflected_and_duplicate_references_collapsed(self):
        self.publish_task()
        self.publish_task(1, 11)
        rows, pending, missing = await links.references(self.wiki)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "Настоящее название 11")
        self.assertEqual((pending, missing), (0, 0))

    async def test_manual_changes_outside_block_preserved_and_inside_block_refused(self):
        self.publish_task()
        await self.confirm(await self.stage())
        self.text += "\nПроверено владельцем: добавить приложение."
        self.version += 1
        self.publish_task(1, 12)
        await self.confirm(await self.stage())
        self.assertTrue(self.text.endswith("Проверено владельцем: добавить приложение."))
        self.text = self.text.replace("доска «Проект»", "Название изменено")
        self.version += 1
        with self.assertRaisesRegex(ValueError, "вручную"):
            await self.stage()

    async def test_page_or_card_changes_after_preview_cancel_without_put(self):
        self.publish_task()
        button = await self.stage()
        self.text += "\nИзменение из Wiki"
        self.version += 1
        await self.confirm(button)
        self.assertEqual(self.puts, [])
        button = await self.stage()
        self.publish_task(1, 12)
        await self.confirm(button)
        self.assertEqual(self.puts, [])

    async def test_foreign_repeated_and_concurrent_confirmation_write_once(self):
        self.publish_task()
        button = await self.stage()
        await self.confirm(button, user=202)
        self.assertEqual(self.puts, [])
        await asyncio.gather(self.confirm(button), self.confirm(button))
        await self.confirm(button)
        self.assertEqual(len(self.puts), 1)

    async def test_revoked_rights_do_not_fall_back_to_cached_links(self):
        self.publish_task()
        button = await self.stage()
        self.collectives.clear()
        await self.confirm(button)
        self.assertEqual(self.puts, [])
        self.collectives.append({"id": 5, "name": "Проекты"})
        nc.list_boards.return_value = []
        with self.assertRaises(ValueError):
            await self.stage()
        self.assertEqual(self.puts, [])

    async def test_missing_native_card_is_removed_without_invented_link(self):
        self.publish_task()
        await self.confirm(await self.stage())
        self.cards.clear()
        await self.confirm(await self.stage())
        self.assertNotIn("/card/11", self.text)
        self.assertIn("не найденных на доступных досках: 1", self.text)

    async def test_conditional_race_rejected_with_412_is_safe_to_preview_again(self):
        self.publish_task()
        button = await self.stage()
        original = self.request
        async def race(method, path, **kwargs):
            if method == "PUT":
                self.version += 1
                self.text += "\nПравка одновременно с подтверждением"
            return await original(method, path, **kwargs)
        nc._request.side_effect = race
        await self.confirm(button)
        self.assertEqual(self.puts, [])
        self.assertIn("одновременно", self.text)
        with store._connect() as db:
            self.assertEqual(db.execute("SELECT phase FROM object_actions").fetchone()[0], "cancelled")
        nc._request.side_effect = original
        await self.stage()  # no indefinite block after a definite precondition rejection

    async def test_timeout_after_put_is_attention_and_never_repeated_on_restart(self):
        self.publish_task()
        button = await self.stage()
        original = self.request
        async def uncertain(method, path, **kwargs):
            result = await original(method, path, **kwargs)
            if method == "PUT":
                raise TimeoutError("Synthetic lost response")
            return result
        nc._request.side_effect = uncertain
        await self.confirm(button)
        store.recover_interrupted_materials()
        await self.confirm(button)
        self.assertEqual(len(self.puts), 1)
        with self.assertRaisesRegex(ValueError, "требует проверки"):
            await self.stage_after_forcing_change()

    async def stage_after_forcing_change(self):
        self.publish_task(1, 12)
        return await self.stage()

    async def test_real_routing_repeat_wiki_publish_refreshes_instead_of_posting_another_page(self):
        self.publish_task()
        dispatcher, router = Dispatcher(), Router()
        dispatcher.update.outer_middleware(IdentityMiddleware())
        router.callback_query.register(review.publish_callback, F.data.startswith("r:publish:"))
        router.callback_query.register(review.protocol_links_callback, F.data.startswith("r:links:"))
        router.callback_query.register(actions.action_callback, F.data.startswith("o:"))
        dispatcher.include_router(router)
        session = SyntheticSession()
        bot = Bot("999:synthetic-test-token", session=session)
        sequence = 0
        async def click(data):
            nonlocal sequence
            sequence += 1
            user = User(id=101, is_bot=False, first_name="Synthetic")
            message = Message(message_id=sequence, date=datetime.now(timezone.utc),
                              chat=Chat(id=101, type="private"), from_user=user, text="Статья")
            await dispatcher.feed_update(bot, Update(update_id=sequence, callback_query=CallbackQuery(
                id=str(sequence), from_user=user, message=message, chat_instance="synthetic", data=data)))
        with patch("identity.validate_current", new=AsyncMock()):
            await click("r:publish:"+self.wiki["id"])
            button = session.calls[-1].reply_markup.inline_keyboard[0][0].callback_data
            self.assertEqual(self.posts, [])
            await click(button)
            self.assertEqual(self.posts, [])
            self.assertEqual(len(self.puts), 1)
            await click("r:links:"+self.wiki["id"])
            self.assertIn("уже актуальны", session.calls[-1].text)


class ConditionalWebDavTests(unittest.IsolatedAsyncioTestCase):
    async def test_read_headers_size_limit_and_http_status_use_same_personal_request(self):
        chunks, status = [b"first", b"second"], 200
        class Response:
            headers = {"ETag": '"native-version"'}
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            @property
            def status(self): return status
            @property
            def content(self): return self
            async def iter_chunked(self, size):
                for chunk in chunks:
                    yield chunk
        class Session:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            def request(self, *args, **kwargs): return Response()
        credential = SimpleNamespace(base=BASE, login="person", password="synthetic")
        with patch("identity.credentials", return_value=credential), patch("identity.tls_options", return_value={"ssl": True}), \
             patch.object(nc.aiohttp, "ClientSession", Session):
            result = await nc._request("GET", "/file", include_headers=True, response_limit=20)
            self.assertEqual(result, (200, b"firstsecond", {"ETag": '"native-version"'}))
            with self.assertRaises(nc.NextcloudError):
                await nc._request("GET", "/file", include_headers=True, response_limit=5)
            status = 412
            with self.assertRaises(nc.NextcloudError) as error:
                await nc._request("PUT", "/file", data=b"synthetic", extra_headers={"If-Match": '"old"'})
            self.assertEqual(error.exception.status, 412)


if __name__ == "__main__":
    unittest.main()
