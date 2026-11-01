"""Talk recording transport for a personally authorized recording workflow.

The official Talk recording backend joins the media call; a POST to /call alone
does not capture audio. Call mutations only from a durable, confirmed action.
This module never retries writes, acquires recordings, or invents attendance.
"""
from dataclasses import dataclass
import re

import identity
import nextcloud_objects as nc
from object_actions import fingerprint

ROOM_API = "/ocs/v2.php/apps/spreed/api/v4"
RECORDING_API = "/ocs/v2.php/apps/spreed/api/v1"
ACTIVE = {1, 2, 3, 4}
MODERATORS = {1, 2}


class TalkError(ValueError):
    pass


class TalkUnavailable(TalkError):
    pass


class TalkUncertain(TalkError):
    """A request may have taken effect; never automatically send it again."""


@dataclass(frozen=True)
class Capabilities:
    server: str
    uid: str
    version: str
    recording: bool


def room_token(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9]{1,64}", value):
        raise TalkError("Некорректный идентификатор комнаты Talk.")
    return value


async def capabilities():
    credential = await identity.validate_current()
    result = await nc._json("GET", "/ocs/v2.php/cloud/capabilities?format=json", response_limit=512000)
    talk = (result.get("capabilities") or {}).get("spreed") if isinstance(result, dict) else None
    if not isinstance(talk, dict):
        raise TalkUnavailable("Talk недоступен для вашего аккаунта. Администратору нужно проверить приложение и доступ.")
    features = talk.get("features", [])
    if not isinstance(features, list) or "conversation-v4" not in features:
        raise TalkUnavailable("Сервер не подтвердил поддерживаемый API комнат Talk v4.")
    call = (talk.get("config") or {}).get("call") or {}
    enabled = "recording-v1" in features and call.get("recording") is True
    return Capabilities(credential.base.rstrip("/"), credential.uid, str(talk.get("version") or ""), enabled)


def _integer(value, label, *, minimum=0):
    if type(value) is not int or value < minimum:
        raise TalkError("Talk не подтвердил поле "+label+".")
    return value


def _room(value, credential, expected_token=None, *, require_recording=False):
    if not isinstance(value, dict):
        raise TalkError("Talk вернул некорректную комнату.")
    token = room_token(value.get("token"))
    if expected_token is not None and token != expected_token:
        raise TalkError("Сервер вернул другую комнату Talk.")
    # Only a local, named user is supported; never resolve guests by display name.
    if value.get("actorType") != "users" or value.get("actorId") != credential.uid or value.get("remoteServer"):
        raise TalkError("Не подтверждён личный аккаунт в локальной комнате Talk.")
    if type(value.get("hasCall")) is not bool:
        raise TalkError("Talk не подтвердил состояние звонка.")
    recording = value.get("callRecording")
    if recording is None and not require_recording:
        pass
    elif type(recording) is not int or recording not in {0, 1, 2, 3, 4, 5}:
        raise TalkError("Неизвестное состояние записи Talk.")
    result = {
        "token": token, "id": _integer(value.get("id"), "id", minimum=1),
        "title": str(value.get("displayName") or value.get("name") or token)[:180],
        "type": _integer(value.get("type"), "type", minimum=1),
        "moderator": _integer(value.get("participantType"), "participantType", minimum=1) in MODERATORS,
        "read_only": _integer(value.get("readOnly", 0), "readOnly") != 0,
        "has_call": value["hasCall"], "recording": recording,
        "call_start": _integer(value.get("callStartTime", 0), "callStartTime"),
        "recording_consent": _integer(value.get("recordingConsent", 0), "recordingConsent"),
    }
    return result


async def rooms():
    caps = await capabilities()
    result = await nc._json("GET", ROOM_API+"/room?noStatusUpdate=1", response_limit=2*1024*1024)
    if not isinstance(result, list):
        raise TalkError("Не удалось прочитать список комнат Talk.")
    # Strip last messages, sessions, pins and other private chat fields.
    return {"capabilities": caps, "rooms": [_room(value, caps) for value in result]}


