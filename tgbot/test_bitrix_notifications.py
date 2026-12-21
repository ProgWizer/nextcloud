import unittest
from unittest.mock import AsyncMock, patch

import bitrix_notifications as notices
import bitrix_review as review
from bitrix_access import parse_account_mapping


class BitrixNotificationsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        acl=patch('bookstack_access.admins',new=AsyncMock(return_value={'103'}))
        acl.start();self.addCleanup(acl.stop)
    row = {"id": "material", "creator_id": "91"}
    link = "https://nextcloud.example/f/100"

    def test_account_dictionary_accepts_profile_links_or_ids_and_rejects_duplicates(self):
        self.assertEqual(parse_account_mapping(
            "# Связки\n\n- 91 → alice\n* https://example.bitrix24.ru/company/personal/user/92/ = bob"),
            {"91": "alice", "92": "bob"})
        with self.assertRaises(ValueError):
            parse_account_mapping("- 91 → alice\n- 92 → alice")

    async def test_creator_receives_only_the_link_from_service_account(self):
        responses = [{"ID": "103"}, 1234]
        with patch.object(notices, "api", new=AsyncMock(side_effect=responses)) as api, \
             patch.object(notices, "transition", return_value=True) as transition:
            await notices.send(None, "base", self.row, self.link)
        self.assertEqual(api.await_args.args[2], "im.message.add")
        self.assertEqual(api.await_args.args[3]["DIALOG_ID"], "91")
        self.assertEqual(api.await_args.args[3]["KEYBOARD"]["BUTTONS"][0]["LINK"], self.link)
        transition.assert_any_call("material", "pending", "sending")
        transition.assert_called_with("material", "sending", "sent")

    async def test_other_senders_cannot_send_results(self):
        responses = [{"ID": "1"}]
        with patch.object(notices, "api", new=AsyncMock(side_effect=responses)) as api:
            with self.assertRaises(notices.ChatUnavailable):
                await notices.send(None, "base", self.row, self.link)
        self.assertEqual(api.await_count, 1)

    async def test_already_claimed_notification_is_not_resent(self):
        responses = [{"ID": "103"}]
        with patch.object(notices, "api", new=AsyncMock(side_effect=responses)) as api, \
             patch.object(notices, "transition", return_value=False):
            await notices.send(None, "base", self.row, self.link)
        self.assertEqual(api.await_count, 1)

    def test_draft_has_protected_sources_and_bookstack_placeholder(self):
        body = notices.review_markdown("Решение: согласовать сроки", {
            "Оригинальная запись": "https://nextcloud.example/f/20",
            "Проверенная расшифровка": "https://nextcloud.example/f/21",
        })
        self.assertIn("согласовать сроки", body)
        self.assertIn("[Оригинальная запись](https://nextcloud.example/f/20)", body)
        self.assertIn("[Проверенная расшифровка](https://nextcloud.example/f/21)", body)
        self.assertIn("в личный чат Битрикс24", body)
        self.assertNotIn("t.me/", body)


class BitrixReviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        acl=patch('bookstack_access.admins',new=AsyncMock(return_value={'103'}))
        acl.start();self.addCleanup(acl.stop)
    row = {"source_name": "Планёрка", "attendees_json": '["91","92","103"]'}
    content = """## Краткие итоги
Исправленный текст
## Задачи встречи
### Подготовить отчёт
- Исполнитель: 91
### Проверить сроки
- Исполнитель: 92
"""

    def test_review_links_and_recipient_bound_previews(self):
        plan = review.delivery_plan(self.row, self.content, "summary")
        self.assertEqual(set(plan), {"91", "92"})
        self.assertIn("Исправленный текст", plan["91"])
        questions = review.delivery_plan(self.row, self.content + '\n## Нерешённые вопросы\nКто проверит сроки?', 'summary')
        self.assertIn('Кто проверит сроки?', questions['91'])
        tasks = review.delivery_plan(self.row, self.content, "tasks")
        self.assertIn("Подготовить отчёт", tasks["91"])
        self.assertNotIn("проверить сроки", tasks["91"].lower())
        self.assertNotEqual(review.fingerprint(plan), review.fingerprint(tasks))
        buttons = review.keyboard("abcdefgh1234", "https://nextcloud.example/f/1",allow_kb=True)["BUTTONS"]
        for action in review.ACTIONS:
            self.assertIn(f"/итоги {action} abcdefgh1234", [button.get("ACTION_VALUE") for button in buttons])

    def test_tasks_cannot_be_dispatched_to_a_nonparticipant_or_by_name(self):
        for assignee in ("95", "Александр", "103"):
            with self.subTest(assignee=assignee), self.assertRaises(ValueError):
                review.delivery_plan(self.row, self.content.replace("Исполнитель: 91", f"Исполнитель: {assignee}"), "tasks")

    def test_task_matches_full_name_and_rejects_namesakes(self):
        content = self.content.replace("Исполнитель: 91", "Исполнитель: анна  соколова")
        plan = review.delivery_plan(self.row, content, "tasks",
                                    {"91": "Анна Соколова", "92": "Иван Петров"})
        self.assertIn("Подготовить отчёт", plan["91"])
        self.assertNotIn("Исполнитель:", plan["91"])
        with self.assertRaises(ValueError):
            review.delivery_plan(self.row, content, "tasks",
                                 {"91": "Анна Соколова", "92": "Анна Соколова"})

    def test_service_account_review_dispatches_only_to_itself(self):
        row = self.row | {"creator_id": "103", "attendees_json": '["103"]'}
        self.assertEqual(set(review.delivery_plan(row, self.content, "summary")), {"103"})
        marker = self.content.split("### Проверить сроки")[0].replace("Исполнитель: 91", "Исполнитель: 103")
        self.assertEqual(set(review.delivery_plan(row, marker, "tasks")), {"103"})
        with self.assertRaises(ValueError):
            review.delivery_plan(row, self.content, "tasks")

    def test_service_organizer_with_invitees_includes_them(self):
        row = self.row | {"creator_id": "103"}
        self.assertEqual(set(review.delivery_plan(row, self.content, "summary")), {"91", "92"})

    async def test_review_link_can_be_sent_to_service_account_itself(self):
        with patch.object(notices, "api", new=AsyncMock(side_effect=[{"ID": "103"}, 1234])) as api, \
             patch.object(notices, "transition", return_value=True):
            await notices.send(None, "base", {"id": "material", "creator_id": "103"}, "https://example.test/f/1")
        self.assertEqual(api.await_args.args[3]["DIALOG_ID"], "103")

    async def test_changed_document_stops_confirmation(self):
        with patch.object(review, "review_data", new=AsyncMock(return_value=(self.row, self.content))), \
             patch.object(review, "deliver", new=AsyncMock()) as deliver, \
             patch.object(notices, "api", new=AsyncMock(side_effect=[
                 [{"id": 91, "name": "Анна Соколова"}, {"id": 92, "name": "Иван Петров"}], 42,
             ])) as api:
            await review.handle(None, "base", "91", "summary", "abcdefgh1234", "0" * 24)
        deliver.assert_not_awaited()
        self.assertEqual(api.await_args.args[3]["DIALOG_ID"], "91")
        self.assertIn("Подтвердить отправку", str(api.await_args.args[3]["KEYBOARD"]))
        self.assertEqual(api.await_count, 2)
        self.assertIn("Получатели: Анна Соколова, Иван Петров", api.await_args.args[3]["MESSAGE"])
        self.assertIn("Исправленный текст", api.await_args.args[3]["MESSAGE"])

    async def test_self_preview_replaces_its_own_command_with_one_card(self):
        row = self.row | {"creator_id": "103", "attendees_json": '["103"]',
                          "source_name": "Телемост · Менеджер"}
        with patch.object(review, "review_data", new=AsyncMock(return_value=(row, self.content))), \
             patch.object(notices, "api", new=AsyncMock(return_value=True)) as api:
            await review.handle(None, "base", "103", "summary", "abcdefgh1234", message_id="42")
        api.assert_awaited_once()
        self.assertEqual(api.await_args.args[2], "im.message.update")
        fields = api.await_args.args[3]
        self.assertEqual(fields["MESSAGE_ID"], 42)
        self.assertIn("Получатель теста: Транскрибатор", fields["MESSAGE"])
        self.assertIn("Итоги встречи «Менеджер»", fields["MESSAGE"])
        self.assertIn("Подтвердить отправку", str(fields["KEYBOARD"]))

    def test_review_command_requires_a_private_dialog_with_author(self):
        event = {"type": "ONIMV2MESSAGEADD", "data": {
            "message": {"authorId": 91, "text": "/итоги summary abcdefgh1234"},
            "chat": {"dialogId": "91", "type": "private"},
        }}
        self.assertEqual(review.private_command(event), ("91", "summary", "abcdefgh1234", None))
        event["data"]["chat"]["dialogId"] = "92"
        self.assertIsNone(review.private_command(event))
