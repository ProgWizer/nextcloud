"""Fresh personal selections and durable, owner-bound control actions."""
import asyncio
import copy
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Chat, Message, Update, User

import identity
from identity_ui import IdentityMiddleware
import nextcloud_objects as nc
import object_actions as actions
import personal_tasks as tasks
import personal_task_ui as ui
import task_control as control
import task_schema as schema
import task_metadata_store as metadata_store
from test_phone_flow import SyntheticSession
import workflow_store as store


def card(ident=1, executor="worker", controllers=("reviewer-a", "reviewer-b"), **changes):
    item = {"id": ident, "title": "Подготовить документ", "description": "Существующий текст",
            "stackId": 2, "assignedUsers": [{"participant": {"uid": executor, "displayname": "Same"}}],
            "owner": "owner", "duedate": "2026-10-20T12:00:00+03:00", "done": None,
            "archived": False, "order": 5, **changes}
    meta = schema.metadata([{"uid": u, "name": "Same"} for u in controllers], project="Проект",
                           stage="В работе", result="Документ готов")
    item["description"] = schema.render(item["description"], item, meta)
    return item


def apply_transition(item, uid, action, **kwargs):
    meta, changes = control.transition(item, uid, action, **kwargs)
    result = {**item, **changes}
    result["description"] = schema.render(item["description"], result, meta)
    return result


