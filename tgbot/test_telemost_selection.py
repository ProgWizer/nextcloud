"""Approved link-to-record flow: durable starts, inbox, per-call management."""
import os
from types import SimpleNamespace
from pathlib import Path
import time
import unittest
from unittest.mock import AsyncMock, patch
from aiogram import F, Router
from aiogram.filters import Command
import bot as backend
from intake import register
import telemost_jobs as jobs
import telemost_ui as ui
from telemost_bridge import write_json,RECORDING
from test_conference_ui import ConferenceUIFixture
import workflow_store as store

URL="https://telemost.yandex.ru/j/12345678901234"


class TelemostSelectionTests(ConferenceUIFixture,unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.spool=Path(self.folder.name)/"spool";self.spool.mkdir()
        self.enterContext(patch.dict(os.environ,{"TELEMOST_SPOOL":str(self.spool)}))
        write_json(self.spool/"worker-status.json",{"capacity":6,"updated_at":int(time.time())})
        jobs.initialize()
        self.routes.message.register(ui.entry,Command("telemost"))
        self.routes.message.register(ui.active_entry,Command("meetings"))
        self.routes.message.register(ui.active_entry,F.text==ui.ACTIVE)
        self.routes.message.register(ui.selection_message,F.text|F.caption)
        self.routes.callback_query.register(ui.callback,F.data.startswith("tm:"))
        fallback=Router();register(fallback,backend);self.dispatcher.include_router(fallback)
        self.boards.return_value=[{"id":22,"title":"qwe"},{"id":23,"title":"Другой проект"}]

    def rows(self):
        with store._connect() as db:return [dict(row) for row in db.execute("SELECT * FROM telemost_jobs ORDER BY created,rowid")]

    async def finish(self,row,partial=False):
        run=self.spool/row["id"];payload=b"synthetic-ready-file"
        (run/RECORDING).write_bytes(payload)
        write_json(run/"status.json",{"phase":"ready","size":len(payload),"partial":partial,"reason":"interrupted" if partial else "user_stop"})
        await jobs.process(await jobs.get_run(101,row["id"]),self.spool,{101})
        return await jobs.get_run(101,row["id"])

    async def test_link_immediately_starts_without_project_or_confirmation_and_does_not_make_task(self):
        await self.send(text="Наш созвон: "+URL)
        row=self.rows()[0]
        self.assertEqual((row["board_id"],row["project"],row["auto"]),(0,"Входящие",1))
        self.assertTrue((self.spool/row["id"]/"request.json").is_file())
        self.assertEqual(len(store.recent_materials(101)),1)
        self.assertEqual(store.recent_materials(101)[0]["kind"],"meeting")
        self.assertIn("Подключаюсь",self.session.calls[-1].text)
        self.button("tm:stop:")
        self.boards.assert_awaited_once()

    async def test_title_selects_one_accessible_project(self):
        await self.send(text="QWE — план встречи\n"+URL)
        row = self.rows()[0]
        self.assertEqual((row["board_id"], row["project"]), (22, "qwe"))
        self.assertIn("QWE — план встречи", store.get_material(row["material_id"],101)["source_name"])

    async def test_ambiguous_title_starts_recording_in_inbox(self):
        await self.send(text="QWE и Другой проект\n"+URL)
        self.assertEqual(self.rows()[0]["board_id"], 0)

    async def test_duplicate_link_opens_same_active_capture(self):
        await self.send(text=URL)
        await self.send(text=URL+"?utm_source=test")
        self.assertEqual(len(self.rows()),1)
        self.assertEqual(len(store.recent_materials(101)),1)

    async def test_status_worker_and_intake_share_one_card(self):
        row, _ = await jobs.auto_start(101, URL)
        worker = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=123)))
        message = SimpleNamespace(answer=AsyncMock())
        await ui.update_cards(worker, {101})
        await ui.send_card(message, 101, row)
        worker.send_message.assert_awaited_once()
        message.answer.assert_not_awaited()

    async def test_completed_receipt_replay_does_not_start_another_call(self):
        row,_=await jobs.auto_start(101,URL,receipt_key="synthetic-receipt")
        await self.finish(row)
        same,created=await jobs.auto_start(101,URL,receipt_key="synthetic-receipt")
        self.assertFalse(created)
        self.assertEqual(same["id"],row["id"])
        self.assertEqual(len(self.rows()),1)

    async def test_project_is_chosen_after_capture_and_material_is_not_duplicated(self):
        await self.send(text=URL)
        row=self.rows()[0];material=row["material_id"]
        row=await self.finish(row)
        await self.send(button="tm:assign:"+row["id"]+":0")
        await self.send(button="tm:set_project:"+row["id"]+":22")
        row=await jobs.get_run(101,row["id"])
        self.assertEqual((row["project"],row["board_id"],row["material_id"]),("qwe",22,material))
        self.assertEqual(len(store.recent_materials(101)),1)
        self.assertEqual(store.get_material(material,101)["source_name"],"Телемост · qwe")

    async def test_six_parallel_calls_capacity_rejection_and_selective_stop(self):
        for i in range(6):
            await self.send(text="https://telemost.yandex.ru/j/"+str(12345678000000+i))
        rows=self.rows();self.assertEqual(len(rows),6)
        await self.send(text="https://telemost.yandex.ru/j/99999999999999")
        self.assertIn("заняты",self.session.calls[-1].text)
        self.assertEqual(len(self.rows()),6)
        await self.send(button="tm:stop:"+rows[2]["id"])
        self.assertTrue((self.spool/rows[2]["id"]/"stop.json").is_file())
        self.assertTrue(all(not (self.spool/row["id"]/"stop.json").exists() for i,row in enumerate(rows) if i!=2))
        await self.send(text="/meetings")
        self.assertIn("Активные встречи",self.session.calls[-1].text)

    async def test_other_user_account_and_revoked_project_cannot_reassign_or_stop(self):
        await self.send(text=URL)
        row=self.rows()[0]
        await self.send(button="tm:stop:"+row["id"],user_id=202)
        self.assertFalse((self.spool/row["id"]/"stop.json").exists())
        await self.finish(row)
        self.boards.return_value=[]
        await self.send(button="tm:set_project:"+row["id"]+":22")
        self.assertIn("Нет доступа",self.session.calls[-1].text)
        self.credential.uid="bob"
        with self.assertRaises(ValueError):await jobs.get_run(101,row["id"])

    async def test_partial_flag_survives_enqueue_and_is_visible_in_materials(self):
        await self.send(text=URL)
        row=await self.finish(self.rows()[0],partial=True)
        material=store.get_material(row["material_id"],101)
        self.assertTrue(material["capture_partial"])
        self.assertIn("Неполная запись",__import__("material_ui").material_text(material))
        self.assertIn("Неполная запись",ui.card_text(row))

    async def test_missing_recorder_reports_failure_without_creating_material(self):
        (self.spool/"worker-status.json").unlink()
        await self.send(text=URL)
        self.assertIn("временно недоступен",self.session.calls[-1].text)
        self.assertEqual(store.recent_materials(101),[])

    async def test_waiting_for_link_and_invalid_input_do_not_become_cards(self):
        await self.send(text="/telemost")
        await self.send(text="22")
        self.assertIn("ссылку",self.session.calls[-1].text)
        self.assertEqual(store.recent_materials(101),[])
        await self.send(text="https://telemost.yandex.ru/j/bad")
        self.assertIn("Нужна ссылка",self.session.calls[-1].text)
        self.assertEqual(store.recent_materials(101),[])

    async def test_link_overrides_previous_input_without_losing_saved_drafts(self):
        draft=store.save_draft(101,"synthetic","synthetic",{"tasks":[{"title":"Keep me"}]})
        store.set_input_mode(101,"event")
        await self.send(text=URL)
        self.assertEqual(len(self.rows()),1)
        self.assertEqual(len(store.list_items(draft,101)),1)
        self.assertIsNone(store.get_input_mode(101))
