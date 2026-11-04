"""Receive Zoom's mixed audio over its RTMS signaling and media connections."""

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
from urllib.parse import urlsplit
import wave

import aiohttp

RATE = 16000
NORMAL_STOP = {1, 2, 6}
AUDIO_FORMAT = {"content_type": 2, "sample_rate": 1, "channel": 1, "codec": 1, "data_opt": 1}


class StreamError(RuntimeError):
    """A stable error code safe to show without provider details."""


def websocket_url(value):
    if not isinstance(value, str) or len(value) > 2048 or any(
            ord(ch) <= 32 or ch in "\\" for ch in value):
        raise StreamError("endpoint")
    try:
        url = urlsplit(value)
        if (url.scheme == "wss" and url.hostname and url.hostname.endswith(".zoom.us")
                and url.port in (None, 443) and url.username is None and url.password is None
                and not url.fragment):
            return value
    except ValueError:
        pass
    raise StreamError("endpoint")


def socket_signature(client_id, secret, meeting_uuid, stream_id):
    data = f"{client_id},{meeting_uuid},{stream_id}".encode()
    return hmac.new(secret, data, hashlib.sha256).hexdigest()


def webhook_signature(secret, timestamp, body):
    return "v0=" + hmac.new(secret, b"v0:" + timestamp.encode() + b":" + body, hashlib.sha256).hexdigest()


async def read_message(socket):
    message = await socket.receive(timeout=32)
    if message.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING}:
        if socket.close_code not in {1000, 1001}:
            raise StreamError("interrupted")
        return None
    if message.type != aiohttp.WSMsgType.TEXT:
        raise StreamError("connection")
    try:
        data = json.loads(message.data)
    except ValueError as exc:
        raise StreamError("protocol") from exc
    if not isinstance(data, dict) or type(data.get("msg_type")) is not int:
        raise StreamError("protocol")
    return data


async def handshake(socket, request, response_type):
    await socket.send_json(request)
    async with asyncio.timeout(15):
        while (data := await read_message(socket)) is not None:
            if await keep_alive(socket, data):
                continue
            if data["msg_type"] == response_type and data.get("status_code") == 0:
                return data
            break
    raise StreamError("handshake")


async def keep_alive(socket, data):
    if data["msg_type"] != 12:
        return False
    if type(data.get("timestamp")) is not int:
        raise StreamError("protocol")
    await socket.send_json({"msg_type": 13, "timestamp": data["timestamp"]})
    return True


class Audio:
    def __init__(self, output, max_frames):
        self.output = output
        self.max_frames = max_frames
        self.start = None
        self.frames = 0
        self.has_samples = False

    def write(self, data):
        if (not isinstance(data, dict) or data.get("user_id") != 0
                or type(data.get("timestamp")) is not int or data["timestamp"] < 0
                or not isinstance(data.get("data"), str) or len(data["data"]) > 44000):
            raise StreamError("audio_format")
        try:
            samples = base64.b64decode(data["data"], validate=True)
        except (ValueError, binascii.Error) as exc:
            raise StreamError("audio_format") from exc
        if not 0 < len(samples) <= RATE * 2 or len(samples) % 2:
            raise StreamError("audio_format")
        if self.start is None:
            self.start = data["timestamp"]
        offset = (data["timestamp"] - self.start) * (RATE // 1000)
        last = offset + len(samples) // 2
        if last <= self.frames:
            return
        if last > self.max_frames:
            raise StreamError("limit")
        gap = offset - self.frames
        if gap > 0:
            silence = b"\0" * (RATE * 2)
            while gap:
                block = min(gap, RATE)
                self.output.writeframesraw(silence[:block * 2])
                gap -= block
        elif gap < 0:
            samples = samples[-gap * 2:]
        self.output.writeframesraw(samples)
        self.frames = last
        self.has_samples |= any(samples)


async def pump(socket, audio=None):
    while (data := await read_message(socket)) is not None:
        if await keep_alive(socket, data):
            continue
        if data["msg_type"] == 14 and audio is not None:
            audio.write(data.get("content"))
        if data["msg_type"] == 8 and (
                data.get("state") == 2
                or data.get("state") in {3, 4} and data.get("reason") not in NORMAL_STOP | {0, None}):
            raise StreamError("interrupted")
        if data["msg_type"] == 6 and data.get("event_type") == 7:
            raise StreamError("interrupted")


async def capture(session, event, client_id, client_secret, output, max_frames, ended, on_ready):
    fields = {key: event[key] for key in ("meeting_uuid", "rtms_stream_id")}
    common = dict(fields, protocol_version=1,
                  signature=socket_signature(client_id, client_secret, *fields.values()))
    async with session.ws_connect(websocket_url(event["server_urls"]), max_msg_size=65536) as signal:
        data = await handshake(signal, dict(common, msg_type=1, sequence=1, buffer_data=True), 2)
        try:
            audio_url = data["media_server"]["server_urls"]["audio"]
        except (KeyError, TypeError) as exc:
            raise StreamError("audio_scope") from exc
        async with session.ws_connect(websocket_url(audio_url), max_msg_size=65536) as media:
            data = await handshake(media, dict(common, msg_type=3, sequence=0, media_type=1,
                                               media_params={"audio": dict(AUDIO_FORMAT, send_rate=20)}), 4)
            confirmed = data.get("media_params", {}).get("audio", {})
            if (data.get("payload_encrypted", data.get("payload_encryption", False))
                    or any(confirmed.get(key) != value for key, value in AUDIO_FORMAT.items())):
                raise StreamError("audio_format")
            await signal.send_json({"msg_type": 7, "rtms_stream_id": fields["rtms_stream_id"]})
            with output.open("xb") as file, wave.open(file, "wb") as wav:
                wav.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
                on_ready()
                audio = Audio(wav, max_frames)
                readers = [asyncio.create_task(pump(signal)), asyncio.create_task(pump(media, audio))]
                finish = asyncio.create_task(ended.wait())
                try:
                    completed, _ = await asyncio.wait([*readers, finish], return_when=asyncio.FIRST_COMPLETED)
                    for reader in completed - {finish}:
                        reader.result()
                    if not ended.is_set():
                        # A transport close is only a recording end if Zoom confirms it.
                        await asyncio.wait_for(finish, timeout=12)
                    await asyncio.wait(readers, timeout=2)
                    for reader in readers:
                        if reader.done():
                            reader.result()
                    if not audio.has_samples:
                        raise StreamError("no_audio")
                finally:
                    for task in [*readers, finish]:
                        task.cancel()
                    await asyncio.gather(*readers, finish, return_exceptions=True)
