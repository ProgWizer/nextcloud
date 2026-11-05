"""Acceptance regressions for localized reports and Office downloads."""
from datetime import datetime, timedelta, timezone
from io import BytesIO
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from docx import Document
from icalendar import Calendar
from openpyxl import load_workbook

import activity_text
import calendar_read
import display_dates as dates
import identity
import nextcloud_objects as nc
import project_reports as reports
import report_export
import report_ui
from test_project_history import HistoryFixture, event
import workflow_store as store


class CalendarWriteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"NEXTCLOUD_PUBLIC_URL": "https://cloud.example"})
        env.start()
        self.addCleanup(env.stop)

    async def test_event_preserves_moscow_wall_time_and_original_instant(self):
        request = AsyncMock(return_value=(201, b""))
        item = {"id": "synthetic", "payload": {"title": "Обсуждение проекта", "start": "2026-11-05T14:00:00+03:00",
                "end": "2026-11-05T14:45:00+03:00", "calendar_url": "/remote.php/dav/calendars/first/work/"}}
        with patch.dict(os.environ, {"MEETING_TIMEZONE": "Europe/Moscow"}), \
                patch.object(nc, "_configuration", return_value=("https://cloud.example", "first", "secret")), \
                patch.object(nc, "resolve_source_links", new=AsyncMock(return_value=[])), patch.object(nc, "_request", request):
            await nc.create_event(item)
        data = request.call_args.kwargs["data"]
        parsed = Calendar.from_ical(data)
        entry = parsed.walk("VEVENT")[0]
        self.assertEqual(entry["DTSTART"].params["TZID"], "Europe/Moscow")
        self.assertEqual(entry.decoded("DTSTART").hour, 14)
        self.assertEqual(entry.decoded("DTSTART").astimezone(timezone.utc).hour, 11)
        self.assertEqual(entry.decoded("DTEND")-entry.decoded("DTSTART"), timedelta(minutes=45))
        self.assertEqual(len(parsed.walk("VTIMEZONE")), 1)
        zone = ZoneInfo("Europe/Moscow")
        start = datetime(2026, 11, 5, tzinfo=zone).astimezone(timezone.utc)
        events = calendar_read.parse_events(data.decode(), {"name": "Работа", "url_path": "/calendar/"}, start, start+timedelta(days=1), zone)
        self.assertEqual(events[0]["start"].astimezone(zone).hour, 14)
        self.assertEqual(events[0]["end"].astimezone(zone).minute, 45)

    async def test_dst_zone_is_embedded_and_explicit_offset_keeps_instant(self):
        request = AsyncMock(return_value=(201, b""))
        item = {"id": "dst", "payload": {"title": "Проверка времени", "start": "2026-07-01T12:00:00Z",
                "end": "2026-07-01T12:45:00Z", "calendar_url": "/remote.php/dav/calendars/first/work/"}}
        with patch.dict(os.environ, {"MEETING_TIMEZONE": "Europe/Berlin"}), \
                patch.object(nc, "_configuration", return_value=("https://cloud.example", "first", "secret")), \
                patch.object(nc, "resolve_source_links", new=AsyncMock(return_value=[])), patch.object(nc, "_request", request):
            await nc.create_event(item)
        parsed = Calendar.from_ical(request.call_args.kwargs["data"])
        self.assertEqual(parsed.walk("VEVENT")[0].decoded("DTSTART").hour, 14)
        self.assertTrue(parsed.walk("DAYLIGHT"))
        self.assertTrue(parsed.walk("STANDARD"))


class ActivityTextTests(unittest.TestCase):
    def test_rich_template_keeps_names_separate_from_grammar(self):
        value = {"subject": "You have created card misleading text", "subject_rich": [
            "You have created card {card} in list {stack} on board {board}",
            {"card": {"name": "На доске in list backlog {board}"}, "stack": {"name": "Сделать"}, "board": {"name": "qwe"}}]}
        text = activity_text.subject(value)
        self.assertEqual(text, "Вы: создание карточки «На доске in list backlog {board}»; колонка «Сделать»; проект «qwe»")
        self.assertEqual(activity_text.legacy(text), text)

    def test_old_cached_english_and_unknown_template_have_russian_presentation(self):
        self.assertIn("завершение карточки «Задача»", activity_text.legacy("You have marked the card Задача as done in list Сделать on board qwe"))
        self.assertIn("назначение исполнителя «minion»", activity_text.legacy("You have assigned minion to card Задача on board qwe"))
        self.assertIn("предоставление доступа", activity_text.legacy("You have shared the board qwe with adri"))
        self.assertNotIn("You have", activity_text.legacy("You have performed a future action"))
        self.assertEqual(activity_text.legacy("anna: создание проекта «qwe»"), "anna: создание проекта «qwe»")


