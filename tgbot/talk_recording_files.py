"""Resolve Talk recording notices to versioned files in the actor's own WebDAV."""
from datetime import datetime
from pathlib import PurePosixPath
import os
import re
import shutil
from urllib.parse import quote, unquote, urlsplit
from xml.etree import ElementTree as ET

import aiohttp

import identity
from media_limits import MediaLimits, MediaProcessingError
import nextcloud_objects as nc

NOTIFICATIONS = "/ocs/v2.php/apps/notifications/api/v2/notifications"
DAV = "/remote.php/dav/"
NS = {"d": "DAV:", "oc": "http://owncloud.org/ns"}
RECORDING_FORMATS = {"audio/ogg": ".ogg", "video/ogg": ".ogv", "video/mp4": ".mp4",
                     "video/webm": ".webm", "video/x-matroska": ".mkv"}


def positive_id(value):
    if type(value) not in (int, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", str(value)):
        raise ValueError("Nextcloud не подтвердил идентификатор записи.")
    result = int(value)
    if result > (1 << 63) - 1:
        raise ValueError("Идентификатор записи превышает допустимый размер.")
    return result


def _actor():
    if identity.actor_id() is None:
        raise identity.IdentityError("Для записи Talk нужен личный аккаунт.")
    return identity.credentials()


def notice(value, uid, run):
    if not isinstance(value, dict) or (
            value.get("app"), value.get("user"), value.get("object_type"), value.get("object_id")
    ) != ("spreed", uid, "recording", run["room_token"]):
        return None
    try:
        parts = value["messageRichParameters"]
        call, file = parts["call"], parts["file"]
        if call["type"] != "call" or positive_id(call["id"]) != run["room_id"] or file["type"] != "file":
            return None
        name = file["name"]
        if (not isinstance(name, str) or not 1 <= len(name) <= 255 or "/" in name or "\\" in name
                or any(ord(char) < 32 for char in name)
                or PurePosixPath(name).suffix.lower() not in RECORDING_FORMATS.values()):
            return None
        date = datetime.fromisoformat(value["datetime"])
        # This bounds the list. The user still confirms which call the file belongs to.
        if date.tzinfo is None or date.timestamp() < run["started_at"]:
            return None
        return {"notice_id": positive_id(value["notification_id"]), "file_id": positive_id(file["id"]),
                "name": name, "published_at": int(date.timestamp())}
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


async def notices(run):
    actor = _actor()
    result = await nc._json("GET", NOTIFICATIONS + "?format=json", response_limit=1024 * 1024)
    if not isinstance(result, list):
        raise ValueError("Не удалось прочитать уведомления Nextcloud.")
    eligible = [parsed for value in result if (parsed := notice(value, actor.uid, run))]
    eligible.sort(key=lambda item: (item["published_at"], item["notice_id"]))
    return sorted({item["file_id"]: item for item in eligible}.values(),
                  key=lambda item: (item["published_at"], item["notice_id"]), reverse=True)


async def selected_notice(run, notice_id):
    actor = _actor()
    result = await nc._json("GET", f"{NOTIFICATIONS}/{positive_id(notice_id)}?format=json", response_limit=64000)
    selected = notice(result, actor.uid, run)
    if selected is None or selected["notice_id"] != notice_id:
        raise ValueError("Уведомление о записи больше недоступно. Обновите список.")
    return selected


def _file_path(href, actor):
    value = urlsplit(href)
    if value.scheme or value.netloc or value.query or value.fragment:
        raise ValueError("WebDAV вернул неожиданный адрес записи.")
    parts = [unquote(segment, errors="strict") for segment in value.path.split("/")[1:]]
    if not value.path.startswith("/") or any(
        not part or part in (".", "..") or "/" in part or "\\" in part or any(ord(c) < 32 for c in part)
        for part in parts
    ):
        raise ValueError("WebDAV вернул некорректный путь к записи.")
    prefix = [unquote(part) for part in urlsplit(actor.base).path.split("/") if part]
    expected = [*prefix, "remote.php", "dav", "files", actor.uid]
    if parts[:len(expected)] != expected or len(parts) <= len(expected):
        raise ValueError("Запись находится вне личной области файлов.")
    relative = "/" + "/".join(quote(part, safe="") for part in parts[len(prefix):])
    return relative, parts[-1]


async def file_version(file_id):
    actor = _actor()
    file_id = positive_id(file_id)
    scope = "/files/" + quote(actor.uid, safe="")
    body = f"""<d:searchrequest xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns"><d:basicsearch>
    <d:select><d:prop><oc:fileid/><d:getetag/><oc:size/><d:getcontenttype/></d:prop></d:select>
    <d:from><d:scope><d:href>{scope}</d:href><d:depth>infinity</d:depth></d:scope></d:from>
    <d:where><d:eq><d:prop><oc:fileid/></d:prop><d:literal>{file_id}</d:literal></d:eq></d:where>
    <d:limit><d:nresults>2</d:nresults></d:limit></d:basicsearch></d:searchrequest>"""
    _, raw = await nc._request("SEARCH", DAV, data=body.encode(), expected=(207,), response_limit=64000,
                               extra_headers={"Content-Type": "application/xml", "Cache-Control": "no-cache"})
    try:
        xml = raw.decode("utf-8")
        if "<!DOCTYPE" in xml or "<!ENTITY" in xml:
            raise ValueError
        root = ET.fromstring(xml)
        rows = root.findall("d:response", NS)
        if root.tag != "{DAV:}multistatus" or len(rows) != 1:
            raise ValueError
        path, name = _file_path(rows[0].findtext("d:href", "", NS), actor)
        good = [item.find("d:prop", NS) for item in rows[0].findall("d:propstat", NS)
                if re.fullmatch(r"HTTP/\d(?:\.\d)? 200(?: .*)?", item.findtext("d:status", "", NS))]
        if len(good) != 1 or good[0] is None or positive_id(good[0].findtext("oc:fileid", "", NS)) != file_id:
            raise ValueError
        size = positive_id(good[0].findtext("oc:size", "", NS))
        etag = good[0].findtext("d:getetag", "", NS)
        mime = good[0].findtext("d:getcontenttype", "", NS)
        if (not re.fullmatch(r'"[^"\x00-\x20\x7f]{1,128}"', etag) or mime not in RECORDING_FORMATS
                or PurePosixPath(name).suffix.lower() != RECORDING_FORMATS[mime] or len(name) > 255):
            raise ValueError
    except (ValueError, ET.ParseError, UnicodeError):
        raise ValueError("Не удалось подтвердить файл записи и его версию в Nextcloud.") from None
    if size > int(os.getenv("MAX_MEDIA_BYTES", str(500 * 1024 * 1024))):
        raise ValueError("Файл записи превышает допустимый размер.")
    return {"file_id": file_id, "etag": etag, "size": size, "name": name, "path": path}


async def download(source, destination):
    actor = _actor()
    current = await file_version(source["file_id"])
    if any(current[key] != source[key] for key in ("etag", "size")):
        raise ValueError("Запись изменилась после подтверждения.")
    if shutil.disk_usage(destination.parent).free < current["size"] + MediaLimits.from_env().reserve_bytes:
        raise MediaProcessingError("space")
    timeout = aiohttp.ClientTimeout(total=1800, connect=20, sock_read=90)
    headers = {"If-Match": current["etag"], "Accept-Encoding": "identity"}
    url = actor.base + current["path"]
    created = False
    try:
        async with aiohttp.ClientSession(timeout=timeout, auth=aiohttp.BasicAuth(actor.login, actor.password),
                                         auto_decompress=False) as session:
            async with session.get(url, headers=headers, allow_redirects=False,
                                   **identity.tls_options(personal=True, url=url)) as response:
                if (response.status != 200 or response.headers.get("ETag") != current["etag"]
                        or response.headers.get("Content-Encoding", "identity").lower() != "identity"
                        or response.content_length not in (None, current["size"])):
                    raise ValueError("Nextcloud не подтвердил скачиваемую версию записи.")
                written = 0
                with destination.open("xb") as stream:
                    created = True
                    async for chunk in response.content.iter_chunked(1024 * 1024):
                        written += len(chunk)
                        if written > current["size"]:
                            raise ValueError("Запись превышает подтверждённый размер.")
                        stream.write(chunk)
                if written != current["size"]:
                    raise ValueError("Nextcloud передал запись не полностью.")
    except BaseException:
        if created:
            destination.unlink(missing_ok=True)
        raise
