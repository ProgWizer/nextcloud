"""Verify the signed Zoom path from the real Telegram router to the durable queue."""

import asyncio
import base64
import json
import os
from pathlib import Path
import time
import unittest
from unittest.mock import patch
import wave

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from aiogram import F
from aiogram.filters import Command

from telemost_bridge import read_json
from test_conference_ui import ConferenceUIFixture
import workflow_store as store
import zoom_jobs
import zoom_rtms
import zoom_ui
import zoom_worker

MEETING = "12345678901"
SECRET = b"fixture-webhook-secret"
APP_SECRET = b"fixture-app-secret"
IDENTIFIERS = {"meeting_uuid": "meeting+123==", "rtms_stream_id": "stream-fixture"}
SAMPLES = b"\x12\x34" * 320


class ZoomTests(ConferenceUIFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.spool = Path(self.folder.name) / "zoom"
        self.spool.mkdir()
        env = patch.dict(os.environ, {"ZOOM_SPOOL": str(self.spool), "ZOOM_OPERATORS": '{"101":"zoom-alice"}'})
        env.start()
        self.addCleanup(env.stop)
        zoom_jobs.initialize()
        self.routes.message.register(zoom_ui.entry, Command("zoom"))
        self.routes.callback_query.register(zoom_ui.callback, F.data.startswith("zr:"))
        self.receiver = zoom_worker.Receiver(self.spool, "test-account", "test-app", APP_SECRET, SECRET)
        self.ready = asyncio.Event()
        self.sent = asyncio.Event()
        self.handshakes = []
        self.packets = [SAMPLES, SAMPLES]
        mock = web.Application()
        mock.router.add_get("/signal", self.signal)
        mock.router.add_get("/audio", self.audio)
        self.zoom = await self.http_client(mock)
        self.webhooks = await self.http_client(self.receiver.app())
        self.urls = {part: str(self.zoom.make_url("/" + part).with_scheme("ws")) for part in ("signal", "audio")}
        for module in (zoom_worker, zoom_rtms):
            p = patch.object(module, "websocket_url", side_effect=self.fixture_socket)
            p.start()
            self.addCleanup(p.stop)

    def fixture_socket(self, url):
        if url not in self.urls.values():
            raise zoom_rtms.StreamError("endpoint")
        return url

    async def http_client(self, app):
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def signal(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        msg = await ws.receive_json()
        self.assertEqual(msg["msg_type"], 1)
        self.assertEqual(msg["meeting_uuid"], IDENTIFIERS["meeting_uuid"])
        self.assertEqual(msg["signature"], zoom_rtms.socket_signature(
            "test-app", APP_SECRET, IDENTIFIERS["meeting_uuid"], IDENTIFIERS["rtms_stream_id"]))
        self.handshakes.append("signal")
        await ws.send_json({"msg_type": 12, "timestamp": 12345})
        self.assertEqual(await ws.receive_json(), {"msg_type": 13, "timestamp": 12345})
        await ws.send_json({"msg_type": 2, "status_code": 0,
                            "media_server": {"server_urls": {"audio": self.urls["audio"]}}})
        self.assertEqual(await ws.receive_json(), {"msg_type": 7, "rtms_stream_id": IDENTIFIERS["rtms_stream_id"]})
        self.ready.set()
        async for _ in ws:
            pass
        return ws

    async def audio(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        msg = await ws.receive_json()
        self.assertEqual(msg["msg_type"], 3)
        self.assertEqual(msg["media_type"], 1)
        self.assertEqual(msg["media_params"]["audio"], dict(zoom_rtms.AUDIO_FORMAT, send_rate=20))
        self.handshakes.append("audio")
        await ws.send_json({"msg_type": 4, "status_code": 0,
                            "media_params": {"audio": zoom_rtms.AUDIO_FORMAT}})
        await self.ready.wait()
        for idx, samples in enumerate(self.packets):
            await ws.send_json({"msg_type": 14, "content": {"user_id": 0, "timestamp": 1000 + 40 * idx,
                                "data": base64.b64encode(samples).decode()}})
        await ws.send_json({"msg_type": 12, "timestamp": 19})
        self.assertEqual(await ws.receive_json(), {"msg_type": 13, "timestamp": 19})
        self.sent.set()
        async for _ in ws:
            pass
        return ws

    async def event(self, name, payload, *, key=SECRET, timestamp=None):
        ts = str(int(time.time()) if timestamp is None else timestamp)
        body = json.dumps({"event": name, "event_ts": int(time.time() * 1000), "payload": payload}).encode()
        return await self.webhooks.post("/zoom/rtms", data=body, headers={
            "x-zm-request-timestamp": ts, "x-zm-signature": zoom_rtms.webhook_signature(key, ts, body),
        })

    async def deliver_started(self, **changes):
        payload = dict(IDENTIFIERS, account_id="test-account", operator_id="zoom-alice", meeting_id=int(MEETING),
                       server_urls=self.urls["signal"])
        return await self.event("meeting.rtms_started", payload | changes)

    async def request_capture(self):
        await self.send(text=f"/zoom https://zoom.us/j/{MEETING}?pwd=never-persist 3")
        token = self.button("o:confirm:")
        await self.send(button=token, user_id=202)
        self.assertEqual(list(self.receiver.runs()), [])
        await self.send(button=token)
        run = self.button("zr:status:").split(":")[-1]
        await self.send(button=token)
        row, path = await zoom_jobs.own_run(101, run)
        self.assertEqual((row["board_id"], row["actor_uid"]), (3, "alice"))
        self.assertNotIn("never-persist", (path / "request.json").read_text())
        return row, path

    async def test_confirmed_stream_is_captured_and_enqueued_once(self):
        row, run = await self.request_capture()
        self.assertEqual((await self.deliver_started(operator_id="someone-else")).status, 200)
        self.assertEqual((await self.deliver_started(account_id="someone-else")).status, 200)
        self.assertIsNone(self.receiver.active)
        self.assertEqual((await self.deliver_started()).status, 200)
        task = self.receiver.active.task
        self.assertEqual((await self.deliver_started()).status, 200)
        await asyncio.wait_for(self.sent.wait(), 5)
        self.assertEqual((await self.event("meeting.rtms_stopped", dict(IDENTIFIERS, stop_reason=6))).status, 200)
        await asyncio.wait_for(task, 6)
        self.assertEqual(self.handshakes, ["signal", "audio"])
        self.assertEqual(zoom_jobs.read_status(run)["phase"], "ready")
        with wave.open(str(run / zoom_worker.RECORDING), "rb") as audio:
            self.assertEqual(audio.getframerate(), 16000)
            self.assertEqual(audio.readframes(audio.getnframes()), SAMPLES + b"\0" * 640 + SAMPLES)
        job = await zoom_jobs.process(row, self.spool, {101})
        self.assertEqual(job["file_id"], zoom_jobs.SOURCE)
        self.assertIsNone(await zoom_jobs.process(row, self.spool, {101}))
        self.assertEqual((await self.deliver_started()).status, 200)
        self.assertIsNone(self.receiver.active)
        with store._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM media_jobs").fetchone()[0], 1)
        artifact = await zoom_jobs.source(job)
        target = Path(self.folder.name) / "copied.wav"
        zoom_jobs.copy_recording(artifact, target, job["file_size"])
        self.assertEqual(target.read_bytes(), (run / zoom_worker.RECORDING).read_bytes())
        self.boards.return_value = []
        with self.assertRaisesRegex(ValueError, "Нет доступа"):
            await zoom_jobs.source(job)

    async def test_revocation_discards_partial_recording(self):
        row, run = await self.request_capture()
        self.assertEqual((await self.deliver_started()).status, 200)
        task = self.receiver.active.task
        await asyncio.wait_for(self.sent.wait(), 5)
        self.assertEqual((await self.event("meeting.rtms_stopped", dict(IDENTIFIERS, stop_reason=8))).status, 200)
        await asyncio.wait_for(task, 5)
        self.assertEqual(zoom_jobs.read_status(run), {"phase": "failed", "reason": "revoked"})
        self.assertFalse((run / zoom_worker.RECORDING).exists())
        self.assertFalse((run / "recording.part").exists())
        self.assertIsNone(await zoom_jobs.process(row, self.spool, {101}))
        self.assertEqual(store.recent_materials(101), [])

    async def test_silence_is_rejected(self):
        _, run = await self.request_capture()
        self.packets = [b"\0" * 640]
        await self.deliver_started()
        task = self.receiver.active.task
        await asyncio.wait_for(self.sent.wait(), 5)
        await self.event("meeting.rtms_stopped", dict(IDENTIFIERS, stop_reason=6))
        await asyncio.wait_for(task, 5)
        self.assertEqual(zoom_jobs.read_status(run), {"phase": "failed", "reason": "no_audio"})

    async def test_signed_interruption_discards_partial_audio(self):
        _, run = await self.request_capture()
        await self.deliver_started()
        task = self.receiver.active.task
        await asyncio.wait_for(self.sent.wait(), 5)
        await self.event("meeting.rtms_interrupted", IDENTIFIERS)
        await asyncio.wait_for(task, 5)
        self.assertEqual(zoom_jobs.read_status(run), {"phase": "failed", "reason": "interrupted"})
        self.assertFalse((run / zoom_worker.RECORDING).exists())

    async def test_signed_early_stop_prevents_late_start(self):
        await self.request_capture()
        self.assertEqual((await self.event("meeting.rtms_stopped", dict(IDENTIFIERS, stop_reason=6))).status, 200)
        self.assertEqual((await self.deliver_started()).status, 200)
        self.assertIsNone(self.receiver.active)
        self.assertFalse(self.handshakes)

    async def test_signature_freshness_and_challenge(self):
        name = "endpoint.url_validation"
        payload = {"plainToken": "challenge"}
        self.assertEqual((await self.event(name, payload, key=b"wrong")).status, 401)
        self.assertEqual((await self.event(name, payload, timestamp=int(time.time() - 301))).status, 401)
        response = await self.event(name, payload)
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["plainToken"], "challenge")

    async def test_surface_serves_only_static_controls(self):
        home = await self.webhooks.get("/zoom/app")
        self.assertEqual(home.status, 200)
        self.assertIn("frame-ancestors", home.headers["Content-Security-Policy"])
        self.assertIn("https://appssdk.zoom.us/sdk.js", await home.text())
        script = await self.webhooks.get("/zoom/app.js")
        self.assertEqual(script.status, 200)
        self.assertIn("startRTMS", await script.text())

    async def test_confirmation_and_cancellation_are_private(self):
        await self.send(text=f"/zoom https://zoom.us/j/{MEETING} 3")
        token = self.button("o:confirm:")
        await self.send(button=token, private=False)
        self.assertEqual(list(self.receiver.runs()), [])
        row, run = await self.request_capture()
        await self.send(button="zr:cancel:" + row["id"], user_id=202)
        self.assertFalse((run / "cancel.json").exists())
        await self.send(button="zr:cancel:" + row["id"])
        self.assertTrue((run / "cancel.json").exists())
        self.assertEqual(read_json(run / "cancel.json"), {})
        self.assertEqual((await self.deliver_started()).status, 200)
        self.assertIsNone(self.receiver.active)

    async def test_recovery_releases_an_interrupted_confirmation(self):
        await self.send(text=f"/zoom https://zoom.us/j/{MEETING} 3")
        token = self.button("o:confirm:").split(":")[-1]
        self.assertIsNotNone(store.claim_object_action(token, 101))
        store.recover_interrupted_materials()
        zoom_jobs.initialize()
        await self.request_capture()


class URLTests(unittest.TestCase):
    def test_endpoints_use_only_zoom_wss(self):
        url = "wss://rtms.example.zoom.us/path"
        self.assertEqual(zoom_rtms.websocket_url(url), url)
        for bad in ("ws://rtms.zoom.us", "wss://127.0.0.1", "wss://rtms.zoom.us.evil.test",
                    "wss://rtms.zoom.us:444", "wss://user@rtms.zoom.us", "wss://rtms.zoom.us/#fragment"):
            with self.subTest(bad=bad), self.assertRaises(zoom_rtms.StreamError):
                zoom_rtms.websocket_url(bad)
