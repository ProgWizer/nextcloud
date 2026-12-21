import unittest
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from calendar_read import parse_events
from telemost_schedule import start_due


class ScheduledRecordingTests(unittest.IsolatedAsyncioTestCase):
    async def test_event_starts_once_by_stable_receipt_and_uses_calendar_title(self):
        now = datetime(2026, 11, 17, 10, tzinfo=timezone.utc)
        calendar = {"name": "Личный", "url_path": "/personal/", "read_only": False}
        ics = """BEGIN:VCALENDAR
BEGIN:VEVENT
UID:sample
DTSTART:20261117T100000Z
DTEND:20261117T110000Z
SUMMARY:Логистика
DESCRIPTION:https://telemost.yandex.ru/j/1234567890
END:VEVENT
END:VCALENDAR"""
        events = parse_events(ics, calendar, now - timedelta(minutes=2), now + timedelta(minutes=1),
                              ZoneInfo("Europe/Moscow"), for_recording=True)
        with patch("identity.acting_as", return_value=nullcontext()), \
             patch("identity.validate_current", new=AsyncMock(return_value=SimpleNamespace(base="https://nc", uid="owner"))), \
             patch("nextcloud_objects.list_calendars", new=AsyncMock(return_value=[calendar])), \
             patch("calendar_read.preferences", return_value={"calendars": None}), \
             patch("calendar_read.read_calendar", new=AsyncMock(return_value=events)), \
             patch("telemost_jobs.auto_start", new=AsyncMock()) as start:
            account = {"user_id": 7, "server": "https://nc", "uid": "owner"}
            await start_due(account, now - timedelta(seconds=1))
            start.assert_not_awaited()
            await start_due(account, now)
            await start_due(account, now + timedelta(seconds=20))
            first, second = start.await_args_list
            self.assertEqual(first, second)
            self.assertEqual(first.args[:2], (7, "https://telemost.yandex.ru/j/1234567890"))
            self.assertEqual(first.kwargs["title"], "Логистика")
