"""One shared project summary, preserved manual text, partial writes and native UI."""
import asyncio
import copy
from datetime import datetime, timezone
import json
import re
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import unquote

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Chat, Message, Update, User

import identity
from identity_ui import IdentityMiddleware
import intake
import material_ui
import nextcloud_objects as nc
import object_actions
import project_reports
import project_summary as summary
import project_ui
from test_phone_flow import SyntheticSession
from test_project_history import HistoryFixture
import wiki_sources
import workflow_store as store

REAL_CATALOGUE, REAL_READ = wiki_sources.catalogue, wiki_sources.read


class SummaryTests(HistoryFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.write_boards = {101: {5, 9}, 202: {5}}
        self.read_wiki = {101: True, 202: True}
        self.write_wiki = {101: True, 202: True}
        self.pages = {800: {"id": 800, "title": "Главная", "fileName": "Readme.md", "parentId": 0}}
        self.texts, self.etags = {800: "# Главная\n"}, {800: 1}
        self.calls = []
        self.inject_failure = None
        self.collective = {"id": 7, "name": "Проектная Wiki", "canEdit": True}
        for name, replacement in [
            ("_json", AsyncMock(side_effect=self.api)), ("_request", AsyncMock(side_effect=self.dav)),
            ("list_collectives", AsyncMock(side_effect=self.collectives)),
            ("_configuration", lambda: (identity.credentials().base, identity.credentials().uid, "synthetic")),
        ]:
            patcher = patch.object(nc, name, new=replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name, replacement in [("catalogue", REAL_CATALOGUE), ("read", REAL_READ)]:
            patcher = patch.object(wiki_sources, name, new=replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def list_boards(self, *, include_readonly=False):
        user = identity.actor_id()
        return [{**self.boards[bid], "permissions": {"PERMISSION_READ": True, "PERMISSION_EDIT": bid in self.write_boards[user]}}
                for bid in self.allowed[user] if include_readonly or bid in self.write_boards[user]]

    async def collectives(self, *, include_readonly=False):
        user = identity.actor_id()
        if not self.read_wiki[user] or (not include_readonly and not self.write_wiki[user]):
            return []
        return [{**self.collective, "canEdit": self.write_wiki[user]}]

    async def api(self, method, path, **kwargs):
        self.calls.append((method, path))
        if nc.COLLECTIVES_PATH+"/collectives/" in path:
            if not self.read_wiki[identity.actor_id()]:
                raise nc.NextcloudError("Denied", status=403)
            if method == "GET":
                return {"pages": copy.deepcopy(list(self.pages.values()))}
            if method == "POST":
                ident = max(self.pages)+1
                page = {"id": ident, "title": kwargs["json_data"]["title"], "fileName": f"state-{ident}.md", "parentId": 800}
                self.pages[ident] = page
                self.texts[ident], self.etags[ident] = "# "+page["title"]+"\n", 1
                if self.inject_failure == "wiki_create_after":
                    raise TimeoutError()
                return {"page": copy.deepcopy(page)}
        if path.endswith("user_folder"):
            return {"user_folder": "/.Collectives"}
        match = re.search(r"/boards/(\d+)/stacks/(\d+)/cards(?:/(\d+))?$", path)
        if match:
            bid, sid = int(match[1]), int(match[2])
            if bid not in self.allowed[identity.actor_id()]:
                raise nc.NextcloudError("Denied", status=403)
            if method == "POST":
                value = {"id": max([card["id"] for values in self.cards.values() for card in values]+[100])+1,
                         "stackId": sid, "owner": "first", "assignedUsers": [], "done": None, "archived": False,
                         **kwargs["json_data"]}
                self.cards[bid].append(value)
                if self.inject_failure == "card_create_after":
                    raise TimeoutError()
                return copy.deepcopy(value)
            card = next(card for card in self.cards[bid] if card["id"] == int(match[3]))
            if method == "GET":
                return copy.deepcopy(card)
            if method == "PUT":
                card.update(copy.deepcopy(kwargs["json_data"]))
                if self.inject_failure == "card_update_after":
                    raise TimeoutError()
                return copy.deepcopy(card)
        raise AssertionError((method, path))

    async def dav(self, method, path, **kwargs):
        self.calls.append((method, path))
        self.assertTrue(path.startswith(f"/remote.php/dav/files/{self.uids[identity.actor_id()]}/"))
        if not self.read_wiki[identity.actor_id()] or self.denied_file:
            raise nc.NextcloudError("Denied", status=403)
        ident = int(re.search(r"state-(\d+)\.md", unquote(path))[1])
        if method == "GET":
            return 200, self.texts[ident].encode(), {"ETag": f'"v{self.etags[ident]}"'}
        if method == "PUT":
            self.assertEqual(kwargs["extra_headers"]["If-Match"], f'"v{self.etags[ident]}"')
            if self.inject_failure == "wiki_precondition":
                raise nc.NextcloudError("Changed", status=412)
            self.texts[ident] = kwargs["data"].decode()
            self.etags[ident] += 1
            if self.inject_failure == "wiki_put_after":
                raise TimeoutError()
            return 204, b""
        raise AssertionError(method)

    async def stage(self, user=101):
        with identity.acting_as(user):
            return await summary.stage(SimpleNamespace(answer=AsyncMock()), user, 5, 7, 50)

    async def confirm(self, token, user=101):
        query = SimpleNamespace(message=SimpleNamespace(answer=AsyncMock()))
        with identity.acting_as(user):
            claimed = store.claim_object_action(token, user)
            if claimed:
                await summary.confirm(query, claimed, token)
        return claimed, query.message.answer

    async def publish(self, user=101):
        await self.confirm(await self.stage(user), user)
        with identity.acting_as(user):
            return summary.mapping(5)

    def posts(self):
        return [path for method, path in self.calls if method == "POST"]

    async def test_create_once_and_update_same_objects_after_restart(self):
        first = await self.publish()
        self.assertEqual(len(self.posts()), 2)
        self.assertEqual(first["phase"], "ready")
        self.assertIn("Что требует уточнения", self.texts[first["page_id"]])
        self.assertIn("не назначен", self.texts[first["page_id"]])
        created = next(card for card in self.cards[5] if card["id"] == first["card_id"])
        self.assertIn(f'fileId={first["page_id"]}', created["description"])
        store.initialize()
        self.cards[5][0]["title"] = "Обновлённый рабочий план"
        second = await self.publish()
        self.assertEqual((first["page_id"], first["card_id"]), (second["page_id"], second["card_id"]))
        self.assertEqual(len(self.posts()), 2)
        self.assertIn("Обновлённый рабочий план", self.texts[first["page_id"]])
        with identity.acting_as(101):
            rows = (await project_reports.snapshot(5))["tasks"]
        self.assertEqual([row["card"]["id"] for row in rows], [71])

    async def test_two_people_share_one_project_mapping_and_native_ids(self):
        first = await self.publish()
        second = await self.publish(202)
        self.assertEqual((first["page_id"], first["card_id"]), (second["page_id"], second["card_id"]))
        self.assertEqual(len(self.posts()), 2)
        self.assertTrue(any("/files/second/" in path for _, path in self.calls))
        with store._connect() as db:
            self.assertEqual({row[0] for row in db.execute("SELECT user_id FROM project_recording_pages")},
                             {101, 202})

    async def test_manual_additions_preserved_in_both_objects(self):
        saved = await self.publish()
        self.texts[saved["page_id"]] += "\nОбщий статус: ожидаем решение заказчика.\n"
        self.etags[saved["page_id"]] += 1
        card = next(card for card in self.cards[5] if card["id"] == saved["card_id"])
        card["description"] += "\nРучная заметка координатора.\n"
        card.update(duedate="2026-11-30T09:00:00+03:00", done=None, order=17)
        self.cards[5][0].update(duedate="2026-10-25T10:00:00+03:00", done="2026-10-24T07:00:00+00:00")
        await self.publish()
        self.assertTrue(self.texts[saved["page_id"]].endswith("Общий статус: ожидаем решение заказчика.\n"))
        self.assertTrue(card["description"].endswith("Ручная заметка координатора.\n"))
        self.assertIn("завершено по текущим карточкам: 1", card["description"])
        self.assertEqual(datetime.fromisoformat(card["duedate"]), datetime(2026, 11, 30, 6, tzinfo=timezone.utc))
        self.assertEqual(card["order"], 17)
        self.assertEqual(len(self.posts()), 2)

    async def test_hand_edited_managed_block_refuses_overwrite(self):
        saved = await self.publish()
        self.texts[saved["page_id"]] = self.texts[saved["page_id"]].replace("Текущие задачи", "Ручные задачи")
        before = len(self.calls)
        with self.assertRaisesRegex(ValueError, "отредактирована"):
            await self.stage()
        self.assertFalse(any(method != "GET" for method, _ in self.calls[before:]))

    async def test_changed_project_preview_or_changed_owner_does_not_write(self):
        token = await self.stage()
        self.cards[5][0]["title"] = "Изменено до подтверждения"
        await self.confirm(token)
        self.assertEqual(self.posts(), [])
        with identity.acting_as(101):
            self.assertIsNone(summary.mapping(5))
        token = await self.stage()
        self.uids[101] = "different-person"
        await self.confirm(token)
        self.assertEqual(self.posts(), [])

    async def test_revoked_board_or_wiki_access_blocks_confirmation(self):
        for permission in ("board", "wiki"):
            token = await self.stage()
            if permission == "board":
                self.write_boards[101].remove(5)
            else:
                self.write_wiki[101] = False
            await self.confirm(token)
            self.assertEqual(self.posts(), [])
            self.write_boards[101].add(5)
            self.write_wiki[101] = True

    async def test_conditional_rejection_requires_check_then_reuses_known_ids(self):
        saved = await self.publish()
        self.cards[5][0]["title"] = "Новый план"
        token = await self.stage()
        self.inject_failure = "wiki_precondition"
        await self.confirm(token)
        with identity.acting_as(101):
            self.assertEqual(summary.mapping(5)["phase"], "attention")
            self.inject_failure = None
            await summary.reconcile(5)
        await self.publish()
        self.assertEqual(len(self.posts()), 2)
        self.assertIn("Новый план", self.texts[saved["page_id"]])

    async def test_applied_wiki_put_timeout_can_be_read_back_and_resumed_without_duplicate(self):
        self.inject_failure = "wiki_put_after"
        await self.confirm(await self.stage())
        with identity.acting_as(101):
            saved = summary.mapping(5)
            self.assertEqual(saved["phase"], "attention")
            self.assertIsNotNone(saved["page_id"])
            self.assertIsNone(saved["card_id"])
            with self.assertRaises(ValueError):
                await summary.stage(SimpleNamespace(answer=AsyncMock()), 101, 5, 7, 50)
            self.inject_failure = None
            await summary.reconcile(5)
        complete = await self.publish()
        self.assertEqual(complete["page_id"], saved["page_id"])
        self.assertEqual(len(self.posts()), 2)

    async def test_unknown_page_create_timeout_never_repeats_post(self):
        self.inject_failure = "wiki_create_after"
        await self.confirm(await self.stage())
        store.recover_interrupted_materials()
        with identity.acting_as(101):
            self.assertEqual(summary.mapping(5)["phase"], "attention")
            with self.assertRaises(ValueError):
                await summary.reconcile(5)
        self.assertEqual(len(self.posts()), 1)
        self.assertEqual(len(self.pages), 2)

    async def test_unknown_card_create_timeout_never_creates_second_card(self):
        self.inject_failure = "card_create_after"
        await self.confirm(await self.stage())
        with identity.acting_as(101):
            self.assertEqual(summary.mapping(5)["phase"], "attention")
            with self.assertRaises(ValueError):
                await summary.reconcile(5)
        self.assertEqual(len(self.posts()), 2)
        self.assertEqual(sum(summary.is_overview(card) for card in self.cards[5]), 1)

    async def test_known_card_update_timeout_reconciles_by_exact_description(self):
        saved = await self.publish()
        self.cards[5].append({"id": 72, "stackId": 50, "title": "Дополнительная задача", "description": ""})
        token = await self.stage()
        self.inject_failure = "card_update_after"
        await self.confirm(token)
        with identity.acting_as(101):
            self.assertEqual(summary.mapping(5)["phase"], "attention")
            self.inject_failure = None
            await summary.reconcile(5)
        self.assertEqual(len(self.posts()), 2)
        self.assertEqual(summary.is_overview(next(card for card in self.cards[5] if card["id"] == saved["card_id"])), True)

    async def test_deleted_registered_objects_do_not_trigger_recreation(self):
        saved = await self.publish()
        self.pages.pop(saved["page_id"])
        with self.assertRaises(ValueError):
            await self.stage()
        self.assertEqual(len(self.posts()), 2)

    async def test_known_summary_is_not_counted_as_unassigned_work_in_office_report(self):
        await self.publish()
        with identity.acting_as(101):
            snapshot = await project_reports.snapshot(5)
        self.assertEqual(len(snapshot["tasks"]), 1)
        self.assertEqual(snapshot["tasks"][0]["card"]["id"], 71)

    async def test_incomplete_native_columns_stop_creation(self):
        with patch.object(nc, "list_stacks", new=AsyncMock(return_value=[{"id": 50}])):
            with self.assertRaisesRegex(ValueError, "неполный"):
                await self.stage()
        self.assertEqual(self.posts(), [])

    async def test_recovery_cannot_release_a_currently_running_publication(self):
        token = await self.stage()
        with identity.acting_as(101):
            claimed = store.claim_object_action(token, 101)
            summary.begin_mapping(claimed["value"], token)
            with self.assertRaisesRegex(ValueError, "ещё выполняется"):
                await summary.reconcile(5)
            store.recover_interrupted_materials()
            self.assertEqual(summary.mapping(5)["phase"], "attention")

    async def test_oversized_summary_does_not_create_an_empty_page(self):
        original = summary.sources
        async def huge(*args, **kwargs):
            value = await original(*args, **kwargs)
            value["text"] = "я"*summary.DOCUMENT_LIMIT
            return value
        with patch.object(summary, "sources", side_effect=huge), self.assertRaisesRegex(ValueError, "размер"):
            await self.stage()
        self.assertEqual(self.posts(), [])

    async def test_sources_link_only_confirmed_accessible_meeting_pages(self):
        self.pages[900] = {"id": 900, "title": "Протокол решения", "fileName": "state-900.md", "parentId": 800}
        self.texts[900], self.etags[900] = "# Протокол\nРешение принято.", 1
        draft_id = store.save_draft(101, "Synthetic meeting", "Проверенная копия", {
            "tasks": [{"title": "План", "board_id": 5, "stack_id": 50}],
            "wiki_draft": {"title": "Протокол", "body": "Решение"}})
        with store._connect() as db:
            for row in db.execute("SELECT id,kind,payload_json FROM items WHERE draft_id=?", (draft_id,)).fetchall():
                payload = json.loads(row["payload_json"])
                payload.update({"board_id": 5, "stack_id": 50} if row["kind"] == "task" else {"collective_id": 7})
                db.execute("UPDATE items SET payload_json=? WHERE id=?", (json.dumps(payload), row["id"]))
            db.execute("UPDATE items SET status='done',resource_url=? WHERE draft_id=? AND kind='task'",
                       ("https://cloud.example/apps/deck/#/board/5/card/71", draft_id))
            db.execute("UPDATE items SET status='done',resource_url=? WHERE draft_id=? AND kind='wiki'",
                       ("https://cloud.example/apps/collectives/Project/Protocol?fileId=900", draft_id))
        with identity.acting_as(101):
            source = await summary.sources(5)
            self.assertIn("fileId=900", source["text"])
            self.denied_file = True
            private = await summary.sources(5)
        self.assertNotIn("Протокол решения", private["text"])
        self.assertNotIn("fileId=900", private["text"])
        self.assertNotEqual(private["version"], source["version"])

    async def test_duplicate_title_detected_before_creation(self):
        self.pages[801] = {"id": 801, "title": summary.title(5), "fileName": "state-801.md", "parentId": 800}
        with self.assertRaisesRegex(ValueError, "дубля"):
            await self.stage()
        self.assertEqual(self.posts(), [])

    async def test_parallel_confirmations_are_serialized_for_the_shared_project(self):
        first, second = await self.stage(), await self.stage(202)
        await asyncio.gather(self.confirm(first), self.confirm(second, 202))
        self.assertEqual(len(self.posts()), 2)

    async def test_cancelling_or_foreign_confirm_does_not_publish(self):
        token = await self.stage()
        claimed, _ = await self.confirm(token, 202)
        self.assertIsNone(claimed)
        store.cancel_object_action(token, 101)
        claimed, _ = await self.confirm(token)
        self.assertIsNone(claimed)
        self.assertEqual(self.posts(), [])

    async def test_read_only_project_can_show_current_state_but_not_publish(self):
        self.write_boards[202].clear()
        message = SimpleNamespace(answer=AsyncMock())
        with identity.acting_as(202):
            await project_ui.show(message, 202, 5)
            self.assertIn("только для чтения", message.answer.call_args.args[0])
            self.assertTrue((await summary.sources(5))["active_count"])
        with self.assertRaises(ValueError):
            await self.stage(202)
        self.assertEqual(self.posts(), [])

    async def test_full_preview_and_creation_through_real_routers(self):
        dispatcher, router, actions, app = Dispatcher(), Router(), Router(), Router()
        dispatcher.update.outer_middleware(IdentityMiddleware())
        router.message.register(project_ui.entry_message, Command("project"))
        router.message.register(project_ui.entry_message, F.text == project_ui.LABEL)
        router.callback_query.register(project_ui.callback, F.data.startswith("ps:"))
        actions.callback_query.register(object_actions.action_callback, F.data.startswith("o:"))
        intake.register(app, SimpleNamespace(is_allowed=lambda message: True, reprocess_command=AsyncMock()))
        dispatcher.include_router(router)
        dispatcher.include_router(actions)
        dispatcher.include_router(app)
        session = SyntheticSession()
        client = Bot("999:synthetic-test-token", session=session)
        count = 0
        async def send(text=None, button=None, user_id=101):
            nonlocal count
            count += 1
            user = User(id=user_id, is_bot=False, first_name="Synthetic")
            message = Message(message_id=count, date=datetime.now(timezone.utc), from_user=user,
                              chat=Chat(id=user_id, type="private"), text=text or "Project")
            update = Update(update_id=count, message=message) if text is not None else Update(
                update_id=count, callback_query=CallbackQuery(id=str(count), from_user=user, message=message,
                    chat_instance="synthetic", data=button))
            await dispatcher.feed_update(client, update)
        await send(text="/project 5")
        await send(button="ps:wikis:5:0")
        await send(button="ps:stacks:5:7")
        await send(button="ps:stage:5:7:50")
        callback = session.calls[-1].reply_markup.inline_keyboard[1][0].callback_data
        token = callback.split(":")[-1]
        await send(button=f"ps:preview:{token}:0")
        self.assertIn("Предпросмотр", session.calls[-1].text)
        self.assertEqual(self.posts(), [])
        await send(button=callback, user_id=202)
        self.assertEqual(self.posts(), [])
        await send(button=callback)
        self.assertEqual(len(self.posts()), 2)
        await send(button=callback)
        self.assertEqual(len(self.posts()), 2)
        self.assertEqual(store.recent_materials(101), [])


class SummaryBlockTests(unittest.TestCase):
    def test_managed_section_preserves_exact_surrounding_text_and_rejects_ambiguous_versions(self):
        text = summary.section("Ручное вступление\r\n", "wiki", 5, "Старый срез")
        text += "\nРучной итог."
        updated = summary.section(text, "wiki", 5, "Новый срез")
        self.assertTrue(updated.startswith("Ручное вступление\r\n"))
        self.assertTrue(updated.endswith("\nРучной итог."))
        self.assertEqual(summary.section(updated, "wiki", 5), "Новый срез\n")
        for broken in (text+text, text.replace(":v1:", ":v2:"), text.replace("Старый срез", "Правка"),
                       text.replace(":v1:5:", ":v1:9:")):
            with self.assertRaises(ValueError):
                summary.section(broken, "wiki", 5, "Изменение")


if __name__ == "__main__":
    unittest.main()
