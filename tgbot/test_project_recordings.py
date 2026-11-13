"""Project updates retain manual text and enforce personal access to each file."""
import os
import hashlib
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import identity
import project_recordings as recordings
import telegram_receipts
import telemost_jobs
import workflow_store as store


def legacy_block(board_id, body):
    checksum = hashlib.sha256(body.encode()).hexdigest()
    return f"<!-- meeting-bot:project-recordings:v1:{board_id}:{checksum} -->\n{body}<!-- /meeting-bot:project-recordings -->\n"


class ProjectRecordingsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"REVIEW_DB_PATH": str(Path(temporary) / "state.sqlite3")}))
        store.initialize()
        telemost_jobs.initialize()

    def test_reassignment_moves_the_record_and_other_owners_stay_separate(self):
        ident = store.create_material(101, "Запись", "meeting")
        store.update_material(ident, 101, recording_name="fixture.webm")
        with store._connect() as db:
            db.execute("""INSERT INTO telemost_jobs
                (id,user_id,server,actor_uid,board_id,project,room,state,created,material_id)
                VALUES('fixture',101,'https://cloud.example','owner',12,'First','123456789','done',10,?)""", (ident,))
        self.assertEqual([row["id"] for row in recordings.associated("https://cloud.example", 12)], [ident])
        self.assertFalse(recordings.associated("https://cloud.example", 12, owner=202))
        with store._connect() as db:
            db.execute("UPDATE telemost_jobs SET board_id=13 WHERE id='fixture'")
        self.assertFalse(recordings.associated("https://cloud.example", 12))
        self.assertEqual(len(recordings.associated("https://cloud.example", 13)), 1)

    def test_published_voice_record_requires_matching_project_storage(self):
        server = "https://cloud.example"
        material = store.create_material(101, "voice-message.ogg", "voice_card")
        store.update_material(material, 101, recording_name="voice.ogg")
        draft = store.save_draft(101, "Voice", "Reviewed", {"tasks": [{"title": "Task"}]},
                                 source_kind="voice_card", material_id=material)
        with store._connect() as db:
            db.execute("INSERT INTO identities (telegram_id,server,uid,display_name,status,updated_at) VALUES (101,?, 'owner','Owner','active',0)", (server,))
            db.execute("""UPDATE items SET status='done',resource_url=?,payload_json=? WHERE draft_id=?""",
                       (server + "/apps/deck/#/board/31/card/1", '{"board_id":31,"board_name":"Logistics"}', draft))
            db.execute("INSERT INTO meeting_project_folders VALUES (?,31,'Logistics','Logistics',0)", (server,))
        self.assertEqual(recordings.associated(server, 31), [])
        with store._connect() as db:
            db.execute("UPDATE materials SET storage_folder=? WHERE id=?",
                       ("Встречи проектов/Проекты/Logistics/Встречи/2026-11-14", material))
        self.assertEqual([row["id"] for row in recordings.associated(server, 31)], [material])
        self.assertEqual(recordings.associated(server, 32), [])

    def test_updates_one_managed_block_and_preserve_manual_notes(self):
        previous = "## Записи проекта\n\nЗапись первая\n"
        body = "## Записи проекта\n\nЗапись вторая\n"
        text = f"# Проект\n\n{recordings.LEGACY_SEED}\n\nРешения команды\n\n{recordings.LEGACY_INTRO}\n\n"
        original = text + legacy_block(12, previous) + "\nРучное пояснение\n"
        updated = recordings.replace_block(original, 12, body)
        self.assertIn("Ручное пояснение", updated)
        self.assertIn("Решения команды", updated)
        self.assertNotIn("Запись первая", updated)
        self.assertNotIn("<!--", updated)
        self.assertNotIn(recordings.LEGACY_INTRO, updated)
        self.assertEqual(recordings.replace_block(updated, 12, body, body), updated)
        with self.assertRaises(ValueError):
            recordings.replace_block(updated.replace("Запись вторая", "Правка в блоке"), 12, "Новая", body)
        with self.assertRaises(ValueError):
            recordings.replace_block(original.replace("Запись первая", "Правка в блоке"), 12, body)

    def test_uncertain_wiki_write_recovers_from_exact_page_version(self):
        target = {"server": "https://cloud.example", "actor_uid": "owner", "board_id": 12, "page_id": 30}
        old, new = "## Записи проекта\n\nСтарое\n", "## Записи проекта\n\nНовое\n"
        for observed, expected in ((old, old), (new, new), (new + "Изменение\n", None)):
            recordings.save_block(target, old, pending=new, before=recordings._hash(old), after=recordings._hash(new))
            if expected is None:
                with self.assertRaises(ValueError):
                    recordings.stored_block(target, observed)
            else:
                self.assertEqual(recordings.stored_block(target, observed), expected)
                self.assertEqual(recordings.stored_block(target, observed + "Ручная заметка\n"), expected)

    async def test_search_uses_personal_scope_and_only_successful_file_ids(self):
        raw = b'''<d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
        <d:response><d:propstat><d:prop><oc:fileid>1</oc:fileid></d:prop>
        <d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>
        <d:response><d:propstat><d:prop><oc:fileid>2</oc:fileid></d:prop>
        <d:status>HTTP/1.1 403 Forbidden</d:status></d:propstat></d:response>
        <d:response><d:propstat><d:prop><oc:fileid>9</oc:fileid></d:prop>
        <d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>'''
        with patch.object(identity, "credentials", return_value=SimpleNamespace(uid="viewer")), \
             patch.object(recordings.nc, "_request", new=AsyncMock(return_value=(207, raw))) as request:
            self.assertEqual(await recordings.readable_files({"1", "2"}), {"1"})
            self.assertEqual(request.await_args.args[:2], ("SEARCH", "/remote.php/dav/"))
            self.assertIn(b"<d:href>/files/viewer</d:href>", request.await_args.kwargs["data"])

    async def test_board_revocation_prevents_a_recording_list(self):
        with patch.object(recordings, "readable_board", new=AsyncMock(return_value=None)), \
             patch.object(recordings, "file_ids", new=AsyncMock()) as files:
            with identity.acting_as(202), self.assertRaisesRegex(ValueError, "Проект недоступен"):
                await recordings.view(12, lambda _: True)
        files.assert_not_awaited()

    def test_unverified_wiki_audience_gets_no_file_or_telegram_link(self):
        result = recordings.wiki_body([(123, False, "Встреча", [("Запись", "https://cloud.example/private")])],
                                      False, True)
        self.assertNotIn("cloud.example", result)
        self.assertNotIn("t.me", result)
        self.assertIn("Nextcloud", result)

    def test_project_links_use_the_reader_resolved_file_route(self):
        row = {"stamp": 123, "capture_partial": False, "links": {"Запись": "1", "Расшифровка": "2"}}
        with patch.dict(os.environ, {"NEXTCLOUD_PUBLIC_URL": "https://cloud.example"}):
            self.assertEqual(recordings.select_links([row], {"1"}),
                             [(123, False, "", [("Запись", "https://cloud.example/f/1")])])

    async def test_shared_article_removes_managed_links_without_touching_editor_notes(self):
        target = {"user_id": 101, "server": "https://cloud.example", "actor_uid": "owner",
                  "board_id": 12, "collective_id": 2, "page_id": 30}
        collective = {"id": 2, "level": 9}
        old = "# Ручные пояснения\n" + legacy_block(12, "## Записи проекта\n\nhttps://cloud.example/private\n")
        expected = ("# Ручные пояснения\n## Записи проекта\n\n"
                    "Здесь собраны записи встреч и голосовые сообщения, привязанные к этой доске. В каждой строке — дата, название "
                    "и подтверждённые ссылки на исходную запись, исходную расшифровку, проверенную расшифровку "
                    "и протокол. Все файлы остаются в Nextcloud; в Telegram они не копируются.\n\n"
                    "Ссылки пока скрыты: состав участников Wiki и доступ к папке проекта не совпадают "
                    "с подтверждёнными правами участников Deck.\n")
        snapshot = AsyncMock(side_effect=[
            {"text": old, "path": "/wiki", "version": '"etag"'},
            {"text": expected, "path": "/wiki", "version": '"new"'},
        ])
        with patch.object(identity, "credentials", return_value=SimpleNamespace(base=target["server"], uid="owner")), \
             patch.object(identity, "validate_current", new=AsyncMock()), \
             patch.object(recordings.nc, "list_collectives", new=AsyncMock(return_value=[collective])), \
             patch.object(recordings.wiki, "catalogue", new=AsyncMock(return_value=([{"page": {"id": 30}}], []))), \
             patch.object(recordings, "private_section", new=AsyncMock(return_value=False)), \
             patch.object(recordings.nc, "list_board_users", new=AsyncMock(return_value=[{"uid": "owner"}])), \
             patch.object(recordings, "readable_board", new=AsyncMock(return_value={"id": 12})), \
             patch("project_summary.wiki_snapshot", new=snapshot), \
             patch.object(recordings.nc, "_request", new=AsyncMock()) as write:
            await recordings.synchronize(target, lambda: {101})
        self.assertEqual(write.await_args.kwargs["data"].decode(), expected)
        self.assertEqual(write.await_args.kwargs["extra_headers"]["If-Match"], '"etag"')
        self.assertIn("Ручные пояснения", expected)
        self.assertNotIn("cloud.example/private", expected)
        self.assertNotIn("t.me", expected)
        self.assertEqual(recordings.stored_block(target, expected), expected.split("\n", 1)[1])

    async def test_keyboard_is_reset_once_when_the_user_returns(self):
        bot = SimpleNamespace(send_message=AsyncMock())
        event = SimpleNamespace(message=SimpleNamespace(chat=SimpleNamespace(type="private", id=101), text="Ещё"))
        await telegram_receipts.refresh_keyboard(bot, 101, event)
        await telegram_receipts.refresh_keyboard(bot, 101, event)
        self.assertEqual(bot.send_message.await_count, 2)
        remove, add = (call.kwargs["reply_markup"] for call in bot.send_message.await_args_list)
        self.assertTrue(remove.remove_keyboard)
        self.assertEqual([[button.text for button in row] for row in add.keyboard],
                         [["Главное меню"], ["Мои материалы", "Задачи"]])
