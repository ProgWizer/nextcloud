"""The confirmed Telegram command routes a finalized file to the existing media queue."""
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from aiogram import F
from aiogram.filters import Command

import media_jobs
from telemost_bridge import RECORDING, read_json, write_json
import telemost_jobs
import telemost_ui
from test_conference_ui import ConferenceUIFixture
import workflow_store as store


class TelemostTests(ConferenceUIFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.spool = Path(self.folder.name) / "spool"
        self.spool.mkdir()
        env = patch.dict(os.environ, {"TELEMOST_SPOOL": str(self.spool)})
        env.start()
        self.addCleanup(env.stop)
        telemost_jobs.initialize()
        self.routes.message.register(telemost_ui.entry, Command("telemost"))
        self.routes.callback_query.register(telemost_ui.callback, F.data.startswith("tm:"))

    async def submit(self):
        await self.send(text="/telemost https://telemost.yandex.ru/j/12345678901234 3")
        token = self.button("o:confirm:")
        await self.send(button=token, user_id=202)
        self.assertEqual(list(self.spool.iterdir()), [])
        await self.send(button=token)
        run = self.button("tm:status:").split(":")[-1]
        await self.send(button=token)
        row = await telemost_jobs.get_run(101, run)
        await telemost_jobs.process(row, self.spool, {101})
        return await telemost_jobs.get_run(101, run)

    async def test_finalized_file_is_enqueued_once_and_source_checks_project(self):
        row = await self.submit()
        run = self.spool / row["id"]
        request = read_json(run / "request.json")
        self.assertEqual(request["url"], "https://telemost.yandex.ru/j/12345678901234")
        self.assertEqual((row["board_id"], row["actor_uid"]), (3, "alice"))
        payload = b"test-worker-artifact"
        (run / RECORDING).write_bytes(payload)
        write_json(run / "status.json", {"phase": "ready", "size": len(payload)})
        job = await telemost_jobs.process(row, self.spool, {101})
        self.assertEqual(job["file_id"], telemost_jobs.SOURCE)
        self.assertEqual(media_jobs.get(job["material_id"], 101)["state"], "queued")
        self.assertIsNone(await telemost_jobs.process(row, self.spool, {101}))
        with store._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM media_jobs").fetchone()[0], 1)
        source = await telemost_jobs.source(job)
        destination = Path(self.folder.name) / "received.webm"
        telemost_jobs.copy_recording(source, destination, job["file_size"])
        self.assertEqual(destination.read_bytes(), payload)
        self.boards.return_value = []
        with self.assertRaisesRegex(ValueError, "Нет доступа"):
            await telemost_jobs.source(job)

    async def test_stop_request_is_owner_scoped_and_a_worker_failure_does_not_enqueue(self):
        row = await self.submit()
        run = self.spool / row["id"]
        await self.send(button="tm:stop:" + row["id"], user_id=202)
        self.assertFalse((run / "stop.json").exists())
        await self.send(button="tm:stop:" + row["id"])
        self.assertTrue((run / "stop.json").is_file())
        write_json(run / "status.json", {"phase": "failed", "reason": "cancelled"})
        self.assertIsNone(await telemost_jobs.process(row, self.spool, {101}))
        self.assertEqual((await telemost_jobs.get_run(101, row["id"]))["state"], "failed")
        self.assertEqual(store.recent_materials(101), [])

    async def test_recording_confirmation_requires_private_chat(self):
        await self.send(text="/telemost https://telemost.yandex.ru/j/12345678901234 3")
        token = self.button("o:confirm:")
        await self.send(button=token, private=False)
        with store._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM telemost_jobs").fetchone()[0], 0)
