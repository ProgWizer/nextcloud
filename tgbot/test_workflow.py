import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import nextcloud_objects as nc
import review_ui as review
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

    def test_whole_summary_edit_mode_round_trips(self):
        mode = "protocol-replace:abcdef012345:" + "a" * 64
        store.set_input_mode(101, mode)
        self.assertEqual(store.get_input_mode(101), mode)
        store.set_input_mode(101, None)
        self.assertIsNone(store.get_input_mode(101))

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
        token = store.save_api_approval(
            101, "test.md", "Проверенный текст", "task", source_recording_name="source.ogg"
        )
        store.initialize()
        self.assertIsNone(store.consume_api_approval(token, 202))
        approved = store.consume_api_approval(token, 101)
        self.assertEqual(approved["mode"], "task")
        self.assertEqual(approved["approved_text"], "Проверенный текст")
        self.assertEqual(approved["source_recording_name"], "source.ogg")
        self.assertIsNone(store.consume_api_approval(token, 101))

    def test_existing_database_schema_is_migrated(self):
        with store._connect() as connection:
            connection.execute("ALTER TABLE drafts DROP COLUMN source_recording_name")
            connection.execute("ALTER TABLE api_approvals DROP COLUMN source_recording_name")
        store.initialize()
        draft_id = store.save_draft(101, "legacy.md", "текст", {
            "tasks": [{"title": "Тест"}], "wiki_draft": {}, "calendar_events": [],
        }, source_recording_name="legacy.ogg")
        self.assertEqual(store.list_items(draft_id, 101)[0]["source_recording_name"], "legacy.ogg")