class ExportTests(HistoryFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cards[5][0].update(assignedUsers=[], description="", duedate="2026-11-05T11:00:00Z", title="=HYPERLINK(\"https://example.invalid\")")
        members = patch.object(nc, "list_board_users", new=AsyncMock(return_value=[]))
        members.start()
        self.addCleanup(members.stop)

    async def build(self, **options):
        return await reports.build("2026-10-01", "2026-10-20", **options)

    async def test_files_include_entire_report_literal_cells_native_dates_and_links(self):
        with identity.acting_as(101):
            report = await self.build()
        text = reports.render(report)
        self.assertNotRegex(text, r"\d{4}-\d{2}-\d{2}T\d")
        self.assertIn("05.11.2026 в 14:00", text)
        book = load_workbook(BytesIO(report_export.xlsx(report)))
        self.assertEqual(book.sheetnames, ["Сводка", "Задачи", "История", "Ограничения данных"])
        tasks = book["Задачи"]
        self.assertEqual(tasks.max_row-1, len(report["results"])+len(report["open"]))
        literal = next(cell for row in tasks for cell in row if isinstance(cell.value, str) and cell.value.startswith("=HYPERLINK"))
        self.assertEqual(literal.data_type, "s")
        deadline = tasks.cell(literal.row, 8)
        self.assertEqual(deadline.value, datetime(2026, 11, 5, 14))
        self.assertEqual(deadline.number_format, "dd.mm.yyyy hh:mm")
        self.assertEqual(tasks.freeze_panes, "A2")
        self.assertTrue(tasks.tables)
        self.assertIsNotNone(tasks.cell(literal.row, 11).hyperlink)
        document = Document(BytesIO(report_export.docx(report)))
        rendered = "\n".join(p.text for p in document.paragraphs)
        self.assertIn("Отчёт проектного офиса", rendered)
        self.assertIn("Ограничения данных", rendered)
        self.assertIn("05.11.2026 в 14:00", rendered)
        self.assertNotRegex(rendered, r"\d{4}-\d{2}-\d{2}T\d")
        self.assertTrue(any(rel.reltype.endswith("/hyperlink") and "/board/5/card/71" in rel.target_ref for rel in document.part.rels.values()))

    async def test_download_checks_permissions_again_after_generation(self):
        message = SimpleNamespace(answer_document=AsyncMock())
        with identity.acting_as(202):
            value = {"kind": "office", "first": "2026-10-01", "last": "2026-10-20", "board": 5}
            original = report_export.generate
            def revoke(report, extension):
                data = original(report, extension)
                self.allowed[202].discard(5)
                return data
            with patch.object(report_export, "generate", side_effect=revoke), self.assertRaises(ValueError):
                await report_ui.export(message, value, "xlsx")
        message.answer_document.assert_not_called()

    async def test_download_respects_scope_and_sends_both_formats(self):
        message = SimpleNamespace(answer_document=AsyncMock())
        with identity.acting_as(202):
            value = {"kind": "office", "first": "2026-10-01", "last": "2026-10-20", "board": 5}
            for extension in ("xlsx", "docx"):
                await report_ui.export(message, value, extension)
                upload = message.answer_document.call_args.args[0]
                self.assertTrue(upload.filename.endswith("."+extension))
                if extension == "xlsx":
                    book = load_workbook(BytesIO(upload.data))
                    self.assertNotIn("Закрытый проект", str(list(book["Задачи"].values)))
                else:
                    doc = Document(BytesIO(upload.data))
                    self.assertNotIn("Закрытый проект", " ".join(p.text for p in doc.paragraphs))

    async def test_direction_input_is_personal_and_never_admits_a_task(self):
        message = SimpleNamespace(from_user=SimpleNamespace(id=101), chat=SimpleNamespace(id=101, type="private"),
                                  answer=AsyncMock(), text="Разработка")
        with identity.acting_as(101):
            await report_ui.direction_board(message, 5)
            self.assertTrue(await report_ui.consume_text(message))
            self.assertEqual(reports.directions(), {5: "Разработка"})
            self.assertIsNone(store.get_input_mode(101))
        with identity.acting_as(202):
            self.assertEqual(reports.directions(), {})
        self.assertEqual(store.recent_materials(101), [])

    async def test_cached_raw_activity_preserved_but_presented_in_russian(self):
        self.values = [event(200, "You have created a new board qwe", obj=5, kind="deck_board")]
        with identity.acting_as(101):
            report = await self.build()
            self.assertEqual(report["events"][0]["subject"], self.values[0]["subject"])
            self.assertNotIn("You have", reports.render(report))
            self.values = []
            self.assertIn("создание проекта", reports.render(await self.build()))


if __name__ == "__main__":
    unittest.main()
