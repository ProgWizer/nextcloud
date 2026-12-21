"""Account release/reclaim uses only synthetic SQLite state and transports."""
import asyncio
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher, F, Router
from aiogram.types import CallbackQuery, Chat, Message, Update, User

import identity as auth
import identity_ui
import workflow_store as store
import test_identity as fixture
from test_identity import account
from test_phone_flow import SyntheticSession


class UnlinkTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.IdentityTests.setUp
    preview = fixture.IdentityTests.preview
    connect = fixture.IdentityTests.connect
    async def material(self):
        await self.connect()
        material = store.create_material(101, "synthetic", "meeting")
        store.update_material(material, 101, raw_text="original", checked_text="checked", status="passed")
        draft = store.save_draft(101, "synthetic", "checked", {"tasks": [{"title": "synthetic"}]}, material_id=material)
        return material, draft

    def release(self):
        return auth.unlink(101, auth.binding(101)["revision"])

    async def test_approved_switch_keeps_old_materials_out_of_new_account(self):
        from types import SimpleNamespace
        import admin_login

        material, _ = await self.material()
        message = SimpleNamespace(chat=SimpleNamespace(id=101), answer=AsyncMock())
        with patch.object(auth, "verify_account", new=AsyncMock(return_value=("team", "Team"))), \
             patch("project_wiki.wake"):
            await admin_login.provision("team", "team", "fixture", alias="team", shared=True)
            with store._connect() as db:
                db.execute("INSERT INTO nextcloud_login_requests(token,telegram_id,uid,created) VALUES(?,?,?,?)",
                           ("team-switch", 101, "team", int(time.time())))
            await admin_login.decide(message, "team-switch", True)
        self.assertEqual(auth.binding(101)["uid"], "team")
        self.assertIsNone(store.get_material(material, 101))
        with store._connect() as db:
            self.assertTrue(db.execute("SELECT 1 FROM materials WHERE id=? AND user_id<0", (material,)).fetchone())

    async def test_shared_account_keeps_each_chat_history_separate(self):
        value = {"server": "https://cloud.example", "login": "shared", "password": "test",
                 "managed_uid": "shared", "shared": True}
        with store._connect() as db:
            auth._save_binding(db, 101, "shared", "Shared", value)
            auth._save_binding(db, 202, "shared", "Shared", value)
        material = store.create_material(101, "Private", "meeting")
        self.assertTrue(self.release())
        self.assertIsNone(store.get_material(material, 202))
        self.assertEqual(auth.binding(202)["uid"], "shared")
        with store._connect() as db:
            self.assertTrue(auth._save_binding(db, 101, "shared", "Shared", value))
        self.assertIsNotNone(store.get_material(material, 101))

    async def test_unlink_reclaim_preserves_materials_drafts_history_and_isolation(self):
        material, draft = await self.material()
        import protocol_storage
        protocol_storage.initialize()
        with store._connect() as db:
            db.execute("INSERT INTO report_directions VALUES(?,?,?,?,?)", (101, "https://cloud.example", "person-a", 7, "Team"))
            db.execute("UPDATE materials SET storage_folder=?,recording_name=? WHERE id=?",
                       ("Транскрибатор_тест/Example", "Запись.webm", material))
            db.execute("INSERT INTO meeting_protocol_files VALUES(?,?,?,?,?,'saved',0)",
                       (material, 101, "Транскрибатор_тест/Example", "Протокол.md", "hash"))
        self.assertTrue(self.release())
        self.assertIsNone(auth.binding(101))
        self.assertIsNone(store.get_material(material, 101))
        self.assertIsNone(store.get_material(material, 202))
        auth.initialize()  # Simulate schema initialization after restart.
        await self.connect(101, "person-b")
        self.assertIsNone(store.get_material(material, 101))
        job = await self.preview(202, "person-a")
        self.assertIsNone(store.get_material(material, 202))  # Preview grants nothing.
        with patch.object(auth, "request_json", new=AsyncMock(return_value=account("person-a"))):
            self.assertTrue(await auth.confirm_flow(job["id"], 202))
        saved = store.get_material(material, 202)
        self.assertEqual((saved["raw_text"], saved["checked_text"], saved["draft_id"]), ("original", "checked", draft))
        self.assertEqual((saved["storage_folder"], saved["recording_name"]),
                         ("Транскрибатор_тест/Example", "Запись.webm"))
        self.assertEqual(len(store.list_items(draft, 202)), 1)
        self.assertEqual(store.list_items(draft, 101), [])
        with store._connect() as db:
            self.assertEqual(db.execute("SELECT user_id,folder FROM meeting_protocol_files WHERE material_id=?",
                                        (material,)).fetchone()[:], (202, "Транскрибатор_тест/Example"))
            self.assertEqual(db.execute("SELECT user_id,label FROM report_directions").fetchone()[:], (202, "Team"))
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    async def test_revoked_binding_can_be_fully_unlinked_and_old_buttons_cannot_unlink_new_account(self):
        await self.connect()
        old = auth.binding(101)["revision"]
        self.assertTrue(auth.disconnect(101, old))
        self.assertTrue(self.release())
        await self.connect(101, "person-b")
        self.assertGreater(auth.binding(101)["revision"], old + 1)
        self.assertFalse(auth.unlink(101, old))
        self.assertFalse(auth.unlink(101, old + 1))
        self.assertFalse(auth.disconnect(101, old))
        self.assertEqual(auth.binding(101)["uid"], "person-b")

    async def test_reclaim_requires_same_server_uid_and_verified_new_login(self):
        material, _ = await self.material()
        self.release()
        await self.connect(202, "person-b")
        self.assertIsNone(store.get_material(material, 202))
        auth.unlink(202, auth.binding(202)["revision"])
        with patch.dict("os.environ", {"NEXTCLOUD_PUBLIC_URL": "https://elsewhere.example"}):
            with store._connect() as db:
                from identity_archive import restore
                self.assertFalse(restore(db, 202, "https://elsewhere.example", "person-a"))
        await self.connect(202, "person-a")
        self.assertIsNotNone(store.get_material(material, 202))

    async def test_busy_work_blocks_release_and_database_rolls_back_on_failure(self):
        material, _ = await self.material()
        with store._connect() as db:
            db.execute("UPDATE materials SET generation_state='generating' WHERE id=?", (material,))
        with self.assertRaises(auth.IdentityError):
            self.release()
        self.assertIsNotNone(auth.binding(101))
        with store._connect() as db:
            db.execute("UPDATE materials SET generation_state='done' WHERE id=?", (material,))
        with patch("identity_archive.move", side_effect=RuntimeError("synthetic failure")):
            with self.assertRaises(RuntimeError):
                self.release()
        self.assertIsNotNone(store.get_material(material, 101))
        with store._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM identity_archives").fetchone()[0], 0)

    async def test_live_background_read_blocks_unlink_until_it_finishes(self):
        await self.connect()
        started, finish = asyncio.Event(), asyncio.Event()
        async def reading():
            with auth.acting_as(101):
                started.set()
                await finish.wait()
        task = asyncio.create_task(reading())
        try:
            await started.wait()
            with self.assertRaises(auth.IdentityError):
                self.release()
        finally:
            finish.set()
            await task
        self.assertTrue(self.release())

    async def test_confirmation_tokens_cancelled_and_transport_receipts_never_replay(self):
        material, _ = await self.material()
        approval = store.save_api_approval(101, "synthetic", "checked", "meeting")
        token = store.stage_object_action(101, "edit", {"type": "task", "card_id": 8}, {})
        with store._connect() as db:
            db.execute("""INSERT INTO telegram_receipts(receipt_key,bot_id,user_id,chat_id,payload_json,created_at,updated_at,replay_safe)
                          VALUES('synthetic',999,101,101,'{}',?,?,1)""", (int(time.time()), int(time.time())))
        self.release()
        await self.connect(202, "person-a")
        with store._connect() as db:
            self.assertIsNotNone(db.execute("SELECT consumed_at FROM api_approvals WHERE token=?", (approval,)).fetchone()[0])
            self.assertEqual(db.execute("SELECT phase FROM object_actions WHERE token=?", (token,)).fetchone()[0], "cancelled")
            self.assertEqual(db.execute("SELECT user_id,chat_id,phase,replay_safe FROM telegram_receipts").fetchone()[:],
                             (202, 202, "attention", 0))

    async def test_full_unlink_real_router_confirmation_and_failed_remote_revoke(self):
        material, _ = await self.material()
        dispatcher, router = Dispatcher(), Router()
        dispatcher.update.outer_middleware(identity_ui.IdentityMiddleware())
        router.callback_query.register(identity_ui.callback, F.data.startswith("a:"))
        dispatcher.include_router(router)
        session = SyntheticSession()
        bot = Bot("999:synthetic-test-token", session=session)
        async def send(data, user=101):
            sender = User(id=user, is_bot=False, first_name="Synthetic")
            message = Message(message_id=1, date=datetime.now(timezone.utc), chat=Chat(id=user, type="private"), text="Account")
            await dispatcher.feed_update(bot, Update(update_id=1, callback_query=CallbackQuery(
                id="synthetic", from_user=sender, chat_instance="synthetic", message=message, data=data)))
        await send("a:unlink")
        button = session.calls[-1].reply_markup.inline_keyboard[0][0].callback_data
        self.assertIsNotNone(auth.binding(101))
        await send(button, 202)
        self.assertIsNotNone(auth.binding(101))
        with patch.object(auth, "revoke", new=AsyncMock(side_effect=auth.IdentityError("HTTP 401"))):
            await send(button)
        self.assertIsNone(auth.binding(101))
        self.assertIn("полностью отвязан", session.calls[-1].text)
        self.assertIn("не подтверждён", session.calls[-1].text)
        await self.connect(202, "person-a")
        self.assertIsNotNone(store.get_material(material, 202))

    async def test_conference_adapter_jobs_prevent_unlink_until_finished(self):
        await self.connect()
        with store._connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS telemost_jobs(id TEXT PRIMARY KEY,user_id INTEGER,state TEXT)")
            db.execute("INSERT INTO telemost_jobs(id,user_id,state) VALUES('synthetic',101,'submitted')")
        with self.assertRaises(auth.IdentityError):
            self.release()
        self.assertIsNotNone(auth.binding(101))
        with store._connect() as db:
            db.execute("UPDATE telemost_jobs SET state='failed' WHERE id='synthetic'")
        self.assertTrue(self.release())

    async def test_queued_media_requires_manual_resume_and_uses_new_chat(self):
        await self.connect()
        material = store.create_material(101, "synthetic", "meeting")
        with store._connect() as db:
            db.execute("""INSERT INTO media_jobs(material_id,user_id,submission_key,chat_id,status_message_id,
                file_id,original_filename,stamp,recording_target,created_at,updated_at)
                VALUES(?,101,'synthetic',101,99,'synthetic','synthetic.mp3','synthetic','synthetic',?,?)""",
                (material,int(time.time()),int(time.time())))
        self.release()
        await self.connect(202, "person-a")
        with store._connect() as db:
            row = db.execute("SELECT user_id,chat_id,status_message_id,state FROM media_jobs").fetchone()
            self.assertEqual(tuple(row), (202,202,None,"failed"))
        import media_jobs
        self.assertIsNone(media_jobs.claim_next({202}))
        self.assertTrue(media_jobs.retry(material,202))
        row=media_jobs.claim_next({202})
        self.assertEqual((row["user_id"],row["chat_id"]),(202,202))
