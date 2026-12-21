import copy
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import nextcloud_objects as nc
import task_index as index
import task_schema as schema
import task_metadata_store as metadata_store
import task_role_ui as role_ui
import workflow_store as store
import object_actions
from card_draft import draft_from_text


USERS = [{"uid": "anna-a", "name": "Анна"}, {"uid": "anna-b", "name": "Анна"}]
CARD = {"id": 17, "title": "План", "stackId": 3, "description": "Ручной текст\n[Источник](https://example.test/source)",
        "duedate": "2026-10-21T12:00:00+03:00", "done": None, "archived": False, "order": 5,
        "owner": {"uid": "owner"}, "assignedUsers": [{"participant": {"uid": "worker", "displayname": "Исполнитель"}}]}


class SchemaTests(unittest.TestCase):
    def test_table_keeps_original_and_two_distinct_accounts(self):
        meta = schema.metadata(USERS, project="Проект", stage="В работе")
        text = schema.render(CARD["description"], CARD, meta)
        prefix, suffix, restored = schema.parse(text)
        self.assertEqual(prefix, CARD["description"] + "\n\n")
        self.assertEqual(suffix, "")
        self.assertEqual(restored["controllers"], USERS)
        self.assertIn("Исполнитель", text)
        self.assertIn("21.10.2026 в 12:00", text)
        self.assertNotIn(CARD["duedate"], text)
        self.assertIn("достаточно одного", text)
        self.assertEqual(schema.render(text, CARD, restored), text)
        self.assertEqual(schema.render(text + "\nРучное дополнение", CARD, restored).count("\nРучное дополнение"), 1)

    def test_description_edit_cannot_erase_roles_or_protected_links(self):
        meta = schema.metadata(USERS, sources=["[Источник](https://example.test/source)"])
        original = schema.render("Старое описание", CARD, meta)
        updated = schema.replace_body(original, "Новое описание")
        self.assertEqual(schema.parse(updated)[2]["controllers"], USERS)
        self.assertIn("[Источник](https://example.test/source)", updated)
        self.assertNotIn("Старое описание", updated)

    def test_manual_table_edits_or_duplicate_blocks_are_not_silently_overwritten(self):
        text = schema.render("Ручное описание", CARD, schema.metadata(USERS))
        for broken in (text.replace("| План |", "| Другая задача |"), text + text, text.replace(":v1:", ":v2:")):
            with self.subTest(broken=broken[:30]), self.assertRaises(schema.TaskFormatError):
                schema.render(broken, CARD, schema.metadata())

    def test_free_text_name_is_not_a_native_assignment(self):
        card = CARD | {"assignedUsers": []}
        text = schema.render("", card, schema.metadata(assignee_text="Анна"))
        self.assertIn("аккаунт не выбран", text)
        self.assertEqual(schema.assignees(card), [])

    def test_no_name_guessing_in_explicit_request(self):
        draft = draft_from_text("Подготовить план; контролирующие: Анна, Пётр; срок: 2026-10-21")
        self.assertEqual(draft["tasks"][0]["controller_names"], ["Анна", "Пётр"])
        self.assertNotIn("controllers", draft["tasks"][0])

    def test_cells_do_not_break_markdown_rows(self):
        text = schema.render("", CARD | {"title": "План | этап\nследующий <tag>"}, schema.metadata())
        self.assertIn(r"План \| этап<br>следующий &lt;tag&gt;", text)

    def test_group_assignment_is_not_misread_as_a_person(self):
        card = CARD | {"assignedUsers": [{"type": 1, "participant": {"uid": "worker", "displayname": "Группа"}}]}
        self.assertEqual(schema.assignees(card), [])
        self.assertIn("Групповое назначение", schema.render("", card, schema.metadata()))