class EventFormattingTests(unittest.TestCase):
    def test_due_dates_accept_local_formats_but_events_need_time_zone(self):
        self.assertEqual(nc.normalise_due_date("2026-10-15")[:10], "2026-10-15")
        self.assertEqual(nc.normalise_due_date("15.10.2026")[:10], "2026-10-15")
        self.assertEqual(nc.normalise_due_date("15 октября 2026")[:10], "2026-10-15")
        self.assertEqual(
            nc.parse_event_time("2026-10-15T14:00", timezone_name="Europe/Moscow").isoformat(),
            "2026-10-15T14:00:00+03:00",
        )

    def test_event_time_accepts_russian_local_time_and_rejects_date_only(self):
        parsed = nc.parse_event_time("15 октября 2026 в 14:30", timezone_name="Europe/Moscow")
        self.assertEqual(parsed.isoformat(), "2026-10-15T14:30:00+03:00")
        with self.assertRaises(ValueError):
            nc.parse_event_time("15.10.2026", timezone_name="Europe/Moscow")

    def test_ics_text_cannot_inject_new_property(self):
        escaped = nc._ics_escape("Встреча\nATTENDEE:attacker@example.com")
        self.assertNotIn("\nATTENDEE:", escaped)
        folded = nc._ics_fold("SUMMARY:" + "Пример" * 40)
        self.assertTrue(all(len(line.encode("utf-8")) <= 75 for line in folded.split("\r\n")))

    def test_public_links_require_explicit_valid_nextcloud_address(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(nc.NextcloudError):
                nc.validate_public_url()
        with patch.dict(os.environ, {"NEXTCLOUD_PUBLIC_URL": "ftp://nextcloud.example"}):
            with self.assertRaises(nc.NextcloudError):
                nc.validate_public_url()
        with patch.dict(os.environ, {"NEXTCLOUD_PUBLIC_URL": "https://cloud.example"}):
            self.assertEqual(nc._public_url("/apps/calendar/"), "https://cloud.example/apps/calendar/")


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
        with tempfile.TemporaryDirectory() as folder, \
             patch.dict(os.environ, {"NEXTCLOUD_PUBLIC_URL": "http://nextcloud.example",
                                     "REVIEW_DB_PATH": str(Path(folder) / "state.sqlite3")}), \
             patch.object(nc, "_json", new=AsyncMock(return_value={"id": 42})) as create:
            store.initialize()
            await nc.create_card(item)
        payload = create.await_args.kwargs["json_data"]
        self.assertIn("Александр · аккаунт не выбран", payload["description"])
        self.assertEqual(payload["description"].count("Александр"), 1)
        self.assertNotIn("Источник: письменное поручение.", payload["description"])
        self.assertNotIn("/Транскрибация встреч/", payload["description"])


class CollectivesPublishingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import identity
        self.enterContext(identity.service_scope())

    async def test_page_contains_checked_transcript_and_resolved_sources(self):
        item = {
            "id": "safe-item", "source_name": "meeting.md", "source_recording_name": "meeting.ogg",
            "approved_text": "Обсудили бюджет. [СКРЫТО: персональные данные]",
            "payload": {"collective_id": 4, "collective_name": "Протоколы встреч",
                        "title": "Итоги встречи", "body": "Решили подготовить смету."},
        }
        pages = {"pages": [{"id": 7, "fileName": "Readme.md", "parentId": 0}]}
        created = {"page": {"id": 9, "fileName": "Итоги встречи.md", "filePath": ""}}
        async def json_side_effect(method, path, **kwargs):
            if method == "GET" and path.endswith("/pages"):
                return pages
            if method == "POST":
                return created
            return {"user_folder": "/.Collectives"}
        with patch.dict(os.environ, {"NEXTCLOUD_BASE_URL": "http://nextcloud", "NEXTCLOUD_USER": "meetingbot",
                                     "NEXTCLOUD_PASSWORD": "unit-test", "NEXTCLOUD_PUBLIC_URL": "http://nc.example"}), \
             patch.object(nc, "resolve_source_links", new=AsyncMock(return_value=[
                 "Оригинальная запись: http://nc.example/file/1", "Расшифровка: http://nc.example/file/2",
             ])), patch.object(nc, "_json", new=AsyncMock(side_effect=json_side_effect)), \
             patch.object(nc, "_request", new=AsyncMock(return_value=(201, b""))) as upload:
            link = await nc.create_collective_page(item)
        self.assertIn("fileId=9", link)
        body = upload.await_args.kwargs["data"].decode("utf-8")
        self.assertIn("## Полная расшифровка после проверки", body)
        self.assertIn("[СКРЫТО: персональные данные]", body)
        self.assertIn("[Оригинальная запись](http://nc.example/file/1)", body)
        self.assertIn("[Расшифровка](http://nc.example/file/2)", body)

    async def test_page_is_not_created_without_checked_transcript(self):
        item = {"id": "safe-item", "source_name": "meeting.md", "approved_text": "",
                "payload": {"collective_id": 4, "collective_name": "Протоколы", "title": "Итоги", "body": "Текст"}}
        with patch.object(nc, "_json", new=AsyncMock()) as request:
            with self.assertRaises(ValueError):
                await nc.create_collective_page(item)
        request.assert_not_awaited()


class CalendarPublishingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import identity
        self.enterContext(identity.service_scope())

    async def test_event_is_uploaded_once_with_local_timezone_and_source_links(self):
        item = {
            "id": "event-safe-1", "source_name": "meeting.md", "source_recording_name": "meeting.ogg",
            "payload": {"calendar_url": "/remote.php/dav/calendars/meetingbot/meetings/",
                        "title": "Планирование", "start": "2026-10-15T14:00:00+03:00",
                        "end": "2026-10-15T14:45:00+03:00", "details": "Обсудить план",
                        "evidence_quote": "Давайте встретимся", "timecode": "00:01:10"},
        }
        with patch.dict(os.environ, {"NEXTCLOUD_BASE_URL": "http://nextcloud", "NEXTCLOUD_USER": "meetingbot",
                                     "NEXTCLOUD_PASSWORD": "unit-test", "NEXTCLOUD_PUBLIC_URL": "http://nc.example"}), \
             patch.object(nc, "resolve_source_links", new=AsyncMock(return_value=["Расшифровка: http://nc.example/file/2"])), \
             patch.object(nc, "_request", new=AsyncMock(return_value=(201, b""))) as upload:
            result = await nc.create_event(item)
        self.assertIn("apps/calendar", result)
        args = upload.await_args
        self.assertTrue(args.args[1].endswith("meeting-event-safe-1.ics"))
        self.assertEqual(args.kwargs["extra_headers"]["If-None-Match"], "*")
        data = args.kwargs["data"].decode("utf-8")
        self.assertIn("DTSTART;TZID=Europe/Moscow:20261015T140000", data)
        self.assertIn("DTEND;TZID=Europe/Moscow:20261015T144500", data)
        unfolded = data.replace("\r\n ", "")
        self.assertIn("Расшифровка: http://nc.example/file/2", unfolded)

    async def test_calendar_list_requires_write_privilege(self):
        xml = '''<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
          <d:response><d:href>/remote.php/dav/calendars/meetingbot/read/</d:href>
            <d:propstat><d:prop><d:displayname>Только чтение</d:displayname><d:resourcetype><c:calendar/></d:resourcetype>
              <d:current-user-privilege-set><d:privilege><d:read/></d:privilege></d:current-user-privilege-set>
            </d:prop></d:propstat></d:response>
          <d:response><d:href>/remote.php/dav/calendars/meetingbot/write/</d:href>
            <d:propstat><d:prop><d:displayname>Запись разрешена</d:displayname><d:resourcetype><c:calendar/></d:resourcetype>
              <d:current-user-privilege-set><d:privilege><d:bind/></d:privilege></d:current-user-privilege-set>
              <c:supported-calendar-component-set><c:comp name="VEVENT"/></c:supported-calendar-component-set>
            </d:prop></d:propstat></d:response>
        </d:multistatus>'''.encode("utf-8")
        with patch.dict(os.environ, {"NEXTCLOUD_BASE_URL": "http://nextcloud", "NEXTCLOUD_USER": "meetingbot",
                                     "NEXTCLOUD_PASSWORD": "unit-test"}), \
             patch.object(nc, "_request", new=AsyncMock(return_value=(207, xml))):
            calendars = await nc.list_calendars()
        self.assertEqual([c["name"] for c in calendars], ["Запись разрешена"])


class RecordingRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_recovery_matches_unique_upload_timestamp_not_only_filename(self):
        folders = {
            "Записи": [
                {"name": "2026-10-09_10-00-00_aaaaaa_report.wav", "size": 100, "modified": "2026-10-09T10:00:00Z"},
                {"name": "2026-10-09_10-05-00_bbbbbb_report.wav", "size": 100, "modified": "2026-10-09T10:05:00Z"},
            ],
            "Сырые": [{"name": "2026-10-09_10-00-00_aaaaaa_report.md", "size": 10}],
            "Проверенные": [],
        }
        async def list_folder(folder):
            return folders[folder]
        with patch.dict(os.environ, {"NEXTCLOUD_RECORDINGS_FOLDER": "Записи",
                                     "NEXTCLOUD_RAW_FOLDER": "Сырые",
                                     "NEXTCLOUD_PROCESSED_FOLDER": "Проверенные"}), \
             patch.object(nc, "_list_folder_files", new=AsyncMock(side_effect=list_folder)):
            pending = await nc.list_untranscribed_recordings()
        self.assertEqual([item["name"] for item in pending], ["2026-10-09_10-05-00_bbbbbb_report.wav"])


class DeckPaginationTests(unittest.IsolatedAsyncioTestCase):
    async def test_deck_cards_are_paginated_without_silent_truncation(self):
        message = type("FakeMessage", (), {"answer": AsyncMock()})()
        cards = [{"id": index + 1, "title": f"Задача {index + 1}", "done": False}
                 for index in range(41)]
        with patch.object(nc, "list_boards", new=AsyncMock(return_value=[{"id": 5, "title": "[ТЕСТ] Доска"}])), \
             patch.object(nc, "list_stacks", new=AsyncMock(return_value=[{"id": 7, "title": "Входящие", "cards": cards}])):
            await review._show_deck_board(message, 5, page=1)
        text = message.answer.await_args.args[0]
        markup = message.answer.await_args.kwargs["reply_markup"]
        self.assertIn("41 карточек", text)
        self.assertIn("Страница 2 из 2", text)
        self.assertEqual(markup.inline_keyboard[0][0].callback_data, "d:c:5:7:41")
        self.assertIn("Входящие", markup.inline_keyboard[0][0].text)
        self.assertEqual(markup.inline_keyboard[1][0].callback_data, "d:p:5:0")
        callbacks = {b.callback_data for row in markup.inline_keyboard for b in row}
        self.assertIn('d:back', callbacks)
        self.assertIn('m:home', callbacks)

    async def test_board_picker_has_navigation_after_first_thirty(self):
        message = type("FakeMessage", (), {"answer": AsyncMock()})()
        boards = [{"id": index + 1, "title": f"Доска {index + 1}"} for index in range(31)]
        with patch.object(nc, "list_boards", new=AsyncMock(return_value=boards)):
            await review._show_deck_boards(message, page=1)
        text = message.answer.await_args.args[0]
        markup = message.answer.await_args.kwargs["reply_markup"]
        self.assertIn("Страница 2 из 2", text)
        self.assertEqual(markup.inline_keyboard[0][0].callback_data, "d:b:31")
        self.assertEqual(markup.inline_keyboard[1][0].callback_data, "d:bp:0")

    async def test_missing_public_url_blocks_publish_before_nextcloud_reads(self):
        item = {"kind": "task", "payload": {"title": "Тест"}}
        with patch.dict(os.environ, {}, clear=True), \
             patch.object(nc, "list_boards", new=AsyncMock()) as list_boards:
            problem = await review._preflight(item)
        self.assertIn("внешний адрес Nextcloud", problem)
        list_boards.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
