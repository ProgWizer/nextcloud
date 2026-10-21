"""Native external edits, durable observations, coverage, personal rights and routing."""
import asyncio
import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Chat, Message, Update, User

import history_ui
import identity
from identity_ui import IdentityMiddleware
import intake
import material_ui
import nextcloud_objects as nc
import project_history as history
import telegram_receipts
from test_phone_flow import SyntheticSession
import wiki_sources as wiki
import workflow_store as store

BASE = "https://cloud.example"


def event(ident, subject="Изменён срок карточки", *, obj=71, actor="anna", kind="deck_card",
          app="deck", board=5, day="2026-10-20T10:00:00+03:00"):
    return {"activity_id": ident, "datetime": day, "user": actor, "app": app, "object_type": kind,
            "object_id": obj, "subject": subject,
            "subject_rich": ["{user} изменил {card} на {board}", {"board": {"type": "highlight", "id": str(board)}}]}


class HistoryFixture:
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.env = patch.dict(os.environ, {
            "REVIEW_DB_PATH": str(Path(temp.name)/"state.sqlite3"),
            "NEXTCLOUD_PUBLIC_URL": BASE, "ALLOWED_TELEGRAM_USER_IDS": "101,202",
            "MEETING_TIMEZONE": "Europe/Moscow"}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        store.initialize()
        self.allowed = {101: {5, 9}, 202: {5}}
        self.uids = {101: "first", 202: "second"}
        self.boards = {5: {"id": 5, "title": "Проект Альфа", "permissions": {"PERMISSION_READ": True}},
                       9: {"id": 9, "title": "Закрытый проект", "permissions": {"PERMISSION_READ": True}}}
        self.cards = {5: [{"id": 71, "title": "План запуска", "stackId": 50}],
                      9: [{"id": 91, "title": "Закрытая карточка", "stackId": 90}]}
        self.entries = [{"id": "7/801", "collective": {"id": 7, "name": "Рабочие инструкции"},
                         "page": {"id": 801, "title": "Протокол", "fileName": "Протокол.md"}}]
        self.values = [event(100, "Создана карточка", actor="anna"),
                       event(99, "Назначен исполнитель Павел", actor="anna"),
                       event(98, "Срок перенесён на 25 октября", actor="pavel"),
                       event(97, "Карточка завершена", actor="pavel"),
                       event(96, "Павел изменил Протокол.md", obj=801, actor="pavel", app="files", kind="files")]
        self.hook = None
        self.code = 200
        self.requested = []
        self.denied_file = False
        patches = [
            patch.object(identity, "credentials", side_effect=lambda: identity.Credentials(
                BASE, self.uids[identity.actor_id()], "login", "synthetic-secret")),
            patch.object(identity, "validate_current", new=AsyncMock()),
            patch.object(nc, "list_boards", new=AsyncMock(side_effect=self.list_boards)),
            patch.object(nc, "list_stacks", new=AsyncMock(side_effect=self.list_stacks)),
            patch.object(nc, "_request", new=AsyncMock(side_effect=self.request)),
            patch.object(wiki, "catalogue", new=AsyncMock(side_effect=self.catalogue)),
            patch.object(wiki, "user_folder", new=AsyncMock(return_value="/.Collectives")),
            patch.object(wiki, "read", new=AsyncMock(side_effect=self.read_wiki)),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    async def list_boards(self, **kwargs):
        self.assertTrue(kwargs["include_readonly"])
        return [copy.deepcopy(self.boards[key]) for key in self.allowed[identity.actor_id()]]

    async def list_stacks(self, ident):
        if ident not in self.allowed[identity.actor_id()]:
            raise nc.NextcloudError("Denied", status=403)
        return [{"id": ident*10, "cards": copy.deepcopy(self.cards[ident])}]

    async def catalogue(self):
        return (copy.deepcopy(self.entries) if 5 in self.allowed[identity.actor_id()] else []), []

    async def read_wiki(self, entry, folder):
        if self.denied_file:
            raise nc.NextcloudError("Denied", status=403)
        return {"text": "Действующая статья Wiki"}

    async def request(self, method, path, **kwargs):
        self.assertEqual(method, "GET")
        self.assertTrue(path.startswith(history.ACTIVITY+"?"))
        self.assertIn(304, kwargs["expected"])
        self.requested.append(path)
        values = copy.deepcopy(self.values)
        if self.hook:
            self.hook()
        if self.code != 200:
            if self.code in (204, 304):
                return self.code, b"", {}
            raise nc.NextcloudError("Unavailable", status=self.code)
        return 200, json.dumps({"ocs": {"meta": {"status": "ok"}, "data": values}}).encode(), {}

    async def collect(self, user=101, **filters):
        with identity.acting_as(user):
            return await history.collect("2026-10-01", "2026-10-20", **filters)


class HistoryTests(HistoryFixture, unittest.IsolatedAsyncioTestCase):
    async def test_native_changes_outside_bot_keep_actor_time_and_source(self):
        result = await self.collect()
        self.assertEqual(len(result["events"]), 5)
        self.assertEqual([row["actor_uid"] for row in result["events"]], ["anna", "anna", "pavel", "pavel", "pavel"])
        self.assertEqual([row["subject"] for row in result["events"]], [row["subject"] for row in self.values])
        self.assertEqual(result["events"][0]["occurred_at"], 1792479600)
        self.assertIn("/board/5/card/71", result["events"][0]["resource"]["url"])
        self.assertIn("fileId=801", result["events"][-1]["resource"]["url"])
        self.assertTrue(any("не подтверждает участие" in text for text in result["warnings"]))
        self.assertTrue(result["observed_since"])
        self.assertEqual(store.recent_materials(101), [])

    async def test_two_accounts_and_rebinding_do_not_share_saved_history(self):
        self.values += [event(95, "Закрытая правка", obj=91, board=9)]
        first, second = await asyncio.gather(self.collect(), self.collect(user=202))
        self.assertIn("Закрытая правка", [row["subject"] for row in first["events"]])
        self.assertNotIn("Закрытая правка", json.dumps(second["events"], ensure_ascii=False))
        self.uids[101] = "replacement-person"
        self.values = []
        self.assertEqual((await self.collect())["events"], [])

    async def test_revocation_during_activity_read_hides_even_cached_events(self):
        await self.collect()
        self.hook = lambda: self.allowed[101].clear()
        result = await self.collect()
        self.assertEqual(result["events"], [])
        self.assertNotIn("План запуска", json.dumps(result, ensure_ascii=False))

    async def test_webdav_denial_hides_wiki_history_despite_catalogue(self):
        self.denied_file = True
        result = await self.collect(collective=7)
        self.assertEqual(result["events"], [])
        self.assertIn("История недоступной статьи скрыта.", result["warnings"])

    async def test_persisted_metadata_survives_feed_retention_and_restart(self):
        first = await self.collect()
        store.initialize()
        self.values = []
        result = await self.collect()
        self.assertEqual(len(result["events"]), 5)
        self.assertTrue(all(row["cached"] for row in result["events"]))
        self.assertEqual(first["observed_since"], result["observed_since"])
        self.assertTrue(any("между запросами" in warning for warning in result["warnings"]))

    async def test_failed_or_disabled_activity_does_not_fallback_to_cached_events(self):
        await self.collect()
        for code in (403, 404, 500, 204):
            self.code = code
            result = await self.collect()
            self.assertEqual(result["events"], [])
            self.assertIn(result["coverage"]["state"], {"unavailable", "disabled"})
        self.code = 200
        self.assertEqual(len((await self.collect())["events"]), 5)

    async def test_unknown_actor_is_never_inferred_from_assignee_or_display_name(self):
        self.values = [event(1, actor=""), event(2, actor="DECK_NOAUTHOR_COMMENT_SYSTEM_ENFORCED")]
        result = await self.collect()
        self.assertEqual([row["actor_uid"] for row in result["events"]], ["", ""])

    async def test_deleted_or_no_longer_visible_objects_are_hidden(self):
        await self.collect()
        self.cards[5] = []
        self.entries = []
        self.assertEqual((await self.collect())["events"], [])

    async def test_project_filter_uses_native_event_board_instead_of_current_card_location(self):
        self.cards[9].append(self.cards[5].pop())
        self.values = [event(1, board=5)]
        self.assertEqual(len((await self.collect(board=5))["events"]), 1)
        self.assertEqual((await self.collect(board=9))["events"], [])
        self.allowed[101].remove(5)
        self.assertEqual((await self.collect())["events"], [])

    async def test_event_without_native_project_id_is_not_assigned_a_project(self):
        self.values = [event(1)]
        self.values[0].pop("subject_rich")
        result = await self.collect(board=5)
        self.assertEqual(result["events"], [])
        self.assertTrue(any("ID доски" in text for text in result["warnings"]))
        self.assertEqual(len((await self.collect(card=71))["events"]), 1)

    async def test_grouped_file_subject_does_not_leak_other_file_paths(self):
        self.values = [event(1, "Изменены Протокол.md и СЕКРЕТ-ПУТЬ.md", obj=999, app="files", kind="files")]
        self.values[0]["objects"] = {"801": "Протокол.md", "999": "СЕКРЕТ-ПУТЬ.md"}
        result = await self.collect()
        self.assertEqual(len(result["events"]), 1)
        self.assertNotIn("СЕКРЕТ-ПУТЬ", json.dumps(result["events"], ensure_ascii=False))

    async def test_pagination_uses_verified_header_and_client_date_boundaries(self):
        calls = []
        async def page(method, path, **kwargs):
            cursor = parse_qs(urlsplit(path).query).get("since")
            calls.append(cursor)
            values = [event(8), event(7)] if cursor is None else [
                event(6, day="2026-10-01T00:00:00+03:00"), event(5, day="2026-09-30T23:59:59+03:00")]
            return 200, json.dumps({"ocs": {"meta": {"status": "ok"}, "data": values}}).encode(), {
                "X-Activity-Last-Given": str(values[-1]["activity_id"]), "Link": "<https://attacker.example/>; rel=next"}
        with patch.object(history, "PAGE_SIZE", 2), patch.object(nc, "_request", side_effect=page):
            result = await self.collect()
        self.assertEqual(calls, [None, ["7"]])
        self.assertEqual({row["activity_id"] for row in result["events"]}, {8, 7, 6})
        self.assertEqual(result["coverage"]["state"], "period")

    async def test_missing_cursor_or_page_limit_marks_incomplete(self):
        self.values = [event(8), event(7)]
        with patch.object(history, "PAGE_SIZE", 2):
            result = await self.collect()
        self.assertEqual(result["coverage"]["state"], "gap")
        self.assertTrue(any("страницу" in text for text in result["warnings"]))
        async def page(method, path, **kwargs):
            return 200, json.dumps({"ocs": {"data": self.values}}).encode(), {"X-Activity-Last-Given": "7", "Link": "next"}
        with patch.object(history, "PAGE_SIZE", 2), patch.object(history, "MAX_PAGES", 1), \
                patch.object(nc, "_request", side_effect=page):
            result = await self.collect()
        self.assertEqual(result["coverage"]["state"], "limited")

    async def test_malformed_dates_and_cursor_discontinuity_are_explicit(self):
        self.values = [event(8, day="2026-10-20T10:00:00"), event(7)]
        result = await self.collect()
        self.assertEqual([row["activity_id"] for row in result["events"]], [7])
        self.assertEqual(result["coverage"]["state"], "gap")
        self.assertTrue(any("неполные данные" in text for text in result["warnings"]))

    async def test_filters_are_exact_uids_and_numerical_ids(self):
        result = await self.collect(actor="pavel", card=71)
        self.assertEqual([row["activity_id"] for row in result["events"]], [98, 97])
        self.assertEqual((await self.collect(actor="Павел"))["events"], [])
        with self.assertRaises(ValueError):
            await self.collect(board=999)
        with identity.service_scope(), self.assertRaises(ValueError):
            await history.collect("2026-10-01", "2026-10-20")

    async def test_real_aiogram_history_commands_scope_navigation_and_no_task_admission(self):
        dispatcher, router, app = Dispatcher(), Router(), Router()
        dispatcher.update.outer_middleware(IdentityMiddleware())
        router.message.register(history_ui.entry_message, Command("history"))
        router.message.register(history_ui.entry_message, F.text == history_ui.LABEL)
        router.callback_query.register(history_ui.callback, F.data.startswith("h:"))
        intake.register(app, SimpleNamespace(reprocess_command=AsyncMock(), is_allowed=lambda message: True))
        dispatcher.include_router(router)
        dispatcher.include_router(app)
        session = SyntheticSession()
        client = Bot("999:synthetic-test-token", session=session)
        count = 0
        async def send(text=None, button=None, user_id=101):
            nonlocal count
            count += 1
            user = User(id=user_id, is_bot=False, first_name="Synthetic")
            message = Message(message_id=count, date=datetime.now(timezone.utc), from_user=user,
                              chat=Chat(id=user_id, type="private"), text=text or "History")
            update = Update(update_id=count, message=message) if text is not None else Update(
                update_id=count, callback_query=CallbackQuery(id=str(count), from_user=user,
                    message=message, chat_instance="synthetic", data=button))
            await dispatcher.feed_update(client, update)
            return update
        update = await send(text="/history 2026-10-01 2026-10-20")
        self.assertIn("Начало наблюдений:", session.calls[-1].text)
        self.assertFalse(telegram_receipts.may_replay(update))
        self.assertLessEqual(len(session.calls[-1].text), 4096)
        self.assertIn("card/71", session.calls[-1].reply_markup.inline_keyboard[0][0].url)
        await send(button="h:scope:board:9", user_id=202)
        self.assertIn("недоступна", session.calls[-1].text)
        await send(button="h:card:71")
        self.assertEqual(history_ui.options(101)["card"], 71)
        await send(text="/history 2026-10-20")
        self.assertIn("обе даты", session.calls[-1].text)
        await send(text=history_ui.LABEL)
        self.assertEqual(store.recent_materials(101), [])
        self.assertNotEqual(history_ui.options(101), history_ui.options(202))


class HistoryValidationTests(unittest.TestCase):
    def test_date_period_respects_timezone_and_dst_and_rejects_invalid_ranges(self):
        with patch.dict(os.environ, {"MEETING_TIMEZONE": "Europe/Berlin"}):
            first, last = history.period("2026-10-25", "2026-10-25")
            self.assertEqual(last-first, 25*3600)
        for first, last in (("2026-10-21", "2026-10-20"), ("2020-01-01", "2026-10-20")):
            with self.assertRaises(ValueError):
                history.period(first, last)
        for value in (True, 1.5, "1.0", 0, -1):
            with self.assertRaises(ValueError):
                history.positive(value)
        self.assertEqual(history_ui.parse_args("/history 2026-10-01 2026-10-20 wiki=7")["collective"], 7)
        with self.assertRaises(ValueError):
            history_ui.parse_args("/history board=5 wiki=7")


if __name__ == "__main__":
    unittest.main()
