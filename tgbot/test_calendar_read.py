"""Expanded CalDAV reads and phone requests; incomplete data cannot prove free."""
from datetime import date, datetime, timedelta, timezone
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, Router
from aiogram.types import CallbackQuery, Chat, Message, Update, User

import calendar_read as cal
import calendar_ui
from identity_ui import IdentityMiddleware
import intake
import material_ui
import nextcloud_objects as nc
from test_phone_flow import SyntheticSession
import workflow_store as store

DAY = date(2026, 10, 20)
ZONE = ZoneInfo("Europe/Moscow")
START = datetime(2026, 10, 20, tzinfo=ZONE).astimezone(timezone.utc)
END = START+timedelta(days=1)
CALENDAR = {"name": "Работа (чтение)", "url_path": "/remote.php/dav/calendars/person/read/", "read_only": True}


def event(uid="one", start="20261020T070000Z", end="20261020T080000Z", extra=""):
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:"+uid+
            "\r\nDTSTART:"+start+("\r\nDTEND:"+end if end is not None else "")+
            "\r\nSUMMARY:План проекта\r\n"+extra+"\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")


def response(ics, calendar=CALENDAR):
    root = ET.Element(cal.DAV+"multistatus")
    child = ET.SubElement(root, cal.DAV+"response")
    ET.SubElement(child, cal.DAV+"href").text = calendar["url_path"]+"one.ics"
    propstat = ET.SubElement(child, cal.DAV+"propstat")
    prop = ET.SubElement(propstat, cal.DAV+"prop")
    ET.SubElement(prop, cal.CAL+"calendar-data").text = ics
    ET.SubElement(propstat, cal.DAV+"status").text = "HTTP/1.1 200 OK"
    return ET.tostring(root)


def parsed(ics, calendar=CALENDAR):
    return cal.parse_events(ics, calendar, START, END, ZONE)


def result(events, **prefs):
    return {"events": events, "preferences": {**cal.DEFAULT, **prefs}, "first": DAY, "last": DAY, "complete": True}


