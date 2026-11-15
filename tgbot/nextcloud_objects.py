"""Nextcloud Deck, Collectives and CalDAV access for confirmed draft items."""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import xml.etree.ElementTree as ET
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, unquote, urlencode, urljoin, urlparse

import aiohttp


class NextcloudError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


class PartialPublishError(NextcloudError):
    def __init__(self, message: str, resource_url: str):
        super().__init__(message)
        self.resource_url = resource_url


class SourceLinksUnavailable(NextcloudError):
    """Source verification refused publication before the first remote write."""


def _configuration() -> tuple[str, str, str]:
    import identity
    value = identity.credentials()
    return value.base, value.uid, value.password


def _public_url(path: str) -> str:
    base = os.getenv("NEXTCLOUD_PUBLIC_URL", "").strip().rstrip("/")
    parsed = urlparse(base)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password \
            or parsed.query or parsed.fragment:
        raise NextcloudError("Не настроен корректный внешний адрес Nextcloud для ссылок")
    try:
        parsed.port
    except ValueError as exc:
        raise NextcloudError("Внешний адрес Nextcloud содержит некорректный порт") from exc
    return base + (path if path.startswith("/") else "/" + path)


def validate_public_url() -> None:
    """Fail before writing an object if user-facing links cannot be formed safely."""
    _public_url("/")


def browser_file_links_enabled() -> bool:
    return os.getenv('NEXTCLOUD_BROWSER_FILE_LINKS', '1') != '0'


def _unwrap(data: object) -> object:
    if isinstance(data, dict) and isinstance(data.get("ocs"), dict):
        wrapper = data["ocs"]
        meta = wrapper.get("meta") or {}
        if meta.get("status") not in ("ok", None):
            raise NextcloudError(f"Nextcloud OCS вернул статус {meta.get('statuscode', 'ошибка')}")
        return wrapper.get("data")
    return data


async def _request(
    method: str,
    path: str,
    *,
    json_data: dict | None = None,
    data: bytes | None = None,
    extra_headers: dict | None = None,
    expected: tuple[int, ...] = (200,),
    include_headers: bool = False,
    response_limit: int | None = None,
) -> tuple:
    import identity
    credential = identity.credentials()
    base, user, password = credential.base, credential.login, credential.password
    url = base + (path if path.startswith("/") else "/" + path)
    headers = {"OCS-APIRequest": "true", "Accept": "application/json"}
    headers.update(extra_headers or {})
    timeout = aiohttp.ClientTimeout(total=35, connect=10)
    async with aiohttp.ClientSession(timeout=timeout, auth=aiohttp.BasicAuth(user, password)) as session:
        async with session.request(method, url, json=json_data, data=data, headers=headers,
                                   allow_redirects=False,
                                   **identity.tls_options(personal=identity.actor_id() is not None, url=url)) as response:
            if response.status not in expected:
                # The response body can contain private server data; never echo it.
                raise NextcloudError(f"Nextcloud {method} вернул HTTP {response.status}", status=response.status)
            if response_limit is None:
                payload = await response.read()
            else:
                chunks, size = [], 0
                async for chunk in response.content.iter_chunked(65536):
                    size += len(chunk)
                    if size > response_limit:
                        raise NextcloudError("Документ превышает допустимый размер; изменения не отправлены")
                    chunks.append(chunk)
                payload = b"".join(chunks)
            if include_headers:
                return response.status, payload, dict(response.headers)
            return response.status, payload


async def _json(method: str, path: str, **kwargs) -> object:
    import json

    _, payload = await _request(method, path, **kwargs)
    try:
        return _unwrap(json.loads(payload))
    except (ValueError, TypeError) as exc:
        raise NextcloudError("Nextcloud вернул неожиданный ответ") from exc


DECK_PATH = "/index.php/apps/deck/api/v1.0"
COLLECTIVES_PATH = "/ocs/v2.php/apps/collectives/api/v1.0"


async def list_boards(*, include_readonly=False) -> list[dict]:
    result = await _json("GET", DECK_PATH + "/boards?details=true")
    if not isinstance(result, list):
        raise NextcloudError("Не удалось получить доски Deck")
    return [board for board in result if isinstance(board, dict)
            and not board.get("archived") and not board.get("deletedAt")
            and (include_readonly or (board.get("permissions") or {}).get("PERMISSION_EDIT", False))]


async def create_board(title: str) -> dict:
    """Create a Deck board as the current actor; maintenance may share with its owner."""
    title = str(title).strip()
    if not title or len(title) > 100:
        raise ValueError("Название доски должно содержать от 1 до 100 символов")
    existing = await list_boards()
    if any(str(board.get("title", "")).casefold() == title.casefold() for board in existing):
        raise ValueError("Доска с таким названием уже существует")
    result = await _json("POST", DECK_PATH + "/boards", json_data={
        "title": title,
        "color": "0082c9",
    })
    if not isinstance(result, dict) or not result.get("id"):
        raise NextcloudError("Deck не вернул созданную доску")
    import identity
    owner = "" if identity.actor_id() is not None else os.getenv('NEXTCLOUD_OWNER_USER', '').strip()
    result['owner_access_confirmed'] = True
    if owner and owner != os.getenv('NEXTCLOUD_USER', '').strip():
        try:
            await _json('POST', f"{DECK_PATH}/boards/{int(result['id'])}/acl", json_data={
                'type': 0, 'participant': owner, 'permissionEdit': True,
                'permissionShare': False, 'permissionManage': False})
        except Exception:
            logging.warning('Board created; owner access not confirmed')
            result['owner_access_confirmed'] = False
    return result


async def list_stacks(board_id: int) -> list[dict]:
    result = await _json("GET", f"{DECK_PATH}/boards/{int(board_id)}/stacks")
    if not isinstance(result, list):
        raise NextcloudError("Не удалось получить колонки Deck")
    stacks = [stack for stack in result if isinstance(stack, dict) and not stack.get("deletedAt")]
    from task_metadata_store import hydrate
    cards = [card for stack in stacks for card in (stack.get('cards') or []) if isinstance(card, dict)]
    restored = {id(card): updated for card, updated in zip(cards, hydrate(cards))}
    return [{**stack, 'cards': [restored.get(id(card), card) for card in stack['cards']]}
            if isinstance(stack.get('cards'), list) else stack for stack in stacks]


