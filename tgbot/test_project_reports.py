"""Period results, current role-scoped work, directions and real Telegram report routes."""
import copy
from datetime import datetime, timezone
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Chat, Message, Update, User

import identity
from identity_ui import IdentityMiddleware
import intake
import material_ui
import nextcloud_objects as nc
import project_reports as reports
import report_ui
import task_control
import task_schema
import telegram_receipts
from test_phone_flow import SyntheticSession
from test_project_history import HistoryFixture, event
import workflow_store as store


def card(ident, uid="first", *, done=None, due="2026-10-25T09:00:00+03:00"):
    return {"id": ident, "stackId": 50, "title": f"Задача {ident}", "description": "Подготовить рабочий результат.",
            "assignedUsers": [{"type": 0, "participant": {"uid": uid, "displayname": "Имя"}}] if uid else [],
            "done": done, "duedate": due}


def controlled(ident, uid="second", controller="first", *, accept=True):
    value = card(ident, uid)
    meta = task_schema.metadata([{"uid": controller, "name": "Контролирующий"}], result="Проверенный макет")
    value["description"] = task_schema.render(value["description"], value, meta)
    meta, changes = task_control.transition(value, uid, "submit", now="2026-10-10T10:00:00+03:00")
    value.update(changes)
    value["description"] = task_schema.render(value["description"], value, meta)
    if accept:
        meta, changes = task_control.transition(value, controller, "approve", now="2026-10-10T11:00:00+03:00")
        value.update(changes)
        value["description"] = task_schema.render(value["description"], value, meta)
    return value


