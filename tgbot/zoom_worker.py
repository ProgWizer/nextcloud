"""Private Zoom receiver. Zoom secrets and webhook ingress stay in this service."""

import asyncio
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import time

import aiohttp
from aiohttp import web

from telemost_bridge import RUN_ID, read_json, write_json
from zoom_rtms import NORMAL_STOP, RATE, StreamError, capture, webhook_signature, websocket_url

RECORDING = "recording.wav"
MAX_SECONDS = 3600
MAX_FRAMES = RATE * MAX_SECONDS
WAIT_SECONDS = 600
MEETING_ID = re.compile(r"[0-9]{9,11}")
ZOOM_ID = re.compile(r"[A-Za-z0-9_.+/=-]{1,128}")
APP_ROOT = Path(__file__).with_name("zoom-app")
APP_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self' https://appssdk.zoom.us; "
                               "connect-src 'self' https://appssdk.zoom.us; "
                               "frame-ancestors https://zoom.us https://*.zoom.us",
    "Strict-Transport-Security": "max-age=31536000",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


async def app_home(request):
    return web.FileResponse(APP_ROOT / "index.html", headers=APP_HEADERS)


async def app_script(request):
    return web.FileResponse(APP_ROOT / "app.js", headers=APP_HEADERS)


@dataclass
class Active:
    key: str
    run: Path
    ended: asyncio.Event
    task: asyncio.Task | None = None
    reason: str = "interrupted"