async def update_card(board_id: int, stack_id: int, card: dict, changes: dict, *, task_metadata=None) -> dict:
    """Update a Deck card while resending its full state (Deck PUT is not partial)."""
    card_id = int(card["id"])
    if card.get("stackId") is not None and int(card["stackId"]) != int(stack_id):
        raise NextcloudError("Карточка перемещена. Откройте её в актуальной колонке.")
    import task_schema
    from task_metadata_store import detach, hydrate, remember
    description = str(changes.get("description", card.get("description") or ""))
    if "description" in changes:
        description = task_schema.replace_body(card.get("description") or "", description)
    _, _, meta = task_schema.parse(description)
    if task_metadata is not None:
        meta = task_schema.validate(task_metadata)
    if "task_result" in changes:
        if meta is None:
            board = next((b for b in await list_boards() if int(b["id"]) == int(board_id)), None)
            stack = next((s for s in await list_stacks(board_id) if int(s["id"]) == int(stack_id)), None)
            if not board or not stack:
                raise NextcloudError("Доска или колонка больше недоступна.")
            meta = task_schema.metadata(project=str(board.get("title") or ""), stage=str(stack.get("title") or ""))
        meta["result"] = str(changes["task_result"])
    if meta:
        from task_control import rebase_legacy_content_hash
        rebase_legacy_content_hash(card, meta)
        description = task_schema.render(description, {**card, **changes}, meta)
    plain, managed = detach(description)
    previous_plain, previous_managed = detach(card.get('description') or '')
    same_text = plain == previous_plain and managed != previous_managed
    fields = _deck_card_fields(card, changes, plain)
    if not same_text:
        remember(card_id, plain, managed)
    result = await _json(
        "PUT", f"{DECK_PATH}/boards/{int(board_id)}/stacks/{int(stack_id)}/cards/{card_id}",
        json_data=fields,
    )
    if same_text:
        remember(card_id, plain, managed, expected=previous_managed)
    return hydrate([result if isinstance(result, dict) else {**card, **fields}])[0]


def _deck_card_fields(card, changes, description):
    owner = card.get('owner')
    if isinstance(owner, dict):
        owner = owner.get('uid') or owner.get('primaryKey')
    fields = {
        "title": str(changes.get("title", card.get("title") or "")).strip(),
        "description": description,
        "duedate": deck_due_date(changes.get("duedate", card.get("duedate"))),
        "type": str(card.get("type") or "plain"),
        "order": int(card.get("order", 999)),
        "owner": str(owner or _configuration()[1]),
        "archived": bool(card.get("archived", False)),
        "done": changes.get("done", card.get("done")),
    }
    if not fields["title"] or len(fields["title"]) > 255:
        raise ValueError("Название карточки должно содержать от 1 до 255 символов")
    return fields


async def clean_legacy_task_description(board_id, stack_id, card_id, expected_description):
    """Remove only the encoded comments from a known legacy card."""
    return await _rewrite_deck_description(board_id, stack_id, card_id, expected_description, lambda text: text)


async def refresh_task_source_labels(board_id, stack_id, card_id, expected_description):
    from task_schema import refresh_source_labels
    return await _rewrite_deck_description(board_id, stack_id, card_id, expected_description, refresh_source_labels)


async def _rewrite_deck_description(board_id, stack_id, card_id, expected_description, transform):
    from task_metadata_store import detach, hydrate, remember
    path = f"{DECK_PATH}/boards/{int(board_id)}/stacks/{int(stack_id)}/cards/{int(card_id)}"
    card = await _json('GET', path)
    if (not isinstance(card, dict) or card.get('id') != card_id or card.get('stackId') != stack_id
            or card.get('description') != expected_description):
        raise NextcloudError('Карточка изменилась. Откройте её заново.')
    plain, managed = detach(transform(hydrate([card])[0].get('description') or ''))
    if managed is None or plain == expected_description:
        return False
    remember(card_id, plain, managed)
    await _json('PUT', path, json_data=_deck_card_fields(card, {}, plain))
    result = await _json('GET', path)
    if not isinstance(result, dict) or result.get('description') != plain:
        raise NextcloudError('Deck не подтвердил сохранение описания карточки.')
    return True


async def get_card(board_id: int, stack_id: int, card_id: int) -> dict:
    result = await _json(
        "GET", f"{DECK_PATH}/boards/{int(board_id)}/stacks/{int(stack_id)}/cards/{int(card_id)}"
    )
    if not isinstance(result, dict):
        raise NextcloudError("Не удалось получить карточку Deck")
    from task_metadata_store import hydrate
    return hydrate([result])[0]


async def create_stack(board_id: int, title: str) -> dict:
    """Create a column on an editable Deck board."""
    title = str(title).strip()
    if not title or len(title) > 100:
        raise ValueError("Название колонки должно содержать от 1 до 100 символов")
    boards = await list_boards()
    if not any(int(board["id"]) == int(board_id) for board in boards):
        raise NextcloudError("Доска недоступна для изменения")
    existing = await list_stacks(int(board_id))
    if any(str(stack.get("title", "")).casefold() == title.casefold() for stack in existing):
        raise ValueError("Колонка с таким названием уже существует")
    result = await _json("POST", f"{DECK_PATH}/boards/{int(board_id)}/stacks", json_data={
        "title": title,
        "order": 999,
    })
    if not isinstance(result, dict) or not result.get("id"):
        raise NextcloudError("Deck не вернул созданную колонку")
    return result


async def list_board_users(board_id: int) -> list[dict]:
    result = await _json("GET", f"{DECK_PATH}/boards/{int(board_id)}")
    if not isinstance(result, dict):
        raise NextcloudError("Не удалось получить участников доски")
    users = list(result.get("users") or [])
    owner = result.get("owner")
    if isinstance(owner, dict):
        users.append(owner)
    unique: dict[str, dict] = {}
    for item in users:
        if isinstance(item, dict) and item.get("uid"):
            unique[str(item["uid"])] = item
    return list(unique.values())


async def ensure_board_reader(board_id: int, uid: str) -> bool:
    """Share a readable Deck board with the service account and verify the ACL."""
    uid = str(uid or "").strip()
    if not uid:
        raise ValueError("Не задан UID служебной учётки.")
    boards = await list_boards(include_readonly=True)
    board = next((value for value in boards if int(value.get("id") or 0) == int(board_id)), None)
    if not board:
        return False
    users = await list_board_users(board_id)
    if not any(str(person.get("uid") or "") == uid for person in users):
        permissions = board.get("permissions") or {}
        if not permissions.get("PERMISSION_MANAGE"):
            return False
        await _json("POST", f"{DECK_PATH}/boards/{int(board_id)}/acl", json_data={
            "type": 0, "participant": uid, "permissionEdit": False,
            "permissionShare": False, "permissionManage": False,
        })
        if not any(str(person.get("uid") or "") == uid for person in await list_board_users(board_id)):
            return False

    owner = board.get("owner")
    is_owner = isinstance(owner, dict) and str(owner.get("uid") or "") == uid
    if not is_owner:
        acl = board.get("acl") or []
        rule = next((item for item in acl if isinstance(item, dict) and item.get("type") == 0
                     and str((item.get("participant") or {}).get("uid")
                             if isinstance(item.get("participant"), dict)
                             else item.get("participant") or "") == uid), None)
        if rule and any(rule.get(key) for key in ("permissionEdit", "permissionShare", "permissionManage")):
            if not (board.get("permissions") or {}).get("PERMISSION_MANAGE") or not rule.get("id"):
                return False
            await _json("PUT", f"{DECK_PATH}/boards/{int(board_id)}/acl/{int(rule['id'])}", json_data={
                "permissionEdit": False, "permissionShare": False, "permissionManage": False,
            })

    # Check the effective service permissions as meeting_bot itself. A direct
    # read-only ACL cannot override broader access inherited from a group.
    import identity
    with identity.service_scope():
        service_board = next((value for value in await list_boards(include_readonly=True)
                              if int(value.get("id") or 0) == int(board_id)), None)
    if not service_board:
        return False
    service_owner = service_board.get("owner")
    if isinstance(service_owner, dict) and str(service_owner.get("uid") or "") == uid:
        return True  # Deck owners cannot be downgraded by an ACL rule.
    effective = service_board.get("permissions") or {}
    return (bool(effective.get("PERMISSION_READ"))
            and not effective.get("PERMISSION_EDIT")
            and not effective.get("PERMISSION_SHARE")
            and not effective.get("PERMISSION_MANAGE"))