class CalendarInterpretationTests(unittest.TestCase):
    def test_private_folded_and_multiple_attendees_do_not_leak_details(self):
        ics = event(extra="CLASS:PRIVATE\r\nATTENDEE:mailto:first@example\r\nATTENDEE:mailto:second@example")
        item = parsed(ics)[0]
        self.assertEqual(item["title"], "Занято")
        self.assertTrue(item["busy"])
        public = event().replace("План проекта", "План проек\r\n та")
        self.assertEqual(parsed(public)[0]["title"], "План проекта")

    def test_utc_timezone_and_floating_times_agree(self):
        utc = parsed(event())[0]
        local = event().replace("DTSTART:20261020T070000Z", "DTSTART;TZID=Europe/Moscow:20261020T100000")
        local = local.replace("DTEND:20261020T080000Z", "DTEND;TZID=Europe/Moscow:20261020T110000")
        self.assertEqual(parsed(local)[0]["start"], utc["start"])
        floating = local.replace(";TZID=Europe/Moscow", "")
        self.assertEqual(parsed(floating)[0]["end"], utc["end"])

    def test_all_day_exclusive_end_and_duration(self):
        ics = event(start="20261020", end="20261021").replace("DTSTART:", "DTSTART;VALUE=DATE:").replace("DTEND:", "DTEND;VALUE=DATE:")
        item = parsed(ics)[0]
        self.assertTrue(item["all_day"])
        self.assertEqual(item["end"]-item["start"], timedelta(days=1))
        self.assertEqual(cal.free_intervals(result([item]), now=START), [])
        ics = event(start="20261020", end=None, extra="DURATION:P1D").replace("DTSTART:", "DTSTART;VALUE=DATE:")
        self.assertEqual(parsed(ics)[0]["end"], item["end"])

    def test_cancelled_transparent_and_expanded_override(self):
        self.assertEqual(parsed(event(extra="STATUS:CANCELLED")), [])
        transparent = parsed(event(extra="TRANSP:TRANSPARENT"))[0]
        self.assertFalse(transparent["busy"])
        slots = cal.free_intervals(result([transparent]), now=START)
        self.assertEqual([(a.hour, b.hour) for a, b in slots], [(9, 18)])
        moved = event(start="20261020T090000Z", end="20261020T100000Z",
                      extra="RECURRENCE-ID:20261020T070000Z")
        self.assertEqual(parsed(moved)[0]["start"].astimezone(ZONE).hour, 12)

    def test_unexpanded_recurrence_and_malformed_events_never_assume_free(self):
        for ics in (event(extra="RRULE:FREQ=DAILY"), event(extra="EXDATE:20261021T070000Z"),
                    event().replace("END:VEVENT", ""), "TEST:empty",
                    event(end="20261020T060000Z"), event().replace("UID:one\r\n", "")):
            with self.subTest(ics=ics[:80]), self.assertRaises(ValueError):
                parsed(ics)

    def test_overlapping_events_duration_buffer_and_now(self):
        events = parsed(event())+parsed(event(uid="two", start="20261020T073000Z", end="20261020T083000Z"))
        slots = cal.free_intervals(result(events, duration=45, buffer=15), now=START)
        self.assertEqual([(a.strftime("%H:%M"), b.strftime("%H:%M")) for a, b in slots],
                         [("09:00", "09:45"), ("11:45", "18:00")])
        now = datetime(2026, 10, 20, 12, 30, 7, tzinfo=ZONE)
        slots = cal.free_intervals(result([], duration=60), now=now)
        self.assertEqual(slots[0][0].strftime("%H:%M:%S"), "12:31:00")

    def test_incomplete_sources_and_weekend_cannot_yield_false_slots(self):
        with self.assertRaises(ValueError):
            cal.free_intervals({**result([]), "complete": False}, now=START)
        saturday = date(2026, 10, 24)
        self.assertEqual(cal.free_intervals({**result([]), "first": saturday, "last": saturday}, now=START), [])

    def test_dst_expanded_utc_instances_keep_real_elapsed_time(self):
        zone = ZoneInfo("Europe/Berlin")
        first = datetime(2026, 10, 25, tzinfo=zone).astimezone(timezone.utc)
        last = datetime(2026, 10, 26, tzinfo=zone).astimezone(timezone.utc)
        ics = event(start="20261025T003000Z", end="20261025T013000Z",
                    extra="RECURRENCE-ID:20261025T003000Z")
        events = cal.parse_events(ics, {**CALENDAR, "timezone": "Europe/Berlin"}, first, last, zone)
        value = {**result(events, timezone="Europe/Berlin", work_start="01:00", work_end="04:00", weekdays=[6]),
                 "first": date(2026, 10, 25), "last": date(2026, 10, 25)}
        slots = cal.free_intervals(value, now=first)
        self.assertEqual(len(slots), 2)
        self.assertEqual([(a.tzname(), b.tzname()) for a, b in slots], [("CEST", "CEST"), ("CET", "CET")])
        self.assertTrue(all(b.astimezone(timezone.utc)-a.astimezone(timezone.utc) == timedelta(minutes=90)
                            for a, b in slots))

    def test_work_boundary_in_dst_gap_requires_clarification(self):
        zone = ZoneInfo("Europe/Berlin")
        day = date(2026, 3, 29)
        value = {**result([], timezone="Europe/Berlin", work_start="02:00", work_end="04:00", weekdays=[6]),
                 "first": day, "last": day}
        with self.assertRaises(ValueError):
            cal.free_intervals(value, now=datetime(2026, 3, 29, tzinfo=zone))


class CalendarFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        env = patch.dict(os.environ, {"REVIEW_DB_PATH": str(Path(temporary.name)/"state.sqlite3"),
                                      "ALLOWED_TELEGRAM_USER_IDS": "101,202", "MEETING_TIMEZONE": "Europe/Moscow"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        store.initialize()
        self.available = [dict(CALENDAR)]
        for name, mock in (("list_calendars", AsyncMock(side_effect=lambda **kw: list(self.available))),
                           ("_request", AsyncMock(return_value=(207, response(event()))))):
            patcher = patch.object(nc, name, new=mock)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_report_requests_expansion_and_never_writes_calendar(self):
        result = await cal.agenda(101, DAY, DAY)
        self.assertTrue(result["complete"])
        self.assertEqual(len(result["events"]), 1)
        self.assertEqual(nc._request.await_args.args, ("REPORT", CALENDAR["url_path"]))
        body = ET.fromstring(nc._request.await_args.kwargs["data"])
        self.assertIsNotNone(body.find(".//"+cal.CAL+"expand"))
        nc.list_calendars.assert_awaited_with(include_readonly=True)

    async def test_partial_calendar_errors_and_missing_selections_block_slots(self):
        self.available.append({**CALENDAR, "name": "Второй", "url_path": CALENDAR["url_path"].replace("/read/", "/other/")})
        async def request(method, path, **kwargs):
            if "/other/" in path:
                raise TimeoutError("Synthetic unavailable")
            return 207, response(event())
        nc._request.side_effect = request
        result = await cal.agenda(101, DAY, DAY)
        self.assertFalse(result["complete"])
        self.assertEqual(len(result["events"]), 1)
        with self.assertRaises(ValueError):
            cal.free_intervals(result, now=START)
        cal.preferences(101, {"calendars": ["/removed/"]})
        self.assertFalse((await cal.agenda(101, DAY, DAY))["complete"])
        self.assertEqual(cal.preferences(202)["calendars"], None)

    async def test_unexpanded_or_denied_calendar_data_blocks_result(self):
        for body in (response(event(extra="RRULE:FREQ=WEEKLY")),
                     response(event()).replace(b"200 OK", b"403 Forbidden"),
                     b"<invalid/>"):
            nc._request.return_value = (207, body)
            result = await cal.agenda(101, DAY, DAY)
            self.assertFalse(result["complete"])
            with self.assertRaises(ValueError):
                cal.free_intervals(result, now=START)

    async def test_buffer_queries_adjacent_time_and_preferences_survive_restart(self):
        cal.preferences(101, {"buffer": 30, "duration": 45})
        store.initialize()
        await cal.agenda(101, DAY, DAY)
        body = ET.fromstring(nc._request.await_args.kwargs["data"])
        self.assertEqual(body.find(".//"+cal.CAL+"expand").get("start"), "20261019T203000Z")
        self.assertEqual(cal.preferences(101)["duration"], 45)

    async def test_real_routing_settings_are_not_admitted_as_tasks(self):
        dispatcher, router, app_router = Dispatcher(), Router(), Router()
        dispatcher.update.outer_middleware(IdentityMiddleware())
        router.message.register(calendar_ui.entry_message, F.text.in_({calendar_ui.TODAY, calendar_ui.FREE}))
        router.callback_query.register(calendar_ui.callback, F.data.startswith("cal:"))
        intake.register(app_router, SimpleNamespace(reprocess_command=AsyncMock(), is_allowed=lambda message: True))
        dispatcher.include_router(router)
        dispatcher.include_router(app_router)
        session = SyntheticSession()
        bot = Bot("999:synthetic-test-token", session=session)
        counter = 0
        async def send(text=None, button=None):
            nonlocal counter
            counter += 1
            user = User(id=101, is_bot=False, first_name="Synthetic")
            message = Message(message_id=counter, date=datetime.now(timezone.utc), from_user=user,
                              chat=Chat(id=101, type="private"), text=text or "Календарь")
            update = Update(update_id=counter, message=message) if text is not None else Update(
                update_id=counter, callback_query=CallbackQuery(id=str(counter), from_user=user,
                    chat_instance="synthetic", message=message, data=button))
            await dispatcher.feed_update(bot, update)
        with patch("identity.validate_current", new=AsyncMock()), patch.object(calendar_ui, "today", return_value=DAY):
            await send(text=calendar_ui.TODAY)
            self.assertIn("План проекта", session.calls[-1].text)
            await send(button="cal:input:duration")
            await send(text="45")
            self.assertEqual(cal.preferences(101)["duration"], 45)
            self.assertEqual(store.recent_materials(101), [])
            await send(button="cal:input:hours")
            await send(text="/cancel")
            self.assertIsNone(cal.input_request(101))
            await send(button="cal:toggle:"+calendar_ui.key(CALENDAR))
            self.assertEqual(cal.preferences(101)["calendars"], [])
            await send(button="cal:free")
            self.assertIn("не подтверждены", session.calls[-1].text)
        self.assertTrue(all(call.args[0] == "REPORT" for call in nc._request.await_args_list))

    async def test_expired_input_is_consumed_and_menu_clears_it(self):
        cal.set_input(101, "hours")
        with store._connect() as db:
            db.execute("UPDATE calendar_inputs SET created_at=0")
        message = SimpleNamespace(from_user=SimpleNamespace(id=101), text="09:00 18:00", answer=AsyncMock())
        self.assertTrue(await calendar_ui.consume_text(message))
        self.assertIsNone(cal.input_request(101))
        cal.set_input(101, "duration")
        store.cancel_ready_actions(101)
        self.assertIsNone(cal.input_request(101))
        self.assertEqual(store.recent_materials(101), [])


class ReadOnlyDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_read_only_calendars_are_readable_but_not_publish_destinations(self):
        xml = b'''<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
        <d:response><d:href>/remote.php/dav/calendars/person/read/</d:href><d:propstat><d:prop>
        <d:displayname>Read only</d:displayname><d:resourcetype><c:calendar/></d:resourcetype>
        <d:current-user-privilege-set><d:privilege><d:read/></d:privilege></d:current-user-privilege-set>
        <c:supported-calendar-component-set><c:comp name="VEVENT"/></c:supported-calendar-component-set>
        </d:prop></d:propstat></d:response></d:multistatus>'''
        with patch.object(nc, "_configuration", return_value=("https://cloud.example", "person", "synthetic")), \
             patch.object(nc, "_request", new=AsyncMock(return_value=(207, xml))):
            self.assertEqual(await nc.list_calendars(), [])
            available = await nc.list_calendars(include_readonly=True)
            self.assertEqual(available[0]["name"], "Read only")
            self.assertTrue(available[0]["read_only"])


if __name__ == "__main__":
    unittest.main()