class Receiver:
    def __init__(self, root, account, client_id, client_secret, webhook_secret):
        self.root = root
        self.account = account
        self.client_id = client_id
        self.client_secret = client_secret
        self.webhook_secret = webhook_secret
        self.active = None
        self.next_prune = 0
        self.seen = root / ".zoom-streams"
        self.seen.mkdir(mode=0o700, exist_ok=True)

    def runs(self):
        return (run for run in self.root.iterdir()
                if RUN_ID.fullmatch(run.name) and run.is_dir() and not run.is_symlink())

    def recover(self):
        for run in self.runs():
            (run / "recording.part").unlink(missing_ok=True)
            path = run / "status.json"
            if path.is_file() and read_json(path).get("phase") in {"connecting", "recording"}:
                (run / RECORDING).unlink(missing_ok=True)
                write_json(path, {"phase": "failed", "reason": "interrupted"})

    def remember(self, marker):
        with marker.open("xb") as file:
            os.fsync(file.fileno())
        if os.name == "posix":
            fd = os.open(self.seen, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    async def receive(self, request):
        raw = await request.read()
        timestamp = request.headers.get("x-zm-request-timestamp", "")
        signature = request.headers.get("x-zm-signature", "")
        if (not re.fullmatch(r"[0-9]{10}", timestamp)
                or abs(time.time() - int(timestamp)) > 300
                or not re.fullmatch(r"v0=[0-9a-f]{64}", signature)
                or not hmac.compare_digest(webhook_signature(self.webhook_secret, timestamp, raw), signature)):
            raise web.HTTPUnauthorized()
        try:
            body = json.loads(raw)
            event, payload = body["event"], body["payload"]
            if not isinstance(event, str) or not isinstance(payload, dict):
                raise ValueError()
            if event == "endpoint.url_validation":
                token = payload.get("plainToken")
                if not isinstance(token, str) or not 0 < len(token) <= 256:
                    raise ValueError()
                return web.json_response({"plainToken": token, "encryptedToken": hmac.new(
                    self.webhook_secret, token.encode(), hashlib.sha256).hexdigest()})
            if event in {"meeting.rtms_started", "meeting.rtms_stopped", "meeting.rtms_interrupted"}:
                self.dispatch(event, payload, body["event_ts"])
        except (ValueError, TypeError, KeyError, StreamError) as exc:
            raise web.HTTPBadRequest() from exc
        return web.Response()

    def dispatch(self, event, payload, event_ts):
        if "object" in payload:
            payload = {**payload, **payload["object"]}
        ids = [payload[key] for key in ("meeting_uuid", "rtms_stream_id")]
        if any(not isinstance(value, str) or not ZOOM_ID.fullmatch(value) for value in ids):
            raise ValueError()
        if type(event_ts) is not int or not 0 < event_ts <= (time.time() + 5) * 1000:
            raise ValueError()
        if payload.get("account_id", self.account) != self.account:
            return
        now = time.time()
        if now >= self.next_prune:
            for entry in self.seen.iterdir():
                if now - entry.stat().st_mtime > 86400:
                    entry.unlink()
            self.next_prune = now + 300
        key = hashlib.sha256("\0".join(ids).encode()).hexdigest()
        marker = self.seen / key
        if event != "meeting.rtms_started":
            self.stop(event, payload, key, marker)
            return
        meeting = str(payload.get("meeting_id", ""))
        if payload.get("account_id") != self.account or not MEETING_ID.fullmatch(meeting) or marker.exists():
            return
        for run in self.runs():
            request = run / "request.json"
            if not request.is_file() or (run / "status.json").exists() or (run / "cancel.json").exists():
                continue
            order = read_json(request)
            if (order.get("meeting") != meeting or order.get("operator") != payload.get("operator_id")
                    or not order["created_ms"] <= event_ts <= order["expires_ms"]
                    or not 0 <= time.time() * 1000 - order["created_ms"] <= WAIT_SECONDS * 1000):
                continue
            max_frames = order["max_frames"]
            if type(max_frames) is not int or not 0 < max_frames <= MAX_FRAMES:
                raise ValueError()
            urls = payload["server_urls"]
            if not isinstance(urls, str):
                raise ValueError()
            signaling = websocket_url(urls.split(",", 1)[0].strip())
            if self.active is not None:
                raise web.HTTPServiceUnavailable()
            self.remember(marker)
            write_json(run / "status.json", {"phase": "connecting"})
            active = Active(key, run, asyncio.Event())
            self.active = active
            stream = dict(zip(("meeting_uuid", "rtms_stream_id"), ids), server_urls=signaling)
            active.task = asyncio.create_task(self.record(active, stream, max_frames))
            active.task.add_done_callback(lambda task: self.finished(active, task))
            return

    def finished(self, active, task):
        if task.cancelled() and self.active is active:
            write_json(active.run / "status.json", {"phase": "failed", "reason": active.reason})
            self.active = None

    def stop(self, event, payload, key, marker):
        if not marker.exists():
            self.remember(marker)
        active = self.active
        if active is None or active.key != key:
            return
        reason = payload.get("stop_reason")
        if event == "meeting.rtms_stopped" and type(reason) is int and reason in NORMAL_STOP:
            active.ended.set()
        else:
            active.reason = "revoked" if reason == 8 else "interrupted"
            active.task.cancel()

    async def record(self, active, stream, max_frames):
        run = active.run
        partial = run / "recording.part"

        async def watch_cancel():
            while not (run / "cancel.json").exists():
                await asyncio.sleep(0.5)
            active.reason = "cancelled"
            active.task.cancel()

        async def reject_redirect(session, context, params):
            raise StreamError("endpoint")

        def recording():
            write_json(run / "status.json", {"phase": "recording"})

        watch = asyncio.create_task(watch_cancel())
        trace = aiohttp.TraceConfig()
        trace.on_request_redirect.append(reject_redirect)
        ready = False
        try:
            if (run / "cancel.json").exists():
                raise StreamError("cancelled")
            async with asyncio.timeout(max_frames / RATE + 45):
                timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=36)
                async with aiohttp.ClientSession(timeout=timeout, trace_configs=[trace]) as session:
                    await capture(session, stream, self.client_id, self.client_secret,
                                  partial, max_frames, active.ended, recording)
            if (run / "cancel.json").exists():
                raise StreamError("cancelled")
            size = partial.stat().st_size
            with partial.open("rb") as source:
                checksum = hashlib.file_digest(source, "sha256").hexdigest()
            partial.chmod(0o660)
            partial.replace(run / RECORDING)
            write_json(run / "status.json", {"phase": "ready", "size": size, "sha256": checksum})
            ready = True
        except asyncio.CancelledError:
            write_json(run / "status.json", {"phase": "failed", "reason": active.reason})
        except StreamError as exc:
            write_json(run / "status.json", {"phase": "failed", "reason": str(exc)})
        except Exception:
            write_json(run / "status.json", {"phase": "failed", "reason": "connection"})
        finally:
            partial.unlink(missing_ok=True)
            if not ready:
                (run / RECORDING).unlink(missing_ok=True)
            watch.cancel()
            await asyncio.gather(watch, return_exceptions=True)
            self.active = None

    async def cleanup(self, app):
        if self.active:
            self.active.task.cancel()
            await asyncio.gather(self.active.task, return_exceptions=True)

    def app(self):
        app = web.Application(client_max_size=16384)
        app.router.add_get("/zoom/app", app_home)
        app.router.add_get("/zoom/app.js", app_script)
        app.router.add_post("/zoom/rtms", self.receive)
        app.on_shutdown.append(self.cleanup)
        return app


def main():
    import fcntl

    os.umask(0o007)
    root = Path(os.environ["ZOOM_SPOOL"])
    read_secret = lambda name: Path("/run/secrets", name).read_bytes().strip()
    with (root / "zoom-worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        receiver = Receiver(root, os.environ["ZOOM_ACCOUNT_ID"], os.environ["ZOOM_CLIENT_ID"],
                            read_secret("zoom_client_secret"), read_secret("zoom_webhook_secret"))
        if not all((receiver.account, receiver.client_id, receiver.client_secret, receiver.webhook_secret)):
            raise ValueError("Zoom RTMS credentials are incomplete")
        receiver.recover()
        web.run_app(receiver.app(), host="0.0.0.0", port=8090, access_log=None, print=None)


if __name__ == "__main__":
    main()
