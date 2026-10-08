import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import nextcloud_objects as nc
import workflow_store as store


class ReviewPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.previous = os.environ.get("REVIEW_DB_PATH")
        os.environ["REVIEW_DB_PATH"] = str(Path(self.temp.name) / "reviews.sqlite3")
        store.initialize()

    def tearDown(self):
        if self.previous is None:
            os.environ.pop("REVIEW_DB_PATH", None)
        else:
            os.environ["REVIEW_DB_PATH"] = self.previous
        self.temp.cleanup()

    def test_owner_isolation_and_one_time_publish_claim(self):
        transcript = "- **00:00:01.000–00:00:04.000** Иван, подготовь смету.\n"
        draft_id = store.save_draft(101, "test.md", transcript, {
            "tasks": [{"title": "Подготовить смету", "description": "По поручению", "assignee": "Иван",
                       "due_date": None, "board": None, "evidence_quote": "Иван, подготовь смету.",
                       "timecode": "00:00:01.000", "clarification": "Выбрать доску"}],
            "wiki_draft": {"title": "", "body": ""}, "calendar_events": [],
        })
        item = store.list_items(draft_id, 101)[0]
        self.assertIsNone(store.get_item(item["id"], 202))
        self.assertTrue(store.citation_valid(item))
        store.initialize()  # Simulate a restarted bot using the same volume.
        self.assertTrue(store.claim_publish(item["id"], 101))
        self.assertFalse(store.claim_publish(item["id"], 101))
        self.assertFalse(store.reject_item(item["id"], 101))
        store.complete_publish(item["id"], "http://nextcloud.example/card/1")
        self.assertEqual(store.get_item(item["id"], 101)["status"], "done")

    def test_bad_citation_blocks_automatic_trust(self):
        draft_id = store.save_draft(101, "test.md", "- **00:00:01** Подготовить смету.\n", {
            "tasks": [{"title": "Подготовить смету", "evidence_quote": "Поручили Ивану",
                       "timecode": "00:00:01", "assignee": None}],
            "wiki_draft": {}, "calendar_events": [],
        })
        item = store.list_items(draft_id, 101)[0]
        self.assertFalse(store.citation_valid(item))

    def test_api_approval_survives_restart_and_is_single_use(self):
        token = store.save_api_approval(101, "test.md", "Проверенный текст", "task")
        store.initialize()
        self.assertIsNone(store.consume_api_approval(token, 202))
        approved = store.consume_api_approval(token, 101)
        self.assertEqual(approved["mode"], "task")
        self.assertEqual(approved["approved_text"], "Проверенный текст")
        self.assertIsNone(store.consume_api_approval(token, 101))


class EventFormattingTests(unittest.TestCase):
    def test_dates_require_complete_information(self):
        self.assertEqual(nc.normalise_due_date("2026-10-15")[:10], "2026-10-15")
        with self.assertRaises(ValueError):
            nc.parse_event_time("2026-10-15T14:00")
        with self.assertRaises(ValueError):
            nc.normalise_due_date("15 октября")

    def test_ics_text_cannot_inject_new_property(self):
        escaped = nc._ics_escape("Встреча\nATTENDEE:attacker@example.com")
        self.assertNotIn("\nATTENDEE:", escaped)
        folded = nc._ics_fold("SUMMARY:" + "Пример" * 40)
        self.assertTrue(all(len(line.encode("utf-8")) <= 75 for line in folded.split("\r\n")))


class DeckCreationTests(unittest.IsolatedAsyncioTestCase):
    async def test_create_board_posts_only_after_duplicate_check(self):
        with patch.object(nc, "list_boards", new=AsyncMock(return_value=[])), \
             patch.object(nc, "_json", new=AsyncMock(return_value={"id": 17, "title": "[ТЕСТ] Новая доска"})) as create:
            board = await nc.create_board("[ТЕСТ] Новая доска")
        self.assertEqual(board["id"], 17)
        create.assert_awaited_once_with(
            "POST", nc.DECK_PATH + "/boards",
            json_data={"title": "[ТЕСТ] Новая доска", "color": "0082c9"},
        )

    async def test_create_stack_requires_editable_board(self):
        with patch.object(nc, "list_boards", new=AsyncMock(return_value=[])), \
             patch.object(nc, "_json", new=AsyncMock()) as create:
            with self.assertRaises(nc.NextcloudError):
                await nc.create_stack(17, "[ТЕСТ] Новая колонка")
        create.assert_not_awaited()

    async def test_create_stack_posts_on_selected_board(self):
        with patch.object(nc, "list_boards", new=AsyncMock(return_value=[{"id": 17}])), \
             patch.object(nc, "list_stacks", new=AsyncMock(return_value=[])), \
             patch.object(nc, "_json", new=AsyncMock(return_value={"id": 23, "title": "[ТЕСТ] Новая колонка"})) as create:
            stack = await nc.create_stack(17, "[ТЕСТ] Новая колонка")
        self.assertEqual(stack["id"], 23)
        create.assert_awaited_once_with(
            "POST", f"{nc.DECK_PATH}/boards/17/stacks",
            json_data={"title": "[ТЕСТ] Новая колонка", "order": 999},
        )

    async def test_manual_assignee_is_written_to_description(self):
        item = {
            "source_name": "Текстовая задача 2026-10-08 12:00",
            "payload": {
                "board_id": 17, "stack_id": 21, "title": "Подготовить смету",
                "description": "Собрать данные по расходам.", "assignee_custom": "Александр",
                "keywords": [], "evidence_quote": "Подготовить смету",
                "timecode": "", "due_date": None,
            },
        }
        with patch.dict(os.environ, {"NEXTCLOUD_PUBLIC_URL": "http://nextcloud.example"}), \
             patch.object(nc, "_json", new=AsyncMock(return_value={"id": 42})) as create:
            await nc.create_card(item)
        payload = create.await_args.kwargs["json_data"]
        self.assertIn("Ответственный: Александр", payload["description"])
        self.assertIn("Источник: письменное поручение.", payload["description"])
        self.assertNotIn("/Транскрибация встреч/", payload["description"])


if __name__ == "__main__":
    unittest.main()