class StoreFixture:
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = patch.dict(os.environ, {"REVIEW_DB_PATH": str(Path(directory.name) / "state.sqlite3"),
                                     "ALLOWED_TELEGRAM_USER_IDS": "101"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        store.initialize()
        self.draft = store.save_draft(101, "synthetic", "Подготовить план",
                                     draft_from_text("Подготовить план"), source_kind="text")
        self.item = store.list_items(self.draft, 101)[0]
        store.change_payload(self.item["id"], 101, {"board_id": 1, "stack_id": 3})
        self.item = store.get_item(self.item["id"], 101)


class IndexTests(StoreFixture, unittest.TestCase):
    def test_role_search_uses_uids_and_explicit_board_permissions(self):
        card = CARD | {"description": schema.render(CARD["description"], CARD, schema.metadata(USERS))}
        index.observe(1, 3, card)
        self.assertEqual(len(index.by_role("worker", "assignee", permitted_board_ids=[1])), 1)
        for uid in ("anna-a", "anna-b"):
            self.assertEqual(len(index.by_role(uid, "controller", permitted_board_ids=[1])), 1)
        self.assertEqual(index.by_role("Анна", "controller", permitted_board_ids=[1]), [])
        self.assertEqual(index.by_role("anna-a", "controller", permitted_board_ids=[]), [])
        self.assertEqual(index.by_role("anna-a", "controller", permitted_board_ids=[2]), [])
        card["description"] = schema.render(card["description"], card, schema.metadata(USERS[:1]))
        index.observe(1, 3, card)
        self.assertEqual(index.by_role("anna-b", "controller", permitted_board_ids=[1]), [])
        index.observe(1, 3, card | {"deletedAt": 1})
        self.assertEqual(index.by_role("anna-a", "controller", permitted_board_ids=[1]), [])

    def test_legacy_cards_and_repeated_migration_keep_user_data(self):
        index.observe(1, 3, CARD)
        store.initialize()
        saved = index.by_role("worker", "assignee", permitted_board_ids=[1])[0]
        self.assertEqual(saved["card"], CARD)
        self.assertEqual(saved["role_state"], "legacy")
        self.assertEqual(store.get_item(self.item["id"], 101)["payload"], self.item["payload"])

    def test_unreadable_roles_do_not_leave_a_stale_personal_assignment(self):
        index.observe(1, 3, CARD)
        index.observe(1, 3, CARD | {"assignedUsers": [{"participant": "unsupported"}]})
        self.assertEqual(index.by_role("worker", "assignee", permitted_board_ids=[1]), [])
        with store._connect() as db:
            self.assertEqual(db.execute("SELECT role_state FROM task_snapshots").fetchone()[0], "invalid")

    def test_repeated_choice_is_idempotent_and_stale_save_is_rejected(self):
        session = index.begin(101, {"kind": "draft", "id": self.item["id"]},
                              index.version(self.item["payload"]), USERS, [])
        self.assertIsNone(index.get(session["id"], 202))
        first = index.choose(session["id"], 101, 0, True)
        second = index.choose(session["id"], 101, 0, True)
        self.assertEqual(first["selected"], second["selected"])
        self.assertFalse(index.claim(session["id"], 101, first["revision"]))
        self.assertTrue(index.claim(session["id"], 101, second["revision"]))
        self.assertFalse(index.claim(session["id"], 101, second["revision"]))

    def test_menu_cancels_role_selection(self):
        session = index.begin(101, {}, "version", USERS, [])
        store.cancel_ready_actions(101)
        self.assertIsNone(index.get(session["id"], 101))

    def test_conflicting_draft_edit_preserves_both_fields(self):
        original = self.item["payload"]
        store.change_payload(self.item["id"], 101, {"title": "Изменённый план"})
        self.assertFalse(store.change_task_controllers(self.item["id"], 101, index.version(original), USERS))
        current = store.get_item(self.item["id"], 101)
        self.assertTrue(store.change_task_controllers(self.item["id"], 101, index.version(current["payload"]), USERS))
        store.change_payload(self.item["id"], 101, {"due_date": "2026-10-22"})
        saved = store.get_item(self.item["id"], 101)["payload"]
        self.assertEqual(saved["title"], "Изменённый план")
        self.assertEqual(saved["controllers"], USERS)
        self.assertEqual(saved["due_date"], "2026-10-22")


class AdapterTests(StoreFixture, unittest.IsolatedAsyncioTestCase):
    def restored_meta(self, description):
        self.assertNotIn('meeting-bot:task', description)
        restored = metadata_store.hydrate([CARD | {'description': description}])[0]
        return schema.parse(restored['description'])[2]

    async def test_removing_legacy_marker_preserves_table_and_manual_prose(self):
        old = schema.render(CARD['description'], CARD, schema.metadata(USERS))
        plain, _ = metadata_store.detach(old)
        after = CARD | {'description': plain}
        with patch.object(nc, '_json', new=AsyncMock(side_effect=[CARD | {'description': old}, after, after])) as remote:
            self.assertTrue(await nc.clean_legacy_task_description(1, 3, 17, old))
        self.assertEqual(remote.await_args_list[1].kwargs['json_data']['description'], plain)
        self.assertEqual(self.restored_meta(plain + '\nДополнение')['controllers'], USERS)
        with self.assertRaises(schema.TaskFormatError):
            self.restored_meta(plain.replace('| План |', '| Правка |'))

    async def test_existing_task_source_labels_keep_urls_and_task_control_state(self):
        import task_control
        urls = ['https://cloud.example/apps/files/files/42?openfile=true',
                'https://cloud.example/apps/files/files/43?openfile=true']
        sources = ['Оригинальная запись: ' + urls[0], 'Расшифровка: ' + urls[1]]
        original = CARD | {'description': schema.render('Ручной текст', CARD, schema.metadata(USERS, sources=sources, result='Готово'))}
        meta, native = task_control.transition(original, 'worker', 'submit')
        card = {**original, **native}
        original_format = schema._source_lines
        with patch.object(schema, '_source_lines', side_effect=lambda lines: original_format(lines, canonical=False)):
            old = schema.render(original['description'], card, meta)
        plain, managed = metadata_store.detach(old)
        metadata_store.remember(CARD['id'], plain, managed)
        card['description'] = plain
        expected, _ = metadata_store.detach(schema.refresh_source_labels(old))
        with patch.object(nc, '_json', new=AsyncMock(side_effect=[card, {}, card | {'description': expected}])) as remote:
            self.assertTrue(await nc.refresh_task_source_labels(1, 3, 17, plain))
        raw = remote.await_args_list[1].kwargs['json_data']['description']
        self.assertIn('[Оригинальная запись](https://cloud.example/f/42)', raw)
        self.assertIn('[Расшифровка](https://cloud.example/f/43)', raw)
        self.assertNotIn('openfile=true', raw)
        self.assertNotIn(schema.START, raw)
        stored = metadata_store.hydrate([card | {'description': raw}])[0]
        self.assertEqual(task_control.state(stored), 'review')
        self.assertEqual(schema.parse(stored['description'])[2]['sources'], sources)
        self.assertEqual(schema.refresh_source_labels(stored['description']), stored['description'])

    async def test_prewrite_read_failure_is_cancelled_but_uncertain_write_is_blocked(self):
        resource = object_actions.deck_resource(1, 3, 17)
        for failed_write in (False, True):
            with self.subTest(failed_write=failed_write):
                token = store.stage_object_action(101, "task_roles", resource, {"version": "v", "controllers": USERS})
                query = SimpleNamespace(from_user=SimpleNamespace(id=101), data="o:confirm:" + token,
                                        answer=AsyncMock(), message=SimpleNamespace(answer=AsyncMock()))
                members = AsyncMock(return_value=USERS) if failed_write else AsyncMock(side_effect=TimeoutError())
                with patch.object(object_actions, "snapshot", new=AsyncMock(return_value={"version": "v", "card": CARD, "title": "План"})), \
                     patch.object(nc, "list_board_users", new=members), \
                     patch.object(nc, "list_boards", new=AsyncMock(return_value=[{"id": 1, "title": "Проект"}])), \
                     patch.object(nc, "list_stacks", new=AsyncMock(return_value=[{"id": 3, "title": "В работе"}])), \
                     patch.object(nc, "update_card", new=AsyncMock(side_effect=TimeoutError())) as write:
                    await object_actions.action_callback(query)
                    await object_actions.action_callback(query)
                    self.assertEqual(write.await_count, int(failed_write))
                with store._connect() as db:
                    phase = db.execute("SELECT phase FROM object_actions WHERE token=?", (token,)).fetchone()[0]
                self.assertEqual(phase, "attention" if failed_write else "cancelled")

    async def test_moved_card_is_not_moved_back_by_an_old_editor(self):
        with patch.object(nc, "_json", new=AsyncMock()) as remote, self.assertRaises(nc.NextcloudError):
            await nc.update_card(1, 2, CARD, {"title": "New"})
        remote.assert_not_awaited()

    async def test_result_edit_only_changes_the_result_and_rendered_table(self):
        card = CARD | {"description": schema.render("Описание", CARD, schema.metadata(USERS, result="Прежний результат"))}
        with patch.object(nc, "_json", new=AsyncMock(return_value={})) as remote:
            await nc.update_card(1, 3, card, {"task_result": "Новый результат"})
        payload = remote.await_args.kwargs["json_data"]
        meta = self.restored_meta(payload["description"])
        self.assertEqual(meta["result"], "Новый результат")
        self.assertEqual(meta["controllers"], USERS)
        self.assertEqual(payload["duedate"], "2026-10-21T09:00:00+00:00")
        self.assertEqual(payload["done"], CARD["done"])

    async def test_role_update_preserves_native_state_and_old_description(self):
        with patch.object(nc, "_json", new=AsyncMock(return_value={})) as remote:
            await nc.update_card(1, 3, CARD, {}, task_metadata=schema.metadata(USERS, project="Проект", stage="В работе"))
        payload = remote.await_args.kwargs["json_data"]
        for field in ("title", "order", "done", "archived"):
            self.assertEqual(payload[field], CARD[field])
        self.assertEqual(payload["duedate"], "2026-10-21T09:00:00+00:00")
        self.assertEqual(payload["owner"], "owner")
        self.assertTrue(payload["description"].startswith(CARD["description"]))
        self.assertEqual(self.restored_meta(payload["description"])["controllers"], USERS)

    async def test_text_edit_keeps_existing_role_metadata(self):
        card = CARD | {"description": schema.render("old", CARD, schema.metadata(USERS, sources=["source"]))}
        with patch.object(nc, "_json", new=AsyncMock(return_value={})) as remote:
            await nc.update_card(1, 3, card, {"description": "changed", "title": "New"})
        description = remote.await_args.kwargs["json_data"]["description"]
        self.assertTrue(description.startswith("changed"))
        self.assertIn("| New |", description)
        self.assertEqual(self.restored_meta(description)["controllers"], USERS)
        self.assertIn("source", description)

    async def test_creation_contains_table_and_only_assigns_the_executor(self):
        item = copy.deepcopy(self.item)
        item["payload"].update(controllers=USERS, assignee_uid="worker", assignee_name="Исполнитель",
                               board_name="Проект", stack_name="В работе", due_date="2026-11-10T17:20:00+03:00")
        with patch.object(nc, "_json", new=AsyncMock(side_effect=[{"id": 17}, {}])) as remote, \
             patch.object(nc, "resolve_source_links", new=AsyncMock(return_value=["[Источник](https://example.test/source)"])), \
             patch.dict(os.environ, {"NEXTCLOUD_PUBLIC_URL": "https://example.test"}):
            url = await nc.create_card(item)
            self.assertEqual(self.restored_meta(remote.await_args_list[0].kwargs['json_data']['description'])['controllers'], USERS)
        self.assertIn("/card/17", url)
        payload = remote.await_args_list[0].kwargs["json_data"]
        self.assertEqual(payload["duedate"], "2026-11-10T14:20:00+00:00")
        body = payload["description"]
        self.assertIn("[Источник](https://example.test/source)", body)
        self.assertEqual(remote.await_args_list[1].kwargs["json_data"], {"userId": "worker"})

    async def test_lost_board_membership_prevents_saving_selected_roles(self):
        session = index.begin(101, {"kind": "draft", "id": self.item["id"]},
                              index.version(self.item["payload"]), USERS, USERS)
        query = SimpleNamespace(from_user=SimpleNamespace(id=101), message=SimpleNamespace(answer=AsyncMock()))
        with patch.object(nc, "list_boards", new=AsyncMock(return_value=[{"id": 1}])), \
             patch.object(nc, "list_board_users", new=AsyncMock(return_value=USERS[:1])), \
             self.assertRaises(ValueError):
            await role_ui.save(query, session, 0)
        self.assertEqual(store.get_item(self.item["id"], 101)["payload"]["controllers"], [])