async def _list_folder_files(folder: str) -> list[dict]:
    _, user, _ = _configuration()
    path = f"/remote.php/dav/files/{quote(user, safe='')}/{_safe_path(folder)}"
    body = (
        b'<d:propfind xmlns:d="DAV:"><d:prop><d:displayname/><d:getcontentlength/>'
        b'<d:getlastmodified/><d:resourcetype/></d:prop></d:propfind>'
    )
    _, raw = await _request(
        "PROPFIND", path, data=body,
        extra_headers={"Depth": "1", "Content-Type": "application/xml"}, expected=(207,),
    )
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise NextcloudError("Не удалось прочитать список файлов Nextcloud") from exc
    files: list[dict] = []
    for response in root.findall("{DAV:}response"):
        props = response.find(".//{DAV:}prop")
        if props is None or props.find("{DAV:}resourcetype/{DAV:}collection") is not None:
            continue
        name = props.findtext("{DAV:}displayname")
        if name:
            files.append({
                "name": name,
                "size": int(props.findtext("{DAV:}getcontentlength") or 0),
                "modified": props.findtext("{DAV:}getlastmodified") or "",
            })
    return files


async def list_untranscribed_recordings(limit: int = 10) -> list[dict]:
    """Find supported originals without a matching raw or checked Markdown copy."""
    import os
    import re
    from pathlib import PurePosixPath

    supported = {
        ".aac", ".flac", ".m4a", ".m4v", ".mkv", ".mov", ".mp3", ".mp4",
        ".oga", ".ogg", ".opus", ".wav", ".webm", ".wma", ".3gp",
    }
    prefix = re.compile(r"^(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(?:_[0-9a-fA-F]{6})?_)")

    def logical_stem(name: str) -> str:
        base = prefix.sub("", name, count=1)
        stem = PurePosixPath(base).stem
        return stem.removesuffix(".checked").casefold()

    def transcript_keys(recording_name: str) -> set[str]:
        match = prefix.match(recording_name)
        if not match:
            return {"legacy:" + logical_stem(recording_name)}
        original = recording_name[match.end():]
        stem = PurePosixPath(original).stem
        stem = re.sub(r"[^\w.-]+", "_", stem, flags=re.UNICODE).strip("._") or "meeting"
        stem = stem[:80]
        timestamp = match.group(1)
        return {timestamp + stem + ".md", timestamp + stem + ".checked.md"}

    recordings, transcripts, checked = await asyncio.gather(
        _list_folder_files(os.getenv("NEXTCLOUD_RECORDINGS_FOLDER", "Записи встреч")),
        _list_folder_files(os.getenv("NEXTCLOUD_RAW_FOLDER", "Транскрибация встреч")),
        _list_folder_files(os.getenv("NEXTCLOUD_PROCESSED_FOLDER", "Выгрузка встреч")),
    )
    transcript_names = {item["name"].casefold() for item in transcripts + checked
                        if item["name"].lower().endswith((".md", ".markdown"))}
    legacy_stems = {logical_stem(item["name"]) for item in transcripts + checked
                    if item["name"].lower().endswith((".md", ".markdown"))}
    pending = []
    for recording in recordings:
        if PurePosixPath(recording["name"]).suffix.lower() not in supported or recording["size"] <= 0:
            continue
        matched_keys = transcript_keys(recording["name"])
        if matched_keys & transcript_names:
            continue
        if matched_keys and next(iter(matched_keys)).startswith("legacy:") \
                and logical_stem(recording["name"]) in legacy_stems:
            continue
        pending.append(recording)
    pending.sort(key=lambda item: item["modified"], reverse=True)
    return pending[:max(1, min(int(limit), 20))]


