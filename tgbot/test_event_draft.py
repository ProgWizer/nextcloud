"""Standalone event requests through the real intake/editor/confirmation path."""
from datetime import datetime, timezone
import base64
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from urllib.parse import unquote, urlparse
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher, F, Router
from aiogram.types import CallbackQuery, Chat, Message, Update, User

import event_draft as events
import identity
from identity_ui import IdentityMiddleware
import intake
import material_ui
import nextcloud_objects as nc
import review_ui as review
from test_phone_flow import SyntheticSession
import workflow_store as store

REFERENCE = datetime(2026, 10, 20, 10, 0, tzinfo=timezone.utc)
REQUEST = "Обсуждение проекта; начало: завтра в 14:00; длительность: 45 минут; календарь: Работа"
CALENDAR = {"name": "Работа", "url_path": "/remote.php/dav/calendars/person/work/"}


def payload(text=REQUEST):
    return events.draft_from_text(text, reference=REFERENCE)["calendar_events"][0]


class EventParsingTests(unittest.TestCase):
    def test_inline_clock_before_date_and_current_year(self):
        value = payload("встреча с представителем логистики в 13:00 28 ноября")
        self.assertEqual(value["title"], "встреча с представителем логистики")
        self.assertEqual(value["start"], "2026-11-28T13:00:00+03:00")
        self.assertEqual(value["end"], "2026-11-28T14:00:00+03:00")
        reference = datetime(2026, 11, 15, 19, tzinfo=timezone.utc)
        self.assertEqual(events.explicit_time("21.10 в 13:00", reference=reference).year, 2026)
        self.assertEqual(events.explicit_time("21:00", date_hint=value["start"]).day, 28)

    def test_clock_time_uses_date_from_meeting_proposal(self):
        start = events.explicit_time("11:00", date_hint="2026-11-17")
        proposal = {"date": "2026-11-17", "duration_minutes": 60, "duration_default": True}
        updated = events.edit(proposal, "start", start.isoformat())
        self.assertEqual(updated["end"], "2026-11-17T12:00:00+03:00")

    def test_explicit_relative_time_anchored_to_request_and_no_implicit_calendar(self):
        value = payload()
        self.assertEqual(value["start"], "2026-10-21T14:00:00+03:00")
        self.assertEqual(value["end"], "2026-10-21T14:45:00+03:00")
        self.assertEqual(value["duration_minutes"], 45)
        self.assertNotIn("calendar_url", value)
        self.assertEqual(events.problems(value), ["календарь с правом создания событий"])

    def test_missing_time_is_not_midnight(self):
        for text in ("Встреча; начало: завтра; длительность: час",
                     "Встреча; дата: 21.10.2026", "Встреча; время: 14:00",
                     "Встреча; начало: 2026-10-21"):
            with self.subTest(text=text):
                value = payload(text)
                self.assertIsNone(value["start"])
                self.assertIn("дата и время начала", events.problems(value))

    def test_separate_date_time_and_fractional_hours(self):
        value = payload("Встреча; дата: 21.10.2026; время: 14:00; длительность: 1,5 часа")
        self.assertEqual(value["end"], "2026-10-21T15:30:00+03:00")
        self.assertEqual(events.duration_minutes("1 час 30 мин"), 90)
        for text in ("0", "-5", "10081", "потом", "0.001 часа"):
            with self.assertRaises(ValueError):
                events.duration_minutes(text)

    def test_start_only_defaults_to_one_hour_including_across_midnight(self):
        value = payload('Встреча; начало: завтра в 23:30')
        self.assertEqual(value['end'], '2026-10-22T00:30:00+03:00')
        self.assertEqual(value['duration_minutes'], 60)
        self.assertTrue(value['duration_default'])
        self.assertEqual(events.problems(value), ['календарь с правом создания событий'])
        explicit = payload('Встреча; начало: завтра в 14:00; конец: 14:20')
        self.assertEqual(explicit['duration_minutes'], 20)
        self.assertFalse(explicit.get('duration_default'))

    def test_conflicting_duplicate_or_end_duration_requires_clarification(self):
        texts = ("Встреча; начало: завтра в 14:00; конец: завтра в 13:00",
                 "Встреча; начало: завтра в 14:00; конец: завтра в 15:00; длительность: 30 минут",
                 "Встреча; начало: завтра в 14:00; длительность: 30; длительность: 60",
                 "Встреча; начало: завтра в 14:00; длительность:")
        for text in texts:
            with self.subTest(text=text):
                value = payload(text)
                self.assertIsNone(value["end"])
                self.assertTrue(value["event_input_errors"])
        value = payload("Встреча; начало: завтра в 14:00; дата: 21.10.2026; время: 16:00; длительность: 30")
        self.assertIsNone(value["start"])

    def test_editing_duration_start_and_end_has_consistent_preview(self):
        value = events.edit(payload(), "duration_minutes", 90)
        self.assertEqual(value["end"], "2026-10-21T15:30:00+03:00")
        value = events.edit(value, "start", "2026-10-21T17:00:00+03:00")
        self.assertEqual(value["end"], "2026-10-21T18:30:00+03:00")
        value = events.edit(value, "end", "2026-10-21T18:00:00+03:00")
        self.assertEqual(value["duration_minutes"], 60)
        with self.assertRaises(ValueError):
            events.edit(value, "end", "2026-10-21T16:00:00+03:00")

    def test_dst_gap_fold_and_explicit_offset(self):
        with patch.dict(os.environ, {"MEETING_TIMEZONE": "Europe/Berlin"}):
            for value in ("2026-03-29 02:30", "2026-10-25 02:30"):
                with self.assertRaises(ValueError):
                    events.explicit_time(value)
            parsed = events.explicit_time("2026-10-25T02:30:00+01:00")
            self.assertEqual(parsed.utcoffset().total_seconds(), 3600)


class EventFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        env = patch.dict(os.environ, {"REVIEW_DB_PATH": str(Path(temporary.name)/"state.sqlite3"),
                         "ALLOWED_TELEGRAM_USER_IDS": "101,202", "MEETING_TIMEZONE": "Europe/Moscow",
                         "NEXTCLOUD_PUBLIC_URL": "https://nextcloud.example"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        store.initialize()
        self.backend = SimpleNamespace(reprocess_command=AsyncMock(), is_allowed=lambda m: True,
                                       transcribe=AsyncMock(), create_meeting_draft=AsyncMock())
        self.session = SyntheticSession()
        self.client = Bot("999:synthetic-test-token", session=self.session)
        self.dispatcher = Dispatcher()
        self.dispatcher.update.outer_middleware(IdentityMiddleware())
        first, second = Router(), Router()
        intake.register(first, self.backend)
        second.callback_query.register(review.field_callback, F.data.startswith("r:field:"))
        second.callback_query.register(review.save_edit_callback, F.data.startswith("r:save:"))
        second.callback_query.register(review.calendar_callback, F.data.startswith("r:calendar:"))
        second.callback_query.register(review.publish_callback, F.data.startswith("r:publish:"))
        second.message.register(review.edited_text_handler, F.text)
        self.dispatcher.include_router(first)
        self.dispatcher.include_router(second)
        self.sequence = 0
        for target, replacement in [
            ("identity.validate_current", AsyncMock()),
            ("nextcloud_objects.list_calendars", AsyncMock(return_value=[CALENDAR])),
            ("nextcloud_objects.create_event", AsyncMock(return_value="https://nextcloud.example/apps/calendar/")),
        ]:
            patcher = patch(target, new=replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.creator = nc.create_event

    async def send(self, text=None, *, button=None, user=101, message_id=None):
        self.sequence += 1
        sender = User(id=user, is_bot=False, first_name="Synthetic")
        message = Message(message_id=message_id or self.sequence, date=REFERENCE,
                          chat=Chat(id=user, type="private"), from_user=sender, text=text or "Черновик")
        update = Update(update_id=self.sequence, message=message) if text is not None else Update(
            update_id=self.sequence, callback_query=CallbackQuery(id=str(self.sequence), from_user=sender,
                chat_instance="synthetic", message=message, data=button))
        await self.dispatcher.feed_update(self.client, update)

    def item(self):
        material = store.recent_materials(101)[0]
        return store.list_items(material["draft_id"], 101)[0]

    async def calendar(self, item=None):
        item = item or self.item()
        token = store.save_object_choice(item["id"], 101, "calendar", {"url_path": CALENDAR["url_path"]})
        await self.send(button=f'r:calendar:{item["id"]}:{token}')

    async def test_request_does_not_call_models_and_only_explicit_click_publishes(self):
        await self.send("/event " + REQUEST, message_id=50)
        item = self.item()
        self.assertEqual(item["kind"], "event")
        self.assertTrue(store.citation_valid(item))
        self.assertEqual(item["payload"]["start"], "2026-10-21T14:00:00+03:00")
        self.creator.assert_not_awaited()
        self.backend.transcribe.assert_not_awaited()
        self.backend.create_meeting_draft.assert_not_awaited()
        await self.send(button=f'r:publish:{item["id"]}')
        self.creator.assert_not_awaited()  # calendar is mandatory
        await self.calendar()
        await self.send(button=f'r:publish:{item["id"]}', user=202)
        self.creator.assert_not_awaited()
        await self.send(button=f'r:publish:{item["id"]}')
        await self.send(button=f'r:publish:{item["id"]}')
        self.creator.assert_awaited_once()
        self.assertEqual(self.item()["status"], "done")
        await self.send("/event " + REQUEST, message_id=50)
        self.assertEqual(len(store.recent_materials(101)), 1)
        self.assertEqual(self.item()["id"], item["id"])

    async def test_missing_fields_edit_preview_save_and_duration_shift(self):
        await self.send(material_ui.EVENT)
        await self.send("Обсудить план")
        item = self.item()
        await self.calendar()
        await self.send(button=f'r:publish:{item["id"]}')
        self.creator.assert_not_awaited()
        for field, text in (("start", "21.10.2026 в 14:00"), ("duration_minutes", "1 час 30 мин")):
            before = self.item()['payload'].get(field)
            await self.send(button=f'r:field:{item["id"]}:{field}')
            await self.send(text)
            self.assertEqual(self.item()["payload"].get(field), before)
            confirmation = self.session.calls[-1].reply_markup.inline_keyboard[0][0].callback_data
            await self.send(button=confirmation)
            if field == 'start':
                self.assertEqual(self.item()['payload']['end'], '2026-10-21T15:00:00+03:00')
        self.assertEqual(self.item()["payload"]["end"], "2026-10-21T15:30:00+03:00")
        await self.send(button=f'r:publish:{item["id"]}')
        self.creator.assert_awaited_once()
        self.assertEqual(len(store.recent_materials(101)), 1)

    async def test_older_draft_shows_default_before_publish_and_accepts_a_clock_edit(self):
        await self.send('/event Встреча; начало: завтра в 10:00')
        item = self.item()
        await self.calendar()
        store.change_payload(item['id'], 101, {'end': None, 'duration_minutes': None, 'duration_default': False})
        await self.send(button=f'r:publish:{item["id"]}')
        self.creator.assert_not_awaited()
        self.assertIn('60 мин. по умолчанию', self.session.calls[-1].text)
        await self.send(button=f'r:field:{item["id"]}:end')
        await self.send('09:00')
        self.assertIn('должен быть позже начала', self.session.calls[-1].text)
        await self.send('21.10.2026 в 14:00. Время московское.')
        self.assertIn('240 мин.', self.session.calls[-1].text)
        await self.send('14:00')
        self.assertEqual(self.item()['payload']['duration_minutes'], 60)
        confirmation = self.session.calls[-1].reply_markup.inline_keyboard[0][0].callback_data
        await self.send(button=confirmation)
        self.assertEqual(self.item()['payload']['end'], '2026-10-21T14:00+03:00')
        self.assertEqual(self.item()['payload']['duration_minutes'], 240)
        self.assertFalse(self.item()['payload'].get('duration_default'))

    async def test_lost_calendar_permission_and_unknown_result_are_not_retried(self):
        await self.send("/event " + REQUEST)
        await self.calendar()
        nc.list_calendars.return_value = []
        await self.send(button=f'r:publish:{self.item()["id"]}')
        self.creator.assert_not_awaited()
        nc.list_calendars.return_value = [CALENDAR]
        self.creator.side_effect = TimeoutError("Synthetic unknown result")
        await self.send(button=f'r:publish:{self.item()["id"]}')
        store.recover_interrupted_materials()
        await self.send(button=f'r:publish:{self.item()["id"]}')
        self.creator.assert_awaited_once()
        self.assertEqual(self.item()["status"], "attention")

    async def test_admitted_request_recovers_without_a_second_material(self):
        original = store.save_draft
        with patch.object(store, "save_draft", side_effect=RuntimeError("synthetic crash")):
            with self.assertRaises(RuntimeError):
                await self.send("/event " + REQUEST, message_id=50)
        self.assertIsNone(store.recent_materials(101)[0]["draft_id"])
        store.initialize()
        # The same stored Telegram message has its original timestamp on replay.
        await self.send("/event " + REQUEST, message_id=50)
        self.assertEqual(len(store.recent_materials(101)), 1)
        self.assertEqual(self.item()["payload"]["start"], "2026-10-21T14:00:00+03:00")
        self.creator.assert_not_awaited()

    async def test_cancel_and_switching_inputs_do_not_consume_unrelated_text(self):
        await self.send("/event")
        self.assertEqual(store.get_input_mode(101), "event")
        await self.send("/cancel")
        self.assertIsNone(store.get_input_mode(101))
        await self.send("Обычное поручение")
        self.assertEqual(store.recent_materials(101)[0]["kind"], "text_card")


class EventAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_ics_uses_existing_conditional_create_and_original_evidence(self):
        value = {**payload(), "calendar_url": CALENDAR["url_path"]}
        item = {"id": "stable-event", "source_kind": "text", "source_name": "Письменный запрос",
                "payload": value}
        with patch.object(nc, "_request", new=AsyncMock(return_value=(201, b""))) as request, \
             patch.object(nc, "_configuration", return_value=("https://nextcloud.example", "person", "dummy")), \
             patch.dict(os.environ, {"NEXTCLOUD_PUBLIC_URL": "https://nextcloud.example"}):
            link = await nc.create_event(item)
            args = request.await_args
            self.assertEqual(args.args, ("PUT", CALENDAR["url_path"]+"meeting-stable-event.ics"))
            self.assertEqual(args.kwargs["extra_headers"]["If-None-Match"], "*")
            content = args.kwargs["data"].decode().replace("\r\n ", "")
            self.assertIn("DTSTART;TZID=Europe/Moscow:20261021T140000", content)
            self.assertIn("DTEND;TZID=Europe/Moscow:20261021T144500", content)
            self.assertIn("Обсуждение проекта", content)
            self.assertNotIn("ATTENDEE", content)
            path = urlparse(link).path.split('/')
            self.assertEqual(path[3:7], ['timeGridDay', '2026-10-21', 'edit', 'popover'])
            self.assertEqual(base64.b64decode(unquote(path[7])).decode(), args.args[1])
            self.assertNotIn('UID:', link)

    async def test_previous_calendar_confirmation_shows_a_button_without_uid(self):
        item = {'id': 'old-event', 'kind': 'event', 'status': 'done', 'source_kind': 'text', 'source_name': 'Встреча',
                'approved_text': REQUEST, 'payload': {**payload(), 'calendar_url': CALENDAR['url_path']},
                'resource_url': 'https://nextcloud.example/apps/calendar/ (UID: meeting-old-event@nextcloud)',
                'error_hint': None}
        with patch.dict(os.environ, {'NEXTCLOUD_PUBLIC_URL': 'https://nextcloud.example'}):
            self.assertNotIn('UID', review._item_text(item))
            buttons = [b for row in review._item_buttons(item).inline_keyboard for b in row]
            link = next(b.url for b in buttons if b.text == 'Открыть встречу')
            self.assertEqual(link, nc.calendar_event_link(item))


if __name__ == "__main__":
    unittest.main()