class ControlRulesTests(unittest.TestCase):
    def test_control_timestamps_are_localized_without_changing_native_history(self):
        with patch.dict(os.environ, {"MEETING_TIMEZONE": "Europe/Moscow"}):
            submitted = apply_transition(card(), "worker", "submit", now="2026-11-05T11:00:00+00:00")
            accepted = apply_transition(submitted, "reviewer-a", "approve", now="2026-11-05T20:59:00+00:00")
            text = control.describe(accepted)
            self.assertIn("Передал: worker · 05.11.2026 14:00 МСК", text)
            self.assertIn("Решение: reviewer-a · 05.11.2026 23:59 МСК", text)
            self.assertNotRegex(text, r"\d{4}-\d{2}-\d{2}T\d")
            _, _, meta = schema.parse(accepted["description"])
            self.assertEqual(meta["control"]["submitted_at"], "2026-11-05T11:00:00+00:00")
            self.assertEqual(meta["control"]["decided_at"], "2026-11-05T20:59:00+00:00")
            self.assertNotRegex(schema.table(accepted, meta), r"\d{4}-\d{2}-\d{2}T\d")
            self.assertEqual(control.state(accepted), "accepted")

    def test_one_reviewer_completes_task_for_all_reviewers(self):
        original = card()
        submitted = apply_transition(original, "worker", "submit", now="2026-10-20T10:00:00+00:00")
        self.assertEqual(control.actions(submitted, "reviewer-a"), ["approve", "reject"])
        self.assertEqual(control.actions(submitted, "reviewer-b"), ["approve", "reject"])
        self.assertEqual(control.actions(submitted, "outsider"), [])
        accepted = apply_transition(submitted, "reviewer-b", "approve")
        self.assertEqual(control.state(accepted), "accepted")
        self.assertTrue(accepted["done"])
        self.assertEqual(control.actions(accepted, "reviewer-a"), [])
        self.assertIn("Существующий текст", accepted["description"])
        self.assertEqual(accepted["assignedUsers"], original["assignedUsers"])

    def test_external_changes_invalidate_the_submitted_version(self):
        submitted = apply_transition(card(), "worker", "submit")
        for field, value in (("title", "Новое задание"), ("duedate", "2026-10-30"),
                             ("stackId", 3), ("assignedUsers", [{"uid": "someone-else"}])):
            changed = {**submitted, field: value}
            self.assertEqual(control.state(changed), "changed")
            with self.assertRaises(ValueError):
                control.transition(changed, "reviewer-a", "approve")
        changed = copy.deepcopy(submitted)
        _, _, meta = schema.parse(changed["description"])
        meta["result"] = "Другой результат"
        changed["description"] = schema.render(changed["description"], changed, meta)
        self.assertEqual(control.state(changed), "changed")

    def test_rejection_requires_reason_and_resubmission_starts_a_new_round(self):
        submitted = apply_transition(card(), "worker", "submit")
        with self.assertRaises(ValueError):
            control.transition(submitted, "reviewer-a", "reject")
        rejected = apply_transition(submitted, "reviewer-a", "reject", comment="Нужны ссылки на источники")
        self.assertEqual(control.state(rejected), "rejected")
        self.assertFalse(rejected["done"])
        renewed = apply_transition(rejected, "worker", "submit")
        _, _, meta = schema.parse(renewed["description"])
        self.assertEqual(meta["control"]["revision"], 2)
        self.assertEqual(meta["control"]["decided_by"], "")

    def test_legacy_and_no_controller_tasks_remain_actionable_without_guessed_roles(self):
        original = card(controllers=())
        self.assertEqual(control.actions(original, "worker"), ["complete"])
        finished = apply_transition(original, "worker", "complete")
        self.assertEqual(control.state(finished), "completed")
        native = {**original, "description": "Old native task", "done": "2026-10-20T10:00:00Z"}
        self.assertEqual(control.state(native), "done")
        native["done"] = None
        with self.assertRaisesRegex(ValueError, "Результат"):
            control.transition(native, "worker", "complete")
        native["assignedUsers"] = [{"type": 1, "participant": {"uid": "worker"}}]
        self.assertEqual(control.actions(native, "worker"), [])

    def test_review_does_not_mark_native_done_or_erase_manual_description(self):
        submitted = apply_transition(card(), "worker", "submit")
        self.assertIsNone(submitted["done"])
        prefix, suffix, meta = schema.parse(submitted["description"])
        self.assertIn("Существующий текст", prefix)
        self.assertEqual(control.state(submitted, meta), "review")
        self.assertIn("Ожидает проверки", submitted["description"])

    def test_date_filters_use_local_due_and_review_decision_dates(self):
        original = card(duedate="2026-10-19T22:00:00Z")
        with patch.dict(os.environ, {"MEETING_TIMEZONE": "Europe/Moscow"}):
            self.assertEqual(tasks.local_day(original["duedate"]), date(2026, 10, 20))
            self.assertTrue(tasks.matches(original, None, {**tasks.DEFAULT, "period": "today"}, date(2026, 10, 20)))
            self.assertFalse(tasks.matches(original, None, {**tasks.DEFAULT, "period": "overdue"}, date(2026, 10, 20)))
        submitted = apply_transition(original, "worker", "submit", now="2026-10-18T10:00:00+00:00")
        selection = {**tasks.DEFAULT, "role": "check", "period": "today"}
        self.assertTrue(tasks.matches(submitted, None, selection, date(2026, 10, 20)))
        selection.update(period="custom", start="2026-10-19", end="2026-10-20")
        self.assertFalse(tasks.matches(submitted, None, selection, date(2026, 10, 20)))


class PersonalTasksTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.enterContext(patch.dict(os.environ, {
            "REVIEW_DB_PATH": str(Path(self.temp.name)/"state.sqlite"),
            "NEXTCLOUD_PUBLIC_URL": "https://cloud.example", "ALLOWED_TELEGRAM_USER_IDS": "101,202,303,404",
            "MEETING_TIMEZONE": "Europe/Moscow",
        }, clear=True))
        store.initialize()
        self.identities = {101: "worker", 202: "reviewer-a", 303: "reviewer-b", 404: "outsider"}
        self.enterContext(patch.object(identity, "credentials", side_effect=lambda: identity.Credentials(
            "https://cloud.example", self.identities[identity.actor_id()], "synthetic", "synthetic")))
        self.cards = {1: card()}
        self.boards = [{"id": 1, "title": "Проект", "permissions": {"PERMISSION_EDIT": True}}]
        self.board_mock = self.enterContext(patch.object(nc, "list_boards", new=AsyncMock(side_effect=lambda **kwargs: copy.deepcopy(self.boards))))
        self.stack_mock = self.enterContext(patch.object(nc, "list_stacks", new=AsyncMock(side_effect=lambda board: [
            {"id": 2, "title": "В работе", "cards": metadata_store.hydrate(copy.deepcopy(list(self.cards.values())))}])))
        self.get_mock = self.enterContext(patch.object(nc, "get_card", new=AsyncMock(side_effect=self.get)))
        self.enterContext(patch.object(nc, "list_board_users", new=AsyncMock(return_value=[
            {"uid": v, "displayname": "Same"} for v in self.identities.values()])))
        self.put_mock = self.enterContext(patch.object(nc, "_json", new=AsyncMock(side_effect=self.write)))

    async def get(self, board, stack, ident):
        return metadata_store.hydrate([copy.deepcopy(self.cards[ident])])[0]

    def saved_state(self):
        return control.state(metadata_store.hydrate([self.cards[1]])[0])

    async def write(self, method, path, **kwargs):
        self.assertEqual(method, "PUT")
        ident = int(path.split("/")[-1])
        self.cards[ident].update(copy.deepcopy(kwargs["json_data"]))
        return copy.deepcopy(self.cards[ident])

    def query(self, data, user=101):
        return SimpleNamespace(data=data, from_user=SimpleNamespace(id=user), answer=AsyncMock(),
                               message=SimpleNamespace(chat=SimpleNamespace(id=user, type="private"), answer=AsyncMock()))

    async def stage(self, action, user, comment=""):
        message = self.query("", user).message
        with identity.acting_as(user):
            await ui.stage(message, user, actions.deck_resource(1, 2, 1), action, comment)
        return message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data

    async def confirm(self, button, user):
        query = self.query(button, user)
        with identity.acting_as(user):
            await actions.action_callback(query)
        return query

    async def test_executor_and_two_reviewers_have_distinct_fresh_lists(self):
        rows, _, _ = await tasks.collect("worker", tasks.DEFAULT)
        self.assertEqual(len(rows), 1)
        check = {**tasks.DEFAULT, "role": "check"}
        self.assertEqual((await tasks.collect("reviewer-a", check))[0], [])
        self.cards[1] = apply_transition(self.cards[1], "worker", "submit")
        for uid in ("reviewer-a", "reviewer-b"):
            self.assertEqual(len((await tasks.collect(uid, check))[0]), 1)
        self.assertEqual((await tasks.collect("outsider", check))[0], [])
        self.cards[1]["duedate"] = "2026-11-01"
        self.assertEqual((await tasks.collect("reviewer-a", check))[0], [])
        self.assertEqual(len((await tasks.collect("worker", {**tasks.DEFAULT, "status": "changed"}))[0]), 1)
        self.cards[1]["assignedUsers"] = [{"uid": "outsider"}]
        self.assertEqual((await tasks.collect("worker", tasks.DEFAULT))[0], [])

    async def test_lost_project_access_never_falls_back_to_cached_roles(self):
        import task_index
        task_index.observe(1, 2, self.cards[1])
        self.boards.clear()
        self.assertEqual((await tasks.collect("worker", tasks.DEFAULT))[0], [])
        with self.assertRaises(ValueError):
            await tasks.collect("worker", {**tasks.DEFAULT, "board": 1})
        self.stack_mock.assert_not_awaited()

    async def test_partial_failure_is_visible_and_unknown_metadata_does_not_hide_executor_task(self):
        self.boards.append({"id": 9, "title": "Недоступный источник"})
        async def stacks(board):
            if board == 9:
                raise nc.NextcloudError("Synthetic unavailable")
            return [{"id": 2, "cards": list(self.cards.values())}]
        self.stack_mock.side_effect = stacks
        self.cards[1]["description"] = "<!-- meeting-bot:task:v1:broken"
        rows, warnings, _ = await tasks.collect("worker", tasks.DEFAULT)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["state"], "unknown")
        self.assertGreaterEqual(len(warnings), 2)

    async def test_confirmed_control_is_single_use_and_keeps_native_fields(self):
        original = copy.deepcopy(self.cards[1])
        submit = await self.stage("submit", 101)
        await self.confirm(submit, 404)
        self.put_mock.assert_not_awaited()
        await self.confirm(submit, 101)
        await self.confirm(submit, 101)
        self.assertEqual(self.put_mock.await_count, 1)
        self.assertNotIn(schema.START, self.cards[1]['description'])
        self.assertEqual(self.saved_state(), "review")
        accept = await self.stage("approve", 202)
        await self.confirm(accept, 202)
        self.assertEqual(self.saved_state(), "accepted")
        for key in ("owner", "order", "assignedUsers", "stackId"):
            self.assertEqual(self.cards[1][key], original[key])
        self.assertEqual(self.cards[1]["duedate"], "2026-10-20T09:00:00+00:00")
        with store._connect() as db:
            history = db.execute("SELECT actor_uid,action FROM task_control_history ORDER BY confirmed_at,rowid").fetchall()
        self.assertEqual([tuple(row) for row in history], [("worker", "submit"), ("reviewer-a", "approve")])

    async def test_two_simultaneous_controllers_produce_one_decision(self):
        self.cards[1] = apply_transition(self.cards[1], "worker", "submit")
        first, second = await self.stage("approve", 202), await self.stage("approve", 303)
        await asyncio.gather(self.confirm(first, 202), self.confirm(second, 303))
        self.put_mock.assert_awaited_once()
        self.assertEqual(self.saved_state(), "accepted")
        with store._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM task_control_history").fetchone()[0], 1)

    async def test_legacy_submission_remains_valid_when_deck_reformats_the_same_deadline(self):
        submitted = apply_transition(self.cards[1], "worker", "submit")
        _, _, meta = schema.parse(submitted["description"])
        meta["control"]["content_hash"] = control.content_hash(submitted, meta, legacy=True)
        submitted["description"] = schema.render(submitted["description"], submitted, meta)
        self.cards[1] = submitted
        self.assertEqual(control.state(submitted), "review")

        updated = await nc.update_card(1, 2, submitted, {})
        self.assertEqual(updated["duedate"], "2026-10-20T09:00:00+00:00")
        self.assertEqual(control.state(updated), "review")
        self.assertEqual(control.state({**updated, "duedate": "2026-10-20T09:01:00+00:00"}), "changed")

    async def test_changed_task_or_removed_role_cancels_prepared_approval(self):
        self.cards[1] = apply_transition(self.cards[1], "worker", "submit")
        confirm = await self.stage("approve", 202)
        self.cards[1]["title"] = "Теперь другое задание"
        await self.confirm(confirm, 202)
        self.put_mock.assert_not_awaited()
        self.assertEqual(control.state(self.cards[1]), "changed")

    async def test_lost_board_permission_blocks_prepared_write(self):
        confirm = await self.stage("submit", 101)
        self.boards.clear()
        await self.confirm(confirm, 101)
        self.put_mock.assert_not_awaited()

    async def test_uncertain_put_is_not_repeated_after_restart(self):
        confirm = await self.stage("submit", 101)
        self.put_mock.side_effect = TimeoutError("Synthetic outcome unknown")
        await self.confirm(confirm, 101)
        store.recover_interrupted_materials()
        await self.confirm(confirm, 101)
        self.put_mock.assert_awaited_once()
        with identity.acting_as(101), self.assertRaisesRegex(ValueError, "Предыдущая операция"):
            await ui.stage(self.query("").message, 101, actions.deck_resource(1, 2, 1), "submit")

    async def test_readback_must_confirm_native_done_and_metadata(self):
        self.cards[1] = apply_transition(self.cards[1], "worker", "submit")
        confirm = await self.stage("approve", 202)
        async def ignore_done(method, path, **kwargs):
            fields = dict(kwargs["json_data"])
            fields["done"] = None  # Simulate an installed API that ignores this field.
            self.cards[1].update(fields)
            return self.cards[1]
        self.put_mock.side_effect = ignore_done
        await self.confirm(confirm, 202)
        with store._connect() as db:
            self.assertEqual(db.execute("SELECT phase FROM object_actions").fetchone()[0], "attention")
            self.assertEqual(db.execute("SELECT count(*) FROM task_control_history").fetchone()[0], 0)

    async def test_read_only_user_can_view_but_cannot_submit(self):
        self.boards[0]["permissions"]["PERMISSION_EDIT"] = False
        # Actual adapter normally filters the edit list.
        self.board_mock.side_effect = lambda **kwargs: copy.deepcopy(self.boards) if kwargs.get("include_readonly") else []
        with identity.acting_as(101):
            query = self.query("")
            await ui.open_card(query.message, 101, 1, 2, 1)
            self.assertNotIn("p:act", str(query.message.answer.await_args.kwargs["reply_markup"]))
            with self.assertRaises(ValueError):
                await ui.stage(query.message, 101, actions.deck_resource(1, 2, 1), "submit")
        self.put_mock.assert_not_awaited()

    async def test_filters_are_per_user_and_menu_cancels_pending_input(self):
        tasks.filters(101, {"board": 1, "role": "check"})
        self.assertEqual(tasks.filters(202), tasks.DEFAULT)
        tasks.set_input(101, "reject", {"version": "old"})
        store.cancel_ready_actions(101)
        self.assertIsNone(tasks.get_input(101))
        tasks.set_input(101, "range", {})
        with store._connect() as db:
            db.execute("UPDATE personal_task_inputs SET created_at=0")
        message = SimpleNamespace(from_user=SimpleNamespace(id=101), text="2026-10-20 2026-10-27", answer=AsyncMock())
        self.assertTrue(await ui.consume_text(message))
        self.assertIn("истекло", message.answer.await_args.args[0])
        self.assertEqual(store.recent_materials(101), [])

    async def test_real_routing_handles_personal_lists_rejection_and_period_input(self):
        dispatcher, router = Dispatcher(), Router()
        dispatcher.update.outer_middleware(IdentityMiddleware())
        router.message.register(ui.entry_message, F.text.in_({ui.DO, ui.CHECK}))
        router.callback_query.register(ui.callback, F.data.startswith("p:"))
        router.callback_query.register(actions.action_callback, F.data.startswith("o:"))
        import intake
        intake.register(router, SimpleNamespace(reprocess_command=AsyncMock(), is_allowed=lambda m: True))
        dispatcher.include_router(router)
        session = SyntheticSession()
        client = Bot("999:synthetic-test-token", session=session)
        sequence = 0
        async def send(user, text=None, button=None):
            nonlocal sequence
            sequence += 1
            sender = User(id=user, is_bot=False, first_name="Same")
            message = Message(message_id=sequence, date=datetime.now(timezone.utc),
                              chat=Chat(id=user, type="private"), from_user=sender, text=text or "Task")
            update = Update(update_id=sequence, message=message) if text else Update(update_id=sequence,
                callback_query=CallbackQuery(id=str(sequence), from_user=sender, chat_instance="synthetic", message=message, data=button))
            await dispatcher.feed_update(client, update)
        with patch.object(identity, "validate_current", new=AsyncMock()):
            await send(101, text=ui.DO)
            self.assertIn("Найдено: 1", session.calls[-1].text)
            await send(101, button="p:act:submit:1:2:1")
            confirmation = session.calls[-1].reply_markup.inline_keyboard[0][0].callback_data
            await send(101, button=confirmation)
            await send(202, text=ui.CHECK)
            self.assertIn("Найдено: 1", session.calls[-1].text)
            await send(202, button="p:act:reject:1:2:1")
            await send(202, text="Добавьте подтверждающую ссылку")
            confirmation = session.calls[-1].reply_markup.inline_keyboard[0][0].callback_data
            self.assertEqual(self.saved_state(), "review")
            await send(202, button=confirmation)
            self.assertEqual(self.saved_state(), "rejected")
            await send(101, button="p:range")
            await send(101, text="2026-10-20 2026-10-20")
            self.assertEqual(tasks.filters(101)["period"], "custom")
            self.assertIn("Найдено: 1", session.calls[-1].text)
            self.assertEqual(store.recent_materials(202), [])


if __name__ == "__main__":
    unittest.main()