class ReportTests(HistoryFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cards[5] = [
            card(71), card(72, done="2026-10-03T10:00:00+03:00"), controlled(73),
            card(74, done=True), card(75, done="2026-09-30T23:59:59+03:00"),
            controlled(76, accept=False), card(77, uid="")]
        self.cards[9][0].update(assignedUsers=[{"uid": "second"}], description="Закрытый материал")
        self.members = {5: [{"uid": "first", "displayname": "Одинаковое имя"},
                            {"uid": "second", "displayname": "Одинаковое имя"}],
                        9: [{"uid": "private-person", "displayname": "Закрытый сотрудник"}]}
        patcher = patch.object(nc, "list_board_users", new=AsyncMock(side_effect=self.list_members))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def list_members(self, board):
        return copy.deepcopy(self.members[board])

    async def build(self, *, user=101, **kwargs):
        with identity.acting_as(user):
            return await reports.build("2026-10-01", "2026-10-20", **kwargs)

    async def test_office_results_are_in_period_and_unfinished_are_explicitly_current(self):
        result = await self.build()
        self.assertEqual({row["card"]["id"] for row in result["results"]}, {72, 73})
        self.assertEqual({row["card"]["id"] for row in result["open"]}, {71, 76, 77, 91})
        self.assertEqual([row["card"]["id"] for row in result["unassigned"]], [77])
        self.assertTrue(any("без проверяемой даты" in warning for warning in result["warnings"]))
        text = reports.render(result)
        self.assertIn("Завершено за период: 2", text)
        self.assertIn("Остаётся в работе на момент запроса", text)
        self.assertIn("Заявленный результат: Проверенный макет", text)
        self.assertIn("/board/5/card/72", text)
        self.assertIn("не восстанавливает назначения", text)

    async def test_employee_roles_do_not_turn_controller_into_executor(self):
        result = await self.build(employee="first")
        self.assertEqual({row["card"]["id"] for row in result["results"]}, {72, 73})
        self.assertEqual({row["card"]["id"] for row in result["open"]}, {71, 76})
        self.assertEqual(result["events"], [])
        text = reports.render(result)
        self.assertIn("Роль сотрудника: контролирующий", text)
        self.assertIn("исполнитель: Имя;", text)
        self.assertNotIn("Имя (second)", text)
        self.assertIn("Нет подключённого подтверждённого источника", text)
        self.assertEqual(result["attendance"], [])

    async def test_employee_actions_and_material_edits_are_exact_actor_uid(self):
        result = await self.build(employee="pavel")
        self.assertEqual(result["results"], [])
        self.assertEqual([row["activity_id"] for row in result["events"]], [98, 97, 96])
        self.assertIn("fileId=801", reports.render(result))
        with self.assertRaises(ValueError):
            await self.build(employee="Павел")

    async def test_external_native_completion_is_not_controller_acceptance(self):
        result = await self.build()
        text = reports.render(result)
        self.assertIn("Выполнено в Deck", text)
        value = next(row for row in result["results"] if row["card"]["id"] == 72)
        self.assertEqual(value["state"], "done")
        self.assertIsNone(value["meta"])

    async def test_changed_accepted_content_is_not_a_confirmed_period_result(self):
        self.cards[5][2]["title"] = "Изменено после приёмки"
        result = await self.build()
        self.assertNotIn(73, {row["card"]["id"] for row in result["results"]})
        row = next(row for row in result["open"] if row["card"]["id"] == 73)
        self.assertEqual(row["state"], "changed")

    async def test_bad_control_is_unknown_instead_of_silently_completed(self):
        self.cards[5][2]["description"] += "\n<!-- meeting-bot:task:v99:unknown -->"
        result = await self.build()
        self.assertTrue(any(row["state"] == "unknown" for row in result["open"]))
        self.assertTrue(any("Некоторые поля" in warning for warning in result["warnings"]))

    async def test_two_users_directions_and_history_are_separate(self):
        with identity.acting_as(101):
            await reports.set_direction(5, "Разработка")
            await reports.set_direction(9, "Закрытое направление")
        first, second = await self.build(), await self.build(user=202)
        self.assertIn("Закрытое направление", reports.render(first))
        self.assertNotIn("Закрытое направление", reports.render(second))
        self.assertNotIn("Закрытый сотрудник", reports.render(second))
        with identity.acting_as(202):
            self.assertEqual(reports.directions(), {})
            with self.assertRaises(ValueError):
                await reports.set_direction(9, "Подмена")
        result = await self.build(direction="Разработка")
        self.assertEqual([board["id"] for board in result["boards"]], [5])
        self.assertTrue(all(row["board"]["id"] == 5 for row in result["open"]+result["results"]))
        self.assertTrue(any("Изменения Wiki" in note for note in result["warnings"]))

    async def test_rebinding_does_not_reuse_directions_or_saved_employee_view(self):
        with identity.acting_as(101):
            await reports.set_direction(5, "Прежнее направление")
            reports.view({"kind": "employee", "employee": "first", "first": "2026-10-01", "last": "2026-10-20"})
            self.uids[101] = "new-owner"
            self.assertIsNone(reports.view())
            self.assertEqual(reports.directions(), {})

    async def test_source_change_during_report_discarded_without_stale_answer(self):
        original = self.list_members
        async def change(board):
            self.cards[5][0]["title"] = "Внешняя правка во время сбора"
            return await original(board)
        with patch.object(nc, "list_board_users", side_effect=change), self.assertRaisesRegex(ValueError, "изменились"):
            await self.build()

    async def test_access_revoked_during_report_discarded(self):
        async def revoke(board):
            self.allowed[101].discard(5)
            return []
        with patch.object(nc, "list_board_users", side_effect=revoke), self.assertRaisesRegex(ValueError, "изменились"):
            await self.build()

    async def test_wiki_revocation_after_history_read_hides_source_before_report_delivery(self):
        original = self.list_members
        async def revoke(board):
            self.denied_file = True
            return await original(board)
        with patch.object(nc, "list_board_users", side_effect=revoke):
            result = await self.build(employee="pavel")
        self.assertNotIn("fileId=801", reports.render(result))
        self.assertTrue(any("статьи скрыта" in note for note in result["warnings"]))

    async def test_calendar_invitation_is_not_attendance_or_employee_work(self):
        self.values.append(event(80, "Приглашение на встречу", app="calendar", kind="calendar", actor="first"))
        result = await self.build(employee="first")
        self.assertEqual(result["attendance"], [])
        self.assertNotIn("Приглашение на встречу", reports.render(result))
        self.assertIn("неподтверждённое участие", reports.render(result))

    async def test_group_assignment_is_not_an_individual_employee(self):
        self.cards[5].append(card(78, uid=""))
        self.cards[5][-1]["assignedUsers"] = [{"type": 1, "participant": {"uid": "first"}}]
        result = await self.build(employee="first")
        self.assertNotIn(78, {row["card"]["id"] for row in result["open"]})
        result = await self.build()
        self.assertIn(78, {row["card"]["id"] for row in result["unassigned"]})

    async def test_real_report_routes_period_person_direction_and_no_material_admission(self):
        dispatcher, router, app = Dispatcher(), Router(), Router()
        dispatcher.update.outer_middleware(IdentityMiddleware())
        router.message.register(report_ui.entry_message, Command("report", "employee"))
        router.message.register(report_ui.entry_message, F.text.in_({report_ui.OFFICE, report_ui.EMPLOYEE}))
        router.message.register(report_ui.direction_message, Command("direction"))
        router.callback_query.register(report_ui.callback, F.data.startswith("rep:"))
        intake.register(app, SimpleNamespace(is_allowed=lambda msg: True, reprocess_command=AsyncMock()))
        dispatcher.include_router(router)
        dispatcher.include_router(app)
        session = SyntheticSession()
        client = Bot("999:synthetic-test-token", session=session)
        count = 0
        replay_allowed = {}
        async def send(text=None, button=None, user_id=101):
            nonlocal count
            count += 1
            user = User(id=user_id, is_bot=False, first_name="Synthetic")
            message = Message(message_id=count, date=datetime.now(timezone.utc), from_user=user,
                              chat=Chat(id=user_id, type="private"), text=text or "Report")
            update = Update(update_id=count, message=message) if text is not None else Update(
                update_id=count, callback_query=CallbackQuery(id=str(count), from_user=user,
                    message=message, chat_instance="synthetic", data=button))
            replay_allowed[update.update_id] = telegram_receipts.may_replay(update)
            await dispatcher.feed_update(client, update)
            return update
        update = await send(text="/report 2026-10-01 2026-10-20 board=5")
        self.assertFalse(telegram_receipts.may_replay(update))
        self.assertIn("Отчёт проектного офиса", session.calls[-1].text)
        self.assertLessEqual(len(session.calls[-1].text), 4096)
        await send(text="/employee first 2026-10-01 2026-10-20")
        self.assertIn("Отчёт по сотруднику Одинаковое имя", session.calls[-1].text)
        await send(button="rep:office:0")
        self.assertIn("Отчёт проектного офиса", session.calls[-1].text)
        await send(text="/direction 5 Разработка")
        self.assertIn("сохранено", session.calls[-1].text)
        await send(text="/direction")
        self.assertIn("группа проектов", session.calls[-1].text)
        await send(button="rep:dirboard:5")
        self.assertIn("Напишите название", session.calls[-1].text)
        update = await send(text="Продажи")
        self.assertFalse(replay_allowed[update.update_id])
        self.assertIn("сохранено", session.calls[-1].text)
        with identity.acting_as(101):
            self.assertEqual(reports.directions()[5], "Продажи")
        await send(button="rep:export:xlsx")
        self.assertEqual(session.calls[-1].__api_method__, "sendDocument")
        self.assertTrue(session.calls[-1].document.filename.endswith(".xlsx"))
        await send(button="rep:export:docx")
        self.assertEqual(session.calls[-1].__api_method__, "sendDocument")
        await send(button="rep:dirclear:5")
        with identity.acting_as(101):
            self.assertEqual(reports.directions(), {})
        await send(text="/employee")
        self.assertIn("Выберите аккаунт", session.calls[-1].text)
        await send(button="rep:person:"+reports.person_key("second"))
        with identity.acting_as(101):
            self.assertEqual(reports.view()["employee"], "second")
        await send(button="rep:scope:9", user_id=202)
        self.assertIn("недоступен", session.calls[-1].text)
        self.assertEqual(store.recent_materials(101), [])

    def test_employee_parse_uses_complete_date_pattern_and_preserves_numeric_uid(self):
        value = report_ui.parse("/employee 2026-ai 2026-10-01 2026-10-20 board=5")
        self.assertEqual(value["employee"], "2026-ai")
        self.assertEqual(report_ui.parse("/employee 5583912820")["employee"], "5583912820")
        self.assertNotIn("employee", report_ui.parse("/employee 2026-10-01 2026-10-20"))
        with self.assertRaises(ValueError):
            report_ui.parse("/report wiki=7")


if __name__ == "__main__":
    unittest.main()