async def room_snapshot(token):
    """Personal read access, including a room after its call has ended."""
    token = room_token(token)
    caps = await capabilities()
    raw = await nc._json("GET", ROOM_API+"/room/"+token, response_limit=128000)
    return {'server':caps.server,'uid':caps.uid,'room':_room(raw,caps,token), 'capabilities':caps}


async def recording_snapshot(token):
    token = room_token(token)
    caps = await capabilities()
    if not caps.recording:
        raise TalkUnavailable("Запись Talk не настроена: нужны HPB и Recording backend.")
    raw = await nc._json("GET", ROOM_API+"/room/"+token, response_limit=128000)
    room = _room(raw, caps, token, require_recording=True)
    if room["type"] not in {1, 2, 3} or room["read_only"]:
        raise TalkError("Эта комната не допускает управление записью звонка.")
    if not room["moderator"]:
        raise TalkError("Для записи нужны права владельца или модератора комнаты Talk.")
    if not room["has_call"] or room["call_start"] <= 0:
        raise TalkError("Активный звонок не подтверждён. Сначала начните встречу в Talk.")
    version = {key: room[key] for key in ("token", "id", "type", "moderator", "read_only", "has_call",
                                          "recording", "call_start", "recording_consent")}
    version.update(server=caps.server, uid=caps.uid)
    return {"server": caps.server, "uid": caps.uid, "room": room, "version": fingerprint(version)}


async def _change(token, expected_version, *, mode=None):
    if not isinstance(expected_version, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_version):
        raise TalkError("Откройте новый предпросмотр записи.")
    if mode not in {None, "audio", "video"}:
        raise TalkError("Выберите запись звука или видео.")
    current = await recording_snapshot(token)
    if current["version"] != expected_version:
        raise TalkError("Звонок, запись или права изменились. Откройте новый предпросмотр.")
    room = current["room"]
    if mode is not None and room["recording"] != 0:
        raise TalkError("У звонка уже есть запись, запуск или ошибка. Проверьте состояние в Talk.")
    if mode is None and room["recording"] not in ACTIVE:
        raise TalkError("Активная запись не подтверждена.")
    # Recheck the account immediately before the write. The workflow must also
    # claim the shared room resource in SQLite before invoking this transport.
    credential = await identity.validate_current()
    if credential.uid != current["uid"] or credential.base.rstrip("/") != current["server"]:
        raise TalkError("Аккаунт Nextcloud изменился.")
    try:
        options = {"expected": (200,), "response_limit": 65536}
        if mode is not None:
            options["json_data"] = {"status": 2 if mode == "audio" else 1}
        await nc._json("DELETE" if mode is None else "POST", RECORDING_API+"/recording/"+room["token"], **options)
    except nc.NextcloudError as exc:
        if exc.status in {400, 401, 403, 404, 412}:
            raise TalkError(f"Talk отклонил запрос записи (HTTP {exc.status}). Обновите состояние.") from None
        raise TalkUncertain("Результат запроса записи не подтверждён. Проверьте Talk; повтор не отправлен.") from None
    except Exception:
        raise TalkUncertain("Результат запроса записи не подтверждён. Проверьте Talk; повтор не отправлен.") from None
    try:
        after = await recording_snapshot(token)
        if (after["server"] != current["server"] or after["uid"] != current["uid"]
                or after["room"]["id"] != room["id"] or after["room"]["call_start"] != room["call_start"]):
            raise TalkError("Звонок сменился.")
        state = after["room"]["recording"]
        if mode is None:
            if state != 0:
                raise TalkError("Остановка ещё не подтверждена.")
            phase = "awaiting_file"
        else:
            active, starting = (2, 4) if mode == "audio" else (1, 3)
            if state == 5:
                phase = "failed"
            elif state == active:
                phase = "recording"
            elif state == starting:
                phase = "starting"
            else:
                raise TalkError("Запуск записи ещё не подтверждён.")
        # Starting != recording; stopping != a delivered recording file.
        return {**after, "phase": phase}
    except Exception:
        raise TalkUncertain("Запрос принят, но результат чтением не подтверждён. Проверьте Talk; повтор не отправлен.") from None


async def start_recording(token, mode, expected_version):
    return await _change(token, expected_version, mode=mode)


async def stop_recording(token, expected_version):
    return await _change(token, expected_version)