def parse_human_datetime(value: str, *, timezone_name: str = "Europe/Moscow",
                         date_only_end: bool = False, now: datetime | None = None,
                         roll_forward_year: bool = True) -> datetime:
    """Parse ISO and common Russian date/time forms into a timezone-aware datetime."""
    from zoneinfo import ZoneInfo

    text = str(value).strip().casefold().replace("ё", "е")
    zone = ZoneInfo(timezone_name)
    now = now.astimezone(zone) if now is not None else datetime.now(zone)
    relative = re.fullmatch(r"(сегодня|завтра|послезавтра)(?:\s+(?:в\s*)?(\d{1,2}:\d{2}))?", text)
    if relative:
        offset = {"сегодня": 0, "завтра": 1, "послезавтра": 2}[relative.group(1)]
        day = now.date() + timedelta(days=offset)
        if relative.group(2):
            hour, minute = map(int, relative.group(2).split(":"))
            return datetime.combine(day, time(hour, minute), zone)
        if date_only_end:
            return datetime.combine(day, time(23, 59), zone)
    after_days = re.fullmatch(r"через\s+(\d{1,2})\s+д(?:ень|ня|ней)(?:\s+(?:в\s*)?(\d{1,2}:\d{2}))?", text)
    if after_days:
        day = now.date() + timedelta(days=int(after_days.group(1)))
        if after_days.group(2):
            hour, minute = map(int, after_days.group(2).split(":"))
            return datetime.combine(day, time(hour, minute), zone)
        if date_only_end:
            return datetime.combine(day, time(23, 59), zone)
    if re.fullmatch(r"через\s+неделю(?:\s+(?:в\s*)?\d{1,2}:\d{2})?", text):
        match = re.search(r"\d{1,2}:\d{2}", text)
        day = now.date() + timedelta(days=7)
        if match:
            hour, minute = map(int, match.group().split(":"))
            return datetime.combine(day, time(hour, minute), zone)
        if date_only_end:
            return datetime.combine(day, time(23, 59), zone)
    weekdays = {
        "понедельник": 0, "вторник": 1, "среду": 2, "среда": 2,
        "четверг": 3, "пятницу": 4, "пятница": 4, "субботу": 5,
        "суббота": 5, "воскресенье": 6,
    }
    weekday = re.fullmatch(
        r"(?:в\s+)?(?:следующий\s+)?(понедельник|вторник|среду|среда|четверг|пятницу|пятница|субботу|суббота|воскресенье)"
        r"(?:\s+(?:в\s*)?(\d{1,2}:\d{2}))?", text,
    )
    if weekday:
        delta = (weekdays[weekday.group(1)] - now.weekday()) % 7 or 7
        day = now.date() + timedelta(days=delta)
        if weekday.group(2):
            hour, minute = map(int, weekday.group(2).split(":"))
            return datetime.combine(day, time(hour, minute), zone)
        if date_only_end:
            return datetime.combine(day, time(23, 59), zone)
    months = {
        "января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6,
        "июля": 7, "августа": 8, "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
    }
    named = re.fullmatch(
        r"(\d{1,2})\s+(января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)"
        r"(?:\s+(\d{4}))?(?:\s+(?:в\s*)?(\d{1,2}:\d{2}))?", text,
    )
    if named:
        day, month = int(named.group(1)), months[named.group(2)]
        year = int(named.group(3)) if named.group(3) else now.year
        if roll_forward_year and not named.group(3) and (month, day) < (now.month, now.day):
            year += 1
        if named.group(4):
            hour, minute = map(int, named.group(4).split(":"))
            return datetime(year, month, day, hour, minute, tzinfo=zone)
        if date_only_end:
            return datetime(year, month, day, 23, 59, tzinfo=zone)
    localized = re.fullmatch(r"(\d{1,2})[.](\d{1,2})(?:[.]?(\d{2,4}))?(?:\s+(?:в\s*)?(\d{1,2}:\d{2}))?", text)
    if localized:
        day, month = int(localized.group(1)), int(localized.group(2))
        year = int(localized.group(3)) if localized.group(3) else now.year
        if localized.group(3) and year < 100:
            year += 2000
        if roll_forward_year and not localized.group(3) and (month, day) < (now.month, now.day):
            year += 1
        if localized.group(4):
            hour, minute = map(int, localized.group(4).split(":"))
            return datetime(year, month, day, hour, minute, tzinfo=zone)
        if date_only_end:
            return datetime(year, month, day, 23, 59, tzinfo=zone)
        raise ValueError("Укажите дату и время")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        day = date.fromisoformat(text)
        return datetime.combine(day, time(23, 59) if date_only_end else time.min, zone)
    parsed = datetime.fromisoformat(text.replace("z", "+00:00").replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return parsed.replace(tzinfo=zone)
    return parsed


def format_due_date(value: str | None, *, timezone_name: str = "Europe/Moscow") -> str:
    if not value:
        return "не указан"
    try:
        parsed = parse_human_datetime(str(value), timezone_name=timezone_name, date_only_end=True)
    except (ValueError, TypeError):
        return str(value)
    from zoneinfo import ZoneInfo
    parsed = parsed.astimezone(ZoneInfo(timezone_name))
    if parsed.hour == 23 and parsed.minute == 59:
        return parsed.strftime("%d.%m.%Y")
    return parsed.strftime("%d.%m.%Y в %H:%M")


def normalise_due_date(value: str | None, *, timezone_name: str = "Europe/Moscow") -> str | None:
    if not value:
        return None
    parsed = parse_human_datetime(value, timezone_name=timezone_name, date_only_end=True)
    return parsed.isoformat(timespec="seconds")


def deck_due_date(value: str | None) -> str | None:
    if not value:
        return None
    parsed = parse_human_datetime(value, timezone_name=os.getenv("MEETING_TIMEZONE", "Europe/Moscow"),
                                  date_only_end=True)
    # Deck stores the supplied wall-clock fields as UTC. Send UTC explicitly.
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")


async def create_card(item: dict) -> str:
    payload = item["payload"]
    board_id = int(payload["board_id"])
    stack_id = int(payload["stack_id"])
    title = str(payload.get("title") or "").strip()
    if not title or len(title) > 255:
        raise ValueError("Название карточки должно содержать от 1 до 255 символов")
    due = deck_due_date(payload.get("due_date"))
    source_name = str(item.get("source_name") or "")
    written = item.get("source_kind") == "text" or source_name.startswith("Текстовая задача ")
    source_line = (
        "Источник: письменное поручение."
        if written
        else f"Источник: запись встречи «{source_name}»."
    )
    if item.get('source_kind') == 'voice' and item.get('source_received_at') is not None:
        from display_dates import moment
        source_line = 'Источник: голосовое сообщение от ' + moment(item['source_received_at']) + '.'
    source_links = await resolve_source_links(item)
    description = str(payload.get("description") or "").strip()
    if description.rstrip(" .!?").casefold() == title.rstrip(" .!?").casefold():
        description = ""
    tags = payload.get("tags") or []
    if tags:
        description = "\n\n".join(filter(None, [description, "Теги: " + ", ".join(tags)]))
    import task_schema
    meta = task_schema.metadata(payload.get("controllers") or [],
                                project=str(payload.get("board_name") or payload.get("board_title") or ""),
                                stage=str(payload.get("stack_name") or payload.get("stack_title") or ""),
                                result=str(payload.get("task_result") or ""),
                                assignee_text=str(payload.get("assignee_custom") or ""),
                                sources=[source_line, *source_links] if source_links or not written else [])
    assigned = ([{"uid": str(payload["assignee_uid"]),
                  "name": str(payload.get("assignee_name") or payload["assignee_uid"])}]
                if payload.get("assignee_uid") else [])
    description = task_schema.render(description, {"title": title, "duedate": due}, meta, assigned=assigned)
    from task_metadata_store import detach, remember
    plain, managed = detach(description)
    result = await _json("POST", f"{DECK_PATH}/boards/{board_id}/stacks/{stack_id}/cards", json_data={
        "title": title,
        "type": "plain",
        "order": 999,
        "description": plain,
        "duedate": due,
    })
    if not isinstance(result, dict) or not result.get("id"):
        raise NextcloudError("Deck не вернул ID созданной карточки; проверьте доску вручную")
    card_id = int(result["id"])
    link = _public_url(f"/apps/deck/#/board/{board_id}/card/{card_id}")
    try:
        remember(card_id, plain, managed)
    except Exception as exc:
        raise PartialPublishError("Карточка создана. Сохранение полей не подтвердилось.", link) from exc
    assignee_uid = payload.get("assignee_uid")
    if assignee_uid:
        try:
            await _json("PUT", f"{DECK_PATH}/boards/{board_id}/stacks/{stack_id}/cards/{card_id}/assignUser",
                        json_data={"userId": assignee_uid})
        except Exception as exc:
            raise PartialPublishError(
                "Карточка создана, но назначение исполнителя не подтвердилось. Проверьте её вручную.", link
            ) from exc
    return link


async def list_collectives(*, include_readonly: bool = False) -> list[dict]:
    result = await _json("GET", COLLECTIVES_PATH + "/collectives")
    if not isinstance(result, dict) or not isinstance(result.get("collectives"), list):
        raise NextcloudError("Не удалось получить разделы Collectives")
    return [item for item in result["collectives"] if isinstance(item, dict)
            and (include_readonly or item.get('canEdit', True)) and not item.get('trashTimestamp')]


async def create_collective(name: str, *, include_owner: bool = True) -> dict:
    """Create a Wiki section as the current actor; personal data gets no global-owner share."""
    name = str(name).strip()
    if not name or len(name) > 100:
        raise ValueError('Название раздела должно содержать от 1 до 100 символов.')
    existing = await list_collectives()
    if any(str(entry.get('name', '')).casefold() == name.casefold() for entry in existing):
        raise ValueError('Раздел с таким названием уже существует. Выберите его из списка.')
    result = await _json('POST', COLLECTIVES_PATH + '/collectives', json_data={'name': name})
    created = result.get('collective') if isinstance(result, dict) else None
    if not isinstance(created, dict) or not created.get('id'):
        raise NextcloudError('Создание раздела не подтверждено. Проверьте список разделов перед повтором.')
    import identity
    owner = "" if identity.actor_id() is not None or not include_owner else os.getenv('NEXTCLOUD_OWNER_USER', '').strip()
    created = dict(created)
    created['owner_access_confirmed'] = not owner or owner == os.getenv('NEXTCLOUD_USER', '').strip()
    if owner and not created['owner_access_confirmed'] and created.get('circleId'):
        try:
            await _json('POST', '/ocs/v2.php/apps/circles/circles/' + quote(str(created['circleId']), safe='') + '/members',
                        json_data={'userId': owner, 'type': 1})
            created['owner_access_confirmed'] = True
        except Exception:
            logging.exception('Wiki section created but configured owner membership is unconfirmed')
    return created


async def ensure_collective_member(collective: dict, uid: str) -> None:
    """Add and verify one local user in a bot-managed Collective's Circle.

    This is called only while the current personal account owns the generated
    project section. The user's service account is the only additional member;
    callers must separately verify the complete membership set and sharing state.
    """
    import identity

    if identity.actor_id() is None:
        raise NextcloudError("Для изменения участников Wiki нужен её личный владелец")
    uid = str(uid).strip()
    circle_id = str(collective.get("circleId") or "").strip()
    collective_id = int(collective.get("id") or 0)
    if not uid or not circle_id or collective_id <= 0:
        raise NextcloudError("Collective не вернул проверяемые идентификаторы")
    path = "/ocs/v2.php/apps/circles/circles/" + quote(circle_id, safe="") + "/members"

    async def members():
        result = await _json("GET", path)
        if not isinstance(result, list):
            raise NextcloudError("Circles не вернул участников Wiki")
        return result

    current = await members()
    if not any(str(member.get("userId") or "") == uid
               for member in current if isinstance(member, dict)):
        # Circles' OCS controller reads memberAdd arguments as form parameters.
        await _request("POST", path, data=urlencode({"userId": uid, "type": 1}).encode(),
                       extra_headers={"Content-Type": "application/x-www-form-urlencoded"},
                       expected=(200,))
    current = await members()
    if not any(str(member.get("userId") or "") == uid
               for member in current if isinstance(member, dict)):
        raise NextcloudError("Добавление служебного аккаунта в Wiki не подтвердилось")

    # Confirm access using the service credentials themselves, not the owner's
    # response to the membership request.
    with identity.service_scope():
        visible = await list_collectives(include_readonly=True)
    if not any(int(item.get("id") or 0) == collective_id for item in visible):
        raise NextcloudError("Служебный аккаунт пока не видит созданную Wiki")


def _safe_path(*parts: str) -> str:
    components: list[str] = []
    for part in parts:
        for component in str(part).replace("\\", "/").split("/"):
            if component in {"", "."}:
                continue
            if component == "..":
                raise NextcloudError("Некорректный путь страницы Collectives")
            components.append(quote(component, safe=""))
    return "/".join(components)


async def download_recording(remote_name: str, destination: Path, *, folder: str | None = None) -> None:
    import identity

    if not remote_name or remote_name in {".", ".."} or Path(remote_name.replace("\\", "/")).name != remote_name:
        raise ValueError("Invalid source filename")
    credential = identity.credentials()
    folder = folder or os.getenv("NEXTCLOUD_RECORDINGS_FOLDER", "Записи встреч")
    path = _safe_path(credential.uid, folder, remote_name)
    url = f"{credential.base}/remote.php/dav/files/{path}"
    timeout = aiohttp.ClientTimeout(total=1800, connect=20)
    auth = aiohttp.BasicAuth(credential.login, credential.password)
    maximum = int(os.getenv('MAX_MEDIA_BYTES', str(500 * 1024 * 1024)))
    written = 0
    async with aiohttp.ClientSession(timeout=timeout, auth=auth) as session:
        async with session.get(url, allow_redirects=False,
                               **identity.tls_options(personal=identity.actor_id() is not None, url=url)) as response:
            if response.status != 200:
                raise NextcloudError(f"Nextcloud вернул HTTP {response.status}", status=response.status)
            if response.content_length is not None and response.content_length > maximum:
                raise ValueError("Stored recording exceeds the configured size limit")
            with destination.open("wb") as stream:
                async for chunk in response.content.iter_chunked(1024 * 1024):
                    written += len(chunk)
                    if written > maximum:
                        raise ValueError("Stored recording exceeds the configured size limit")
                    stream.write(chunk)
    if not written:
        raise ValueError("Stored recording is empty")


async def _file_properties(folder: str, filename: str) -> dict[str, ET.Element]:
    """Read successful DAV properties for the exact file under the current account."""
    base, user, _ = _configuration()
    path = f"/remote.php/dav/files/{quote(user, safe='')}/{_safe_path(folder, filename)}"
    body = (
        b'<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">'
        b'<d:prop><oc:fileid/><d:resourcetype/><d:getcontentlength/><d:getetag/></d:prop></d:propfind>'
    )
    status, raw = await _request(
        "PROPFIND", path, data=body,
        extra_headers={"Depth": "0", "Content-Type": "application/xml"},
        expected=(207, 404), response_limit=65536,
    )
    if status == 404:
        return {}
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise NextcloudError("Не удалось проверить свойства файла Nextcloud") from exc
    dav = "{DAV:}"
    if root.tag != dav + 'multistatus':
        return {}
    expected_path = unquote(urlparse(base).path.rstrip('/') + path)
    properties = {}
    for response in root.findall(dav + 'response'):
        href = response.findtext(dav + 'href') or ''
        if unquote(urlparse(href).path) != expected_path:
            continue
        for propstat in response.findall(dav + 'propstat'):
            status_line = (propstat.findtext(dav + 'status') or '').split()
            props = propstat.find(dav + 'prop')
            if len(status_line) >= 2 and status_line[0].startswith('HTTP/') and status_line[1] == '200' and props is not None:
                properties.update((prop.tag, prop) for prop in props)
    kind = properties.get(dav + 'resourcetype')
    return properties if kind is not None and kind.find(dav + 'collection') is None else {}


async def verify_uploaded_file(folder: str, filename: str, size: int, etag: str | None) -> None:
    props = await _file_properties(folder, filename)
    length = props.get('{DAV:}getcontentlength')
    version = props.get('{DAV:}getetag')
    if (length is None or length.text != str(size)
            or (etag and (version is None or version.text != etag))):
        raise NextcloudError('Сохранение файла в Nextcloud не подтверждено')


async def _file_browser_link(folder: str, filename: str) -> str | None:
    """Return a Nextcloud Files URL for a file the bot account can read."""
    props = await _file_properties(folder, filename)
    file_id_property = props.get('{http://owncloud.org/ns}fileid')
    file_id = file_id_property.text if file_id_property is not None else None
    if not file_id or not file_id.isascii() or not file_id.isdigit():
        return None
    if not await source_folder_access(folder):
        raise NextcloudError('Файл сохранён, но доступ владельцу Nextcloud не подтверждён. Обратитесь к администратору.')
    return file_browser_url(file_id)


def file_browser_url(file_id: str) -> str:
    """Let Nextcloud resolve the file's folder in the current reader's account."""
    return _public_url(f"/f/{file_id}")


def canonical_file_link(url: str) -> str:
    return re.sub(r"/apps/files/files/([0-9]+)\?openfile=true$", r"/f/\1", url)


async def source_folder_access(folder: str) -> bool:
    """Check an explicit private share with the configured Nextcloud owner."""
    owner = os.getenv('NEXTCLOUD_OWNER_USER', '').strip()
    _, user, _ = _configuration()
    import identity
    if identity.actor_id() is not None:
        path = f"/remote.php/dav/files/{quote(user, safe='')}/{_safe_path(folder)}"
        status, _ = await _request("PROPFIND", path, data=b'<d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/></d:prop></d:propfind>',
                                   extra_headers={"Depth": "0", "Content-Type": "application/xml"}, expected=(207, 404))
        return status == 207
    if owner == user:
        return True
    if not owner:
        return False
    shares = await _json('GET', '/ocs/v2.php/apps/files_sharing/api/v1/shares?format=json')
    target = '/' + folder.strip('/')
    return isinstance(shares, list) and any(
        int(share.get('share_type', share.get('shareType', -1))) == 0
        and share.get('share_with', share.get('shareWith')) == owner
        and int(share.get('permissions', 0)) & 1
        and (target == str(share.get('path', '')).rstrip('/')
             or target.startswith(str(share.get('path', '')).rstrip('/') + '/'))
        for share in shares if isinstance(share, dict) and share.get('path'))


async def ensure_source_access(folder: str) -> None:
    """Share only the configured source folder privately with its existing owner."""
    if await source_folder_access(folder):
        return
    import identity
    if identity.actor_id() is not None:
        raise NextcloudError("Папка недоступна вашему аккаунту. Проверьте личные права в Nextcloud.")
    owner = os.getenv('NEXTCLOUD_OWNER_USER', '').strip()
    if not owner:
        raise NextcloudError('Не настроен владелец Nextcloud для доступа к исходникам.')
    result = await _json('POST', '/ocs/v2.php/apps/files_sharing/api/v1/shares?format=json',
                         json_data={'path': '/' + folder.strip('/'), 'shareType': 0,
                                    'shareWith': owner, 'permissions': 1})
    if not isinstance(result, dict) or not result.get('id') or not await source_folder_access(folder):
        raise NextcloudError('Файлы сохранены, но доступ владельцу не подтвердился.')


async def material_sources(material: dict) -> list[dict]:
    raw_name = material.get('transcript_name') or ''
    checked_name = material.get('checked_name') or (
        raw_name[:-3] + '.checked.md' if material.get('cloud_saved') and raw_name.endswith('.md') else '')
    storage_folder = material.get('storage_folder') or ''
    storage_access = True
    if storage_folder:
        try:
            import identity
            import meeting_storage
            import project_file_access
            uid = identity.credentials().uid
            board_id = meeting_storage.project_for(material['id'])
            if board_id and '/Проекты/' in storage_folder:
                boards = await list_boards(include_readonly=True)
                project_folder = storage_folder.rsplit('/Встречи/', 1)[0]
                storage_access = any(int(board['id']) == board_id for board in boards) \
                    and await project_file_access.shared_with(project_folder, uid)
            else:
                storage_access = await project_file_access.shared_with(storage_folder, uid)
        except Exception:
            storage_access = False
    rows = []
    for label, key, default, name in [
        ('Оригинальная запись', 'NEXTCLOUD_RECORDINGS_FOLDER', 'Записи встреч', material.get('recording_name')),
        ('Исходная расшифровка', 'NEXTCLOUD_RAW_FOLDER', 'Транскрибация встреч', raw_name),
        ('Проверенная расшифровка', 'NEXTCLOUD_PROCESSED_FOLDER', 'Выгрузка встреч', checked_name),
    ]:
        folder = meeting_storage.artifact_folder(storage_folder, name) if storage_folder and name else storage_folder or os.getenv(key, default)
        result = {'label': label, 'folder': folder, 'url': None}
        if not name:
            result['message'] = 'Сохранение пока не подтверждено.'
        else:
            try:
                if storage_folder:
                    if not storage_access:
                        raise NextcloudError('Доступ к папке проекта ещё не подтверждён.')
                    with identity.service_scope():
                        props = await _file_properties(folder, str(name))
                    value = props.get('{http://owncloud.org/ns}fileid')
                    file_id = value.text if value is not None else None
                    result['url'] = file_browser_url(file_id) if file_id and file_id.isascii() and file_id.isdigit() else None
                else:
                    result['url'] = await _file_browser_link(folder, str(name))
                result['message'] = ('Сохранено в Nextcloud.' if result['url']
                                     else 'Файл недоступен. Проверьте его сохранение и доступы.')
            except NextcloudError as exc:
                result['message'] = str(exc)
            except Exception:
                result['message'] = 'Не удалось проверить файл. Попробуйте открыть этот экран позже.'
        rows.append(result)
    if material.get('protocol_text'):
        import protocol_storage
        location = protocol_storage.info(material)
        folder, name = location['folder'], location['file_name']
        result = {'label': 'Протокол', 'folder': folder, 'url': None}
        if not location['saved']:
            result['message'] = 'Протокол подготовлен; сохранение в Nextcloud будет повторено автоматически.'
        else:
            try:
                if storage_folder:
                    if not storage_access:
                        raise NextcloudError('Доступ к папке проекта ещё не подтверждён.')
                    with identity.service_scope():
                        props = await _file_properties(folder, name)
                    value = props.get('{http://owncloud.org/ns}fileid')
                    file_id = value.text if value is not None else None
                    result['url'] = file_browser_url(file_id) if file_id and file_id.isascii() and file_id.isdigit() else None
                else:
                    result['url'] = await _file_browser_link(folder, name)
                result['message'] = ('Сохранено в Nextcloud.' if result['url'] else
                                     'Файл недоступен. Проверьте его сохранение и доступы.')
            except NextcloudError as exc:
                result['message'] = str(exc)
            except Exception:
                result['message'] = 'Не удалось проверить файл. Попробуйте открыть этот экран позже.'
        rows.append(result)
    return rows


async def resolve_source_links(item: dict) -> list[str]:
    """Resolve private source files before publication; never publish a dead link."""
    source_name = str(item.get('source_name') or '').strip()
    transcript_name = item.get('source_transcript_name')
    if item.get('source_kind') == 'text' or (transcript_name is None and source_name.startswith('Текстовая задача ')):
        return []
    transcript_name = str(source_name if transcript_name is None else transcript_name).strip()
    recording_name = str(item.get('source_recording_name') or '').strip()
    storage_folder = ''
    if item.get('draft_id'):
        import workflow_store as store
        with store._connect() as db:
            material = db.execute('SELECT storage_folder,recording_name,transcript_name FROM materials WHERE draft_id=? AND user_id=?',
                                  (item['draft_id'], item['user_id'])).fetchone()
        storage_folder = material['storage_folder'] if material else ''
        if storage_folder:
            recording_name, transcript_name = material['recording_name'], material['transcript_name']
    requires_both = item.get('source_kind') in {'meeting','voice'}
    if requires_both and not recording_name:
        raise SourceLinksUnavailable('Сохранение оригинала записи в Nextcloud не подтверждено.')
    if (requires_both or transcript_name) and not transcript_name.lower().endswith('.md'):
        raise SourceLinksUnavailable('Сохранение исходной расшифровки в Nextcloud не подтверждено.')
    if (recording_name or transcript_name) and not browser_file_links_enabled():
        raise SourceLinksUnavailable('Браузерные ссылки на исходники Nextcloud недоступны. Черновик сохранён.')

    links = []
    if storage_folder:
        import identity
        from meeting_storage import artifact_folder
        import project_file_access
        uid = identity.credentials().uid
        share_folder = storage_folder.rsplit('/Встречи/', 1)[0] if '/Проекты/' in storage_folder else storage_folder
        if not await project_file_access.shared_with(share_folder, uid):
            raise SourceLinksUnavailable('Доступ к папке встречи ещё не подтверждён.')
    for label, setting, folder, filename in (
        ('Оригинальная запись','NEXTCLOUD_RECORDINGS_FOLDER','Записи встреч',recording_name),
        ('Расшифровка','NEXTCLOUD_RAW_FOLDER','Транскрибация встреч',transcript_name),
    ):
        if not filename:
            continue
        try:
            if storage_folder:
                with identity.service_scope():
                    props = await _file_properties(artifact_folder(storage_folder, filename), filename)
                value = props.get('{http://owncloud.org/ns}fileid')
                file_id = value.text if value is not None else None
                url = file_browser_url(file_id) if file_id and file_id.isascii() and file_id.isdigit() else None
            else:
                url = await _file_browser_link(os.getenv(setting,folder),filename)
        except (NextcloudError, aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise SourceLinksUnavailable(f'Не удалось проверить доступ к файлу «{label}» в Nextcloud.') from exc
        if not url:
            raise SourceLinksUnavailable(f'Файл «{label}» недоступен в Nextcloud.')
        links.append(f'{label}: {url}')
    return links


async def create_collective_page(item: dict) -> str:
    payload = item["payload"]
    collective_id = int(payload["collective_id"])
    collective_name = str(payload["collective_name"])
    title = str(payload.get("title") or "").strip()
    body = str(payload.get("body") or "").strip()
    if not title or not body:
        raise ValueError("Для статьи нужны название и текст")
    approved_text = str(item.get("approved_text") or "").strip()
    if not approved_text:
        raise ValueError("В проверенной копии нет расшифровки для статьи")
    source_links = await resolve_source_links(item)
    if not source_links:
        raise SourceLinksUnavailable("Не найдены ссылки на исходную запись и расшифровку")
    from material_ui import visible_document
    from project_recordings import save_block
    from protocol_links import initial_section, tracking_key
    links_section = await initial_section(item)
    full_body = (
        f"## Протокол встречи\n\n{body}\n\n"
        "## Полная расшифровка после проверки\n\n"
        f"{visible_document(approved_text)}\n\n## Источники\n\n"
        + "\n".join(
            f"- [{label}]({url})" for label, url in (link.split(": ", 1) for link in source_links)
        )
        + "\n\n" + links_section
    )
    pages_result = await _json("GET", f"{COLLECTIVES_PATH}/collectives/{collective_id}/pages")
    pages = pages_result.get("pages", []) if isinstance(pages_result, dict) else []
    landing = next((page for page in pages if isinstance(page, dict)
                    and page.get("fileName") == "Readme.md" and page.get("parentId") == 0), None)
    if not landing or not landing.get("id"):
        raise NextcloudError("Не найдена корневая страница раздела Collectives")
    result = await _json("POST", f"{COLLECTIVES_PATH}/collectives/{collective_id}/pages/{int(landing['id'])}",
                         json_data={"title": title})
    if not isinstance(result, dict) or not isinstance(result.get("page"), dict):
        raise NextcloudError("Collectives не вернул данные созданной страницы; проверьте раздел вручную")
    page = result["page"]
    page_id = page.get("id")
    link = _public_url(f"/apps/collectives/{quote(collective_name, safe='')}/{quote(title, safe='')}?fileId={page_id}")
    try:
        setting = await _json("GET", COLLECTIVES_PATH + "/settings/user/user_folder")
        user_folder = (setting.get("user_folder") if isinstance(setting, dict) else "") or "/.Collectives"
        _, user, _ = _configuration()
        path = _safe_path(user_folder, collective_name, page.get("filePath") or "", page.get("fileName") or "")
        if not page.get("fileName"):
            raise NextcloudError("Collectives не вернул имя файла страницы")
        markdown = f"# {title}\n\n{full_body}"
        await _request("PUT", f"/remote.php/dav/files/{quote(user, safe='')}/{path}",
                       data=markdown.encode("utf-8"),
                       extra_headers={"Content-Type": "text/markdown; charset=utf-8"},
                       expected=(200, 201, 204))
        save_block(tracking_key(page_id), links_section.rstrip("\n"))
    except Exception as exc:
        raise PartialPublishError("Страница создана, но её текст не записан. Проверьте её вручную.", link) from exc
    return link


async def list_calendars(*, require_delete: bool = False, include_readonly: bool = False) -> list[dict]:
    _, user, _ = _configuration()
    path = f"/remote.php/dav/calendars/{quote(user, safe='')}/"
    body = b'''<?xml version="1.0"?><d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop><d:displayname/><d:resourcetype/><d:current-user-privilege-set/><c:supported-calendar-component-set/><c:calendar-timezone/></d:prop></d:propfind>'''
    _, raw = await _request("PROPFIND", path, data=body,
                            extra_headers={"Depth": "1", "Content-Type": "application/xml"}, expected=(207,))
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise NextcloudError("Не удалось прочитать список календарей") from exc
    dav = "{DAV:}"
    caldav = "{urn:ietf:params:xml:ns:caldav}"
    calendars: list[dict] = []
    for response in root.findall(f"{dav}response"):
        href = response.findtext(f"{dav}href") or ""
        if response.find(f".//{dav}resourcetype/{caldav}calendar") is None:
            continue
        privileges = response.findall(f".//{dav}current-user-privilege-set/{dav}privilege/*")
        writable = any(privilege.tag in {f"{dav}bind", f"{dav}all"} for privilege in privileges)
        readable = any(privilege.tag in {f"{dav}read", f"{dav}all"} for privilege in privileges)
        if not (readable if include_readonly else writable):
            continue
        if require_delete and not any(privilege.tag in {f"{dav}unbind", f"{dav}all"} for privilege in privileges):
            continue
        components = response.findall(f".//{caldav}supported-calendar-component-set/{caldav}comp")
        if components and not any(c.get("name") == "VEVENT" for c in components):
            continue
        name = response.findtext(f".//{dav}displayname") or href.rstrip("/").split("/")[-1]
        parsed = urlparse(href)
        url_path = parsed.path if parsed.scheme else href
        if not url_path.startswith(path):
            continue
        entry = {"name": name, "url_path": url_path.rstrip("/") + "/"}
        if include_readonly:
            calendar_timezone = response.findtext(f".//{caldav}calendar-timezone") or ""
            match = re.search(r"(?:^|\n)TZID:([^\r\n]+)", calendar_timezone)
            entry.update(read_only=not writable, timezone=match[1] if match else "")
        calendars.append(entry)
    return calendars


def parse_event_time(value: str, *, timezone_name: str = "Europe/Moscow") -> datetime:
    text = str(value).strip()
    if not text or re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        raise ValueError("Для встречи укажите дату и время")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        parsed = parse_human_datetime(text, timezone_name=timezone_name)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        from zoneinfo import ZoneInfo
        parsed = parsed.replace(tzinfo=ZoneInfo(timezone_name))
    return parsed


def _ics_escape(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\n").replace(";", "\\;").replace(",", "\\,")


def _ics_fold(line: str) -> str:
    """RFC 5545 content lines are folded at 75 UTF-8 octets."""
    chunks: list[str] = []
    current = ""
    for char in line:
        if len((current + char).encode("utf-8")) > 75:
            chunks.append(current)
            current = " " + char
        else:
            current += char
    chunks.append(current)
    return "\r\n".join(chunks)


async def create_event(item: dict) -> str:
    payload = item["payload"]
    timezone_name = os.getenv("MEETING_TIMEZONE", "Europe/Moscow")
    start = parse_event_time(payload.get("start") or "", timezone_name=timezone_name)
    end = parse_event_time(payload.get("end") or "", timezone_name=timezone_name)
    if end <= start:
        raise ValueError("Конец встречи должен быть позже начала")
    source_links = await resolve_source_links(item)
    calendar_path = str(payload["calendar_url"])
    _, user, _ = _configuration()
    required_prefix = f"/remote.php/dav/calendars/{quote(user, safe='')}/"
    if not calendar_path.startswith(required_prefix) or not calendar_path.endswith("/"):
        raise NextcloudError("Выбран некорректный календарь")
    link = calendar_event_link(item)
    uid = f"meeting-{item['id']}@nextcloud"
    event_path = calendar_path + quote(f"meeting-{item['id']}.ics", safe="")
    details = str(payload.get("details") or "").strip()
    evidence = str(payload.get("evidence_quote") or "").strip()
    timecode = str(payload.get("timecode") or "").strip()
    local = payload.get("draft_origin") == "local_event"
    if local and details == evidence:
        details = ""
    citation = f"Основание: «{evidence}»" + (f" · {timecode}" if timecode else "") if evidence and not local else ""
    description = "\n".join(filter(None, [
        details,
        citation,
        *source_links,
    ]))
    if not str(payload.get("title") or "").strip():
        raise ValueError("У встречи должно быть название")
    from icalendar import Calendar, Event, Timezone
    from zoneinfo import ZoneInfo
    zone = ZoneInfo(timezone_name)
    start, end = start.astimezone(zone), end.astimezone(zone)
    calendar = Calendar()
    calendar.add("version", "2.0")
    calendar.add("prodid", "-//Meeting Bot//Nextcloud//RU")
    calendar.add("calscale", "GREGORIAN")
    # Store the selected wall-clock zone as well as the instant. Nextcloud then
    # displays 14:00 Europe/Moscow in the editor instead of 11:00 UTC.
    if zone.key != "UTC":
        calendar.add_component(Timezone.from_tzinfo(
            zone, first_date=date(max(1, start.year-1), 1, 1),
            last_date=date(min(9999, end.year+1), 12, 31)))
    event = Event()
    event.add("uid", uid)
    event.add("dtstamp", datetime.now(timezone.utc))
    event.add("dtstart", start)
    event.add("dtend", end)
    event.add("summary", _calendar_meeting_title(str(payload["title"]).strip()))
    event.add("description", description)
    calendar.add_component(event)
    data = calendar.to_ical()
    await _request("PUT", event_path, data=data,
                   extra_headers={"Content-Type": "text/calendar; charset=utf-8", "If-None-Match": "*"},
                   expected=(201, 204))
    return link


def calendar_event_link(item: dict) -> str:
    from zoneinfo import ZoneInfo
    payload = item['payload']
    timezone_name = os.getenv('MEETING_TIMEZONE', 'Europe/Moscow')
    start = parse_event_time(payload.get('start') or '', timezone_name=timezone_name).astimezone(ZoneInfo(timezone_name))
    prefix = urlparse(_public_url('/')).path.rstrip('/')
    path = prefix + payload['calendar_url'] + quote(f"meeting-{item['id']}.ics", safe='')
    target = quote(base64.b64encode(path.encode()).decode(), safe='=')
    return _public_url(f'/apps/calendar/timeGridDay/{start.date()}/edit/popover/{target}/{int(start.timestamp())}')


def _calendar_meeting_title(title: str) -> str:
    return title if title.casefold().startswith(("встреча:", "встреча —")) else f"Встреча: {title}"
