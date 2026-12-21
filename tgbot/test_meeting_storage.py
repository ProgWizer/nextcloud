"""Regression checks for durable project routing and offline BookStack staging."""

import os
import asyncio
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bookstack_staging
import meeting_storage
import nextcloud_objects as nc
import project_file_access
import workflow_store as store


class MeetingStorageTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.environment = patch.dict(os.environ, {'REVIEW_DB_PATH': str(Path(self.temporary.name) / 'state.sqlite3')})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        store.initialize()

    def test_inbox_location_is_reserved_once(self):
        material_id = store.create_material(7, 'test.webm', 'meeting')
        first = meeting_storage.reserve(material_id, 7)
        self.assertEqual(first, meeting_storage.folder(material_id))
        self.assertNotIn(material_id, first)
        self.assertTrue(first.endswith(' — test'))
        with store._connect() as db:
            db.execute('UPDATE materials SET recording_name=? WHERE id=?', ('recording.webm', material_id))
        self.assertEqual(meeting_storage.reserve(material_id, 7), first)

    def test_legacy_material_is_not_moved_implicitly(self):
        material_id = store.create_material(7, 'old.webm', 'meeting')
        with store._connect() as db:
            db.execute('UPDATE materials SET recording_name=? WHERE id=?', ('old.webm', material_id))
        self.assertEqual(meeting_storage.reserve(material_id, 7), '')

    def test_folders_use_minutes_and_keep_only_meaningful_titles(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        moment = datetime(2026, 11, 17, 3, 36, 12, tzinfo=ZoneInfo("Europe/Moscow")).timestamp()
        for source, expected in (
            ("Запись.webm", "03-36 — Видеофайл"),
            ("voice-message.ogg", "03-36 — Голосовое сообщение"),
            ("Телемост · Без названия", "03-36 — Телемост"),
            ("Телемост · Логистика 2.0", "03-36 — Телемост — Логистика 2.0"),
        ):
            ident = store.create_material(7, source, "meeting")
            with store._connect() as db:
                db.execute("UPDATE materials SET created_at=? WHERE id=?", (int(moment), ident))
            self.assertEqual(meeting_storage._meeting_folder_base(ident), "2026-11-17 " + expected)

        date, folder = meeting_storage.recording_folder_name("2026-11-17 03-36 — Телемост — Логистика")
        self.assertEqual((date, folder), ("17-11-2026", "Телемост — Логистика — 03 ч 36 мин"))
        self.assertEqual(meeting_storage.new_recording_folder_name(
            "2026-11-19 11-00 — Телемост — Еженедельное обсуждение продукта"),
            ("19-11-2026", "Еженедельное обсуждение продукта — 11:00"))

    def test_recording_uses_department_folder_only_with_confirmed_access(self):
        material_id = store.create_material(7, "Телемост · Логистика", "meeting")
        root = "/remote.php/dav/files/meeting_bot/" + meeting_storage.RECORDINGS_ROOT
        response = f"""<d:multistatus xmlns:d="DAV:"><d:response><d:href>{root}/Логистика/</d:href>
        <d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop></d:propstat>
        </d:response></d:multistatus>""".encode()
        with patch("identity.credentials", side_effect=[
            SimpleNamespace(uid="alice"), SimpleNamespace(uid="meeting_bot", base="https://nc.example"),
        ]), patch("identity.service_scope", return_value=nullcontext()), \
             patch("bitrix_access.verify_private_root", new=AsyncMock()), \
             patch.object(nc, "_request", new=AsyncMock(return_value=(207, response))), \
             patch.object(project_file_access, "shared_with", new=AsyncMock(return_value=True)):
            folder = asyncio.run(meeting_storage.reserve_recording(material_id, 7))
        self.assertIn("/Логистика/", folder)
        self.assertEqual(meeting_storage.artifact_folder(folder, "Запись.webm"), folder + "/Записи")
        self.assertEqual(meeting_storage.artifact_folder(folder, "Проверенная расшифровка.md"), folder + "/Расшифровки")
        self.assertEqual(meeting_storage.artifact_folder(folder, "Краткие итоги.md"), folder + "/Протоколы")

    def test_bitrix_routes_to_confirmed_board_for_both_description_and_title(self):
        server = "https://nc.example"
        root = "/remote.php/dav/files/meeting_bot/" + meeting_storage.RECORDINGS_ROOT
        response = f"""<d:multistatus xmlns:d="DAV:"><d:response><d:href>{root}/Логистика/</d:href>
        <d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop></d:propstat>
        </d:response></d:multistatus>""".encode()
        for hint, title, board_id, access, department in (
            ("логистика", "Планёрка", 31, True, "Логистика"),
            ("", "Логистика — планёрка", 31, True, "Логистика"),
            ("", "Логистика — планёрка", 0, True, "Входящие"),
            ("логистика", "Планёрка", 31, False, "Входящие"),
        ):
            with self.subTest(hint=hint, board_id=board_id, access=access):
                ident = store.create_material(7, f"Телемост · {title}", "meeting")
                with patch("identity.credentials", side_effect=[
                    SimpleNamespace(uid="alice", base=server), SimpleNamespace(uid="meeting_bot", base=server),
                ]), patch("identity.service_scope", return_value=nullcontext()), \
                     patch("bitrix_access.verify_private_root", new=AsyncMock()), \
                     patch.object(nc, "_request", new=AsyncMock(return_value=(207, response))), \
                     patch.object(project_file_access, "shared_with", new=AsyncMock(return_value=access)), \
                     patch.object(meeting_storage, "bitrix_event_project", return_value=hint), \
                     patch.object(meeting_storage, "project_details_for", return_value={
                         "board_id": board_id, "project_name": "Логистика", "server": server}):
                    folder = asyncio.run(meeting_storage.reserve_recording(ident, 7))
                self.assertEqual(meeting_storage.recording_department(folder), department)

    def test_inbox_display_names_keep_distinct_owners(self):
        server = "https://nc.example"
        alice = {"server": server, "uid": "alice", "display_name": "Олеся"}
        bob = alice | {"uid": "bob"}
        self.assertEqual(meeting_storage.inbox_owner_name(alice), "Олеся")
        self.assertEqual(meeting_storage.inbox_owner_name(bob), "Олеся (2)")
        self.assertTrue(meeting_storage.owns_inbox_name(server, "alice", "Олеся"))
        self.assertFalse(meeting_storage.owns_inbox_name(server, "bob", "Олеся"))
        self.assertEqual(meeting_storage.inbox_owner_name(alice | {"display_name": "Новое имя"}), "Олеся")

    def test_book_destination_requires_explicit_mapping(self):
        material_id = store.create_material(7, 'test.webm', 'meeting')
        bookstack_staging.stage(material_id, 'https://nextcloud.example', 12)
        with store._connect() as db:
            row = db.execute('SELECT state,book_id FROM bookstack_meetings WHERE material_id=?', (material_id,)).fetchone()
        self.assertEqual((row['state'], row['book_id']), ('awaiting_destination', None))
        bookstack_staging.set_project_book('https://nextcloud.example', 12, 34)
        bookstack_staging.stage(material_id, 'https://nextcloud.example', 12)
        with store._connect() as db:
            row = db.execute('SELECT state,book_id FROM bookstack_meetings WHERE material_id=?', (material_id,)).fetchone()
        self.assertEqual((row['state'], row['book_id']), ('ready', 34))
        self.assertTrue(bookstack_staging.set_meeting_book(material_id, 56))
        bookstack_staging.stage(material_id, 'https://nextcloud.example', 13)
        with store._connect() as db:
            row = db.execute('SELECT state,book_id,manual FROM bookstack_meetings WHERE material_id=?',
                             (material_id,)).fetchone()
        self.assertEqual((row['state'], row['book_id'], row['manual']), ('ready', 56, 1))

    def test_project_share_reconciles_removed_deck_member(self):
        shares = []
        members = [{'uid': 'alice'}, {'uid': 'bob'}]

        async def request_json(method, path, **kwargs):
            if method == 'GET':
                return list(shares)
            self.assertEqual(method, 'POST')
            user = kwargs['json_data']['shareWith']
            share = {'id': len(shares) + 1, 'path': '/Projects/12',
                     'share_type': 0, 'share_with': user, 'permissions': 1}
            shares.append(share)
            return share

        async def delete_share(method, path, **kwargs):
            self.assertEqual(method, 'DELETE')
            share_id = int(path.split('/')[-1].split('?')[0])
            shares[:] = [share for share in shares if share['id'] != share_id]
            return 204, b''

        async def scenario():
            with patch.dict(os.environ, {'NEXTCLOUD_USER': 'meeting_bot'}), \
                 patch('identity.acting_as', return_value=nullcontext()), \
                 patch('identity.service_scope', return_value=nullcontext()), \
                 patch('identity.credentials', return_value=SimpleNamespace(base='https://nc.example', uid='alice')), \
                 patch('nextcloud_objects.list_boards', new=AsyncMock(return_value=[{'id': 12}])), \
                 patch('nextcloud_objects.list_board_users', new=AsyncMock(side_effect=lambda board_id: list(members))), \
                 patch('nextcloud_objects._json', side_effect=request_json), \
                 patch('nextcloud_objects._request', side_effect=delete_share):
                await project_file_access.sync('https://nc.example', 12, 'Projects/12', 7)
                self.assertEqual({share['share_with'] for share in shares}, {'alice', 'bob'})
                members[:] = [{'uid': 'alice'}]
                await project_file_access.sync('https://nc.example', 12, 'Projects/12', 7)
                self.assertEqual({share['share_with'] for share in shares}, {'alice'})

        asyncio.run(scenario())

    def test_late_project_choice_moves_one_meeting_folder(self):
        material_id = store.create_material(7, 'test.webm', 'meeting')
        source = meeting_storage.reserve(material_id, 7)
        with store._connect() as db:
            db.execute("""CREATE TABLE telemost_jobs(
                material_id TEXT, board_id INTEGER, project TEXT, server TEXT, created INTEGER)""")
            db.execute("INSERT INTO telemost_jobs VALUES(?,?,?,?,?)",
                       (material_id, 12, 'Логистика', 'https://nc.example', 1794750974))
        with store._connect() as db:
            db.execute('UPDATE materials SET recording_name=? WHERE id=?', ('recording.webm', material_id))
        paths = {source}
        operations = []

        async def webdav(method, path, **kwargs):
            operations.append(method)
            if method == 'PROPFIND':
                return (207 if any(path.endswith('/' + nc._safe_path(value)) for value in paths) else 404, b'')
            if method == 'MOVE':
                paths.remove(source)
                paths.add(meeting_storage.folder(material_id, 12, 'Логистика'))
            return 201, b''

        async def scenario():
            with patch.dict(os.environ, {'NEXTCLOUD_USER': 'meeting_bot'}), \
                 patch('identity.service_scope', return_value=nullcontext()), \
                 patch('identity.credentials', return_value=SimpleNamespace(base='https://nc.example', uid='alice')), \
                 patch('project_file_access._shares', new=AsyncMock(return_value={})), \
                 patch('nextcloud_objects._request', side_effect=webdav):
                self.assertTrue(await meeting_storage.relocate(material_id, 7, 12))
                self.assertIn('MOVE', operations)

        asyncio.run(scenario())
        self.assertEqual(store.get_material(material_id, 7)['storage_folder'],
                         meeting_storage.folder(material_id, 12, 'Логистика'))
        self.assertNotEqual(source, meeting_storage.folder(material_id, 12, 'Логистика'))
        self.assertNotIn(material_id, meeting_storage.folder(material_id, 12, 'Логистика'))
