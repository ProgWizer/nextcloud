from datetime import datetime, timedelta
from contextlib import nullcontext
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import bitrix_schedule
from telemost_jobs import parse_project_aliases, route_project
from bitrix_schedule import MOSCOW, due_event
from speaker_diarization import labels_for_segments


class BitrixScheduleTests(unittest.TestCase):
    def test_main_card_shows_check_heartbeat_and_final_summary(self):
        from telemost_ui import processing_status

        with patch("telemost_ui.time.time", return_value=160):
            text = processing_status({"status": "checking"},
                                     {"state": "running", "phase": "checking", "updated_at": 107},
                                     automatic=True)
        self.assertIn("Проверяю текст", text)
        self.assertIn("суммаризацию автоматически", text)
        self.assertIn("Прошло 50 сек.", text)
        self.assertEqual(processing_status({"protocol_text": "Итоги"}, None, automatic=True),
                         "Суммаризация готова.")

    def test_project_dictionary_uses_editable_markdown_list(self):
        self.assertEqual(parse_project_aliases(
            "# Проекты\n\n* Еженедельное обсуждение = Продукт\n- Поставки и сроки → Логистика\n"),
            {"Еженедельное обсуждение": "Продукт", "Поставки и сроки": "Логистика"})
        with self.assertRaises(ValueError):
            parse_project_aliases("- Планёрка → Продукт\n- Планёрка → Логистика\n")

    def test_project_routing_uses_prefix_alias_and_explicit_conflict(self):
        product = {"id": 11, "title": "Продукт"}
        logistics = {"id": 12, "title": "Логистика"}
        boards = [product, logistics]
        title = "Еженедельное обсуждение продукта"
        aliases = {title: "Продукт"}
        self.assertEqual(route_project(boards, title, "", aliases), (product, title))
        self.assertEqual(route_project(boards, "Продукт — " + title, "", aliases), (product, title))
        self.assertEqual(route_project(boards, title, "Логистика", aliases), (logistics, title))
        self.assertIsNone(route_project(boards, "Продукт — " + title, "Логистика", aliases)[0])
        self.assertIsNone(route_project(boards, title, "Неизвестный проект", aliases)[0])
        self.assertIsNone(route_project(boards, title, "", aliases | {"обсуждение продукта": "Логистика"})[0])

    def setUp(self):
        self.now = datetime(2026, 11, 17, 16, 10, 15, tzinfo=MOSCOW)
        self.event = {
            "ID": "5653", "OWNER_ID": "103", "SECTION_ID": "81", "CAL_TYPE": "user",
            "ACTIVE": "Y", "DELETED": "N", "DT_SKIP_TIME": "N", "MEETING_STATUS": "Q",
            "ATTENDEE_LIST": [{"id": 103, "status": "Q"}],
            "DATE_FROM": "17.11.2026 16:10:00", "DATE_TO": "17.11.2026 17:10:00",
            "TZ_FROM": "Europe/Moscow", "TZ_TO": "Europe/Moscow", "NAME": "Логистика — тест",
            "DESCRIPTION": '<a href="https://telemost.yandex.ru/j/12345678">Встреча</a>',
        }

    def test_due_event_uses_portal_timezone_and_stable_receipt_after_reschedule(self):
        key, link, title, meeting = due_event(self.event, self.now)
        self.assertEqual(meeting["event_id"], "5653")
        self.assertEqual((link, title), ("https://telemost.yandex.ru/j/12345678", "Логистика — тест"))
        edited = self.event | {"DATE_FROM": "17.11.2026 16:20:00", "NAME": "Новое название"}
        self.assertIsNone(due_event(edited, self.now))
        self.assertEqual(due_event(edited, self.now + timedelta(minutes=10))[0], key)

    def test_excludes_uninvited_cancelled_declined_and_ambiguous_events(self):
        for change in ({"ATTENDEE_LIST": []}, {"ATTENDEE_LIST": [{"id": 91, "status": "H"}]},
                       {"ATTENDEE_LIST": [{"id": 103, "status": "N"}]}, {"ACTIVE": "N"}, {"DELETED": "Y"},
                       {"MEETING_STATUS": "N"}, {"DT_SKIP_TIME": "Y"},
                       {"DESCRIPTION": self.event["DESCRIPTION"] + " https://telemost.yandex.ru/j/87654321 https://telemost.yandex.ru/j/12348765"},
                       {"DATE_TO": "17.11.2026 16:10:10"}):
            with self.subTest(change=change):
                self.assertIsNone(due_event(self.event | change, self.now))

    def test_invitation_works_in_other_sections_and_origin_calendars(self):
        for kind, owner in [('user', '91'), ('group', '7'), ('company_calendar', '0')]:
            with self.subTest(kind=kind):
                event = self.event | {'SECTION_ID': '999', 'SECT_ID': '999', 'CAL_TYPE': kind,
                                      'OWNER_ID': owner, 'PRIVATE_EVENT': 'Y'}
                self.assertIsNotNone(due_event(event, self.now))

    def test_copies_of_same_occurrence_have_one_receipt_but_dates_are_distinct(self):
        event = self.event | {'PARENT_ID': '5653', 'RRULE': {'FREQ': 'DAILY'}}
        copy = event | {'ID': '9999', 'SECTION_ID': '999', 'OWNER_ID': '91'}
        self.assertEqual(due_event(event, self.now)[0], due_event(copy, self.now)[0])
        tomorrow = copy | {'DATE_FROM': '18.11.2026 16:10:00', 'DATE_TO': '18.11.2026 17:10:00'}
        self.assertNotEqual(due_event(event, self.now)[0], due_event(tomorrow, self.now + timedelta(days=1))[0])

    def test_removed_invitation_and_rescheduled_time_are_read_before_start(self):
        self.assertIsNone(due_event(self.event | {'ATTENDEE_LIST': []}, self.now))
        self.assertIsNone(due_event(self.event | {'DATE_FROM': '17.11.2026 17:10:00',
                                                'DATE_TO': '17.11.2026 18:10:00'}, self.now))

    def test_review_belongs_to_host_instead_of_service_creator(self):
        result = due_event(self.event | {'MEETING_HOST': '91', 'CREATED_BY': '103'}, self.now)
        self.assertEqual(result[3]['creator_id'], '91')
        self.assertIn('91', result[3]['attendees'])
        fallback = due_event(self.event | {'MEETING_HOST': 'invalid', 'CREATED_BY': '92'}, self.now)
        self.assertEqual(fallback[3]['creator_id'], '92')

    def test_speaker_labels_keep_identity_and_mark_ambiguous_turns(self):
        segments = [SimpleNamespace(start=start, end=end)
                    for start, end in ((0, 2), (3, 4), (5, 6), (8, 9), (10, 11))]
        turns = [(0, 2, "A"), (3, 4, "B"), (5, 6, "A"), (8, 8.5, "A"), (8.5, 9, "B")]
        self.assertEqual(labels_for_segments(segments, turns),
                         ["Спикер 1", "Спикер 2", "Спикер 1", "Несколько спикеров", "Спикер не определён"])

    def test_primary_and_project_in_html_description(self):
        description = ('<p>Проект: Логистика</p><p>Основная: '
                       '<a href="https://telemost.yandex.ru/j/12345678">Войти</a></p>'
                       '<p>Резервная: https://telemost.yandex.ru/j/87654321</p>')
        _, link, _, meeting = due_event(self.event | {"DESCRIPTION": description}, self.now)
        self.assertEqual(link, "https://telemost.yandex.ru/j/12345678")
        self.assertEqual(meeting["project"], "Логистика")
        self.assertEqual(meeting["backup"], "https://telemost.yandex.ru/j/87654321")

    def test_two_unlabelled_links_keep_order_and_ignore_duplicates(self):
        first = "https://telemost.yandex.ru/j/12345678"
        second = "https://telemost.yandex.ru/j/87654321"
        _, link, _, meeting = due_event(self.event | {"DESCRIPTION": f"{first}\n{first}\n{second}"}, self.now)
        self.assertEqual((link, meeting["backup"]), (first, second))

    def test_calendar_invitees_are_recorded_for_access_regardless_of_response(self):
        event = self.event | {"ATTENDEE_LIST": [
            {"id": 91, "status": "Y"}, {"id": 91, "status": "Q"},
            {"id": 92, "status": "N"}, {"id": 103, "status": "H"},
            {"id": 94, "status": "H"}, {"id": "D1", "status": "Q"},
        ]}
        self.assertEqual(due_event(event, self.now)[3]["attendees"], ["91", "92", "94"])


class BitrixProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_ready_copy_is_claimed_once_and_a_stale_claim_is_never_sent(self):
        account = SimpleNamespace(uid="test", base="https://nextcloud.example")
        backend = SimpleNamespace(allowed_user_ids=lambda: {101}, generate_protocol=AsyncMock())
        allowed = {"id": "first", "kind": "meeting", "status": "passed",
                   "protocol_text": "", "checked_text": "Проверено", "generation_state": "ready"}
        stale = allowed | {"id": "second"}
        with patch.dict(os.environ, {"BITRIX_WEBHOOK_FILE": "configured",
                                    "BITRIX_RECORDING_TELEGRAM_ID": "101",
                                    "BITRIX_RECORDING_NEXTCLOUD_UID": "test", "OPENAI_API_KEY": "configured"}), \
             patch.object(bitrix_schedule, "_profile", return_value={"user": 101, "uid": "test"}), \
             patch.object(bitrix_schedule.identity, "acting_as", return_value=nullcontext()), \
             patch.object(bitrix_schedule.identity, "credentials", return_value=account), \
             patch.object(bitrix_schedule.identity, "validate_current", new=AsyncMock()), \
             patch.object(bitrix_schedule, "ready_protocols", return_value=[allowed, stale]), \
             patch.object(bitrix_schedule.telemost_jobs, "private_chat_recording", return_value=False), \
             patch.object(bitrix_schedule.store, "generation_version", return_value="v1"), \
             patch.object(bitrix_schedule.store, "claim_generation", side_effect=[allowed, None]) as claim:
            await bitrix_schedule.generate_ready(backend, bot=None)
        self.assertEqual(claim.call_count, 2)
        backend.generate_protocol.assert_awaited_once()
        self.assertEqual(backend.generate_protocol.await_args.args[0], allowed)


class RecordingScreenTests(unittest.TestCase):
    def test_calendars_have_independent_controls(self):
        from telemost_ui import calendar_recording_screen

        account = SimpleNamespace(uid="test")
        with patch("telemost_schedule.is_enabled", return_value=True), \
             patch.object(bitrix_schedule, "availability", return_value=""), \
             patch.object(bitrix_schedule, "is_enabled_for", return_value=False):
            _, markup = calendar_recording_screen(101, account)
        self.assertEqual(markup.inline_keyboard[0][0].callback_data, "tm:schedule:off")
        self.assertEqual(markup.inline_keyboard[1][0].callback_data, "tm:schedule:bitrix-on")
