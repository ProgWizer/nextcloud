"""Nextcloud Deck, Collectives and CalDAV access for confirmed draft items."""

from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ET
from datetime import date, datetime, time, timezone
from urllib.parse import quote, urljoin, urlparse

import aiohttp


class NextcloudError(RuntimeError):
    pass


class PartialPublishError(NextcloudError):
    def __init__(self, message: str, resource_url: str):
        super().__init__(message)
        self.resource_url = resource_url


def _configuration() -> tuple[str, str, str]:
    base = os.getenv("NEXTCLOUD_BASE_URL", "").rstrip("/")
    user = os.getenv("NEXTCLOUD_USER", "").strip()
    password = os.getenv("NEXTCLOUD_PASSWORD", "")
    if not base or not user or not password:
        raise NextcloudError("Не настроено подключение бота к Nextcloud")
    return base, user, password


def _public_url(path: str) -> str:
    base = os.getenv("NEXTCLOUD_PUBLIC_URL", "http://46.8.238.49").rstrip("/")
    return base + (path if path.startswith("/") else "/" + path)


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
) -> tuple[int, bytes]:
    base, user, password = _configuration()
    url = base + (path if path.startswith("/") else "/" + path)
    headers = {"OCS-APIRequest": "true", "Accept": "application/json"}
    headers.update(extra_headers or {})
    timeout = aiohttp.ClientTimeout(total=35, connect=10)
    async with aiohttp.ClientSession(timeout=timeout, auth=aiohttp.BasicAuth(user, password)) as session:
        async with session.request(method, url, json=json_data, data=data, headers=headers) as response:
            payload = await response.read()
            if response.status not in expected:
                # The response body can contain private server data; never echo it.
                raise NextcloudError(f"Nextcloud {method} вернул HTTP {response.status}")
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


async def list_boards() -> list[dict]:
    result = await _json("GET", DECK_PATH + "/boards?details=true")
    if not isinstance(result, list):
        raise NextcloudError("Не удалось получить доски Deck")
    return [board for board in result if isinstance(board, dict)
            and not board.get("archived") and not board.get("deletedAt")
            and (board.get("permissions") or {}).get("PERMISSION_EDIT", False)]


async def create_board(title: str) -> dict:
    """Create a Deck board owned by the bot account."""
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
    return result


async def list_stacks(board_id: int) -> list[dict]:
    result = await _json("GET", f"{DECK_PATH}/boards/{int(board_id)}/stacks")
    if not isinstance(result, list):
        raise NextcloudError("Не удалось получить колонки Deck")
    return [stack for stack in result if isinstance(stack, dict) and not stack.get("deletedAt")]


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


def normalise_due_date(value: str | None, *, timezone_name: str = "Europe/Moscow") -> str | None:
    if not value:
        return None
    value = str(value).strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        from zoneinfo import ZoneInfo

        parsed = datetime.combine(date.fromisoformat(value), time(23, 59), ZoneInfo(timezone_name))
    else:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("Для срока с временем нужен часовой пояс")
    return parsed.isoformat(timespec="seconds")


async def create_card(item: dict) -> str:
    payload = item["payload"]
    board_id = int(payload["board_id"])
    stack_id = int(payload["stack_id"])
    title = str(payload.get("title") or "").strip()
    if not title or len(title) > 255:
        raise ValueError("Название карточки должно содержать от 1 до 255 символов")
    due = normalise_due_date(payload.get("due_date"), timezone_name=os.getenv("MEETING_TIMEZONE", "Europe/Moscow"))
    source_name = str(item.get("source_name") or "")
    source_line = (
        "Источник: письменное поручение."
        if source_name.startswith("Текстовая задача ")
        else f"Источник: запись встречи «{source_name}»."
    )
    description = "\n\n".join(filter(None, [
        str(payload.get("description") or "").strip(),
        f"Ответственный: {payload['assignee_custom']}" if payload.get("assignee_custom") else "",
        "Ключевые слова: " + ", ".join(payload.get("keywords") or []) if payload.get("keywords") else "",
        f"Основание: «{payload.get('evidence_quote', '')}» ({payload.get('timecode', '')})",
        source_line,
        "Пометка: Создано ИИ. Опубликовано после подтверждения пользователем.",
    ]))
    result = await _json("POST", f"{DECK_PATH}/boards/{board_id}/stacks/{stack_id}/cards", json_data={
        "title": title,
        "type": "plain",
        "order": 999,
        "description": description,
        "duedate": due,
    })
    if not isinstance(result, dict) or not result.get("id"):
        raise NextcloudError("Deck не вернул ID созданной карточки; проверьте доску вручную")
    card_id = int(result["id"])
    link = _public_url(f"/apps/deck/#/board/{board_id}/card/{card_id}")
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


async def list_collectives() -> list[dict]:
    result = await _json("GET", COLLECTIVES_PATH + "/collectives")
    if not isinstance(result, dict) or not isinstance(result.get("collectives"), list):
        raise NextcloudError("Не удалось получить разделы Collectives")
    return [item for item in result["collectives"] if isinstance(item, dict)]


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


async def create_collective_page(item: dict) -> str:
    payload = item["payload"]
    collective_id = int(payload["collective_id"])
    collective_name = str(payload["collective_name"])
    title = str(payload.get("title") or "").strip()
    body = str(payload.get("body") or "").strip()
    if not title or not body:
        raise ValueError("Для статьи нужны название и текст")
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
        markdown = (f"# {title}\n\n{body}\n\n---\n\n"
                    f"Источник: Nextcloud /Транскрибация встреч/{item['source_name']}\n\n"
                    "Создано с помощью ИИ после подтверждения пользователем.\n")
        await _request("PUT", f"/remote.php/dav/files/{quote(user, safe='')}/{path}",
                       data=markdown.encode("utf-8"),
                       extra_headers={"Content-Type": "text/markdown; charset=utf-8"},
                       expected=(200, 201, 204))
    except Exception as exc:
        raise PartialPublishError("Страница создана, но её текст не записан. Проверьте её вручную.", link) from exc
    return link


async def list_calendars() -> list[dict]:
    _, user, _ = _configuration()
    path = f"/remote.php/dav/calendars/{quote(user, safe='')}/"
    body = b'''<?xml version="1.0"?><d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop><d:displayname/><d:resourcetype/><d:current-user-privilege-set/><c:supported-calendar-component-set/></d:prop></d:propfind>'''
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
        if not any(privilege.tag in {f"{dav}write", f"{dav}bind", f"{dav}all"} for privilege in privileges):
            continue
        components = response.findall(f".//{caldav}supported-calendar-component-set/{caldav}comp")
        if components and not any(c.get("name") == "VEVENT" for c in components):
            continue
        name = response.findtext(f".//{dav}displayname") or href.rstrip("/").split("/")[-1]
        parsed = urlparse(href)
        url_path = parsed.path if parsed.scheme else href
        if not url_path.startswith(path):
            continue
        calendars.append({"name": name, "url_path": url_path.rstrip("/") + "/"})
    return calendars


def parse_event_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("Для встречи укажите дату, время и часовой пояс")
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
    start = parse_event_time(payload.get("start") or "")
    end = parse_event_time(payload.get("end") or "")
    if end <= start:
        raise ValueError("Конец встречи должен быть позже начала")
    calendar_path = str(payload["calendar_url"])
    _, user, _ = _configuration()
    required_prefix = f"/remote.php/dav/calendars/{quote(user, safe='')}/"
    if not calendar_path.startswith(required_prefix) or not calendar_path.endswith("/"):
        raise NextcloudError("Выбран некорректный календарь")
    uid = f"meeting-{item['id']}@nextcloud"
    event_path = calendar_path + quote(f"meeting-{item['id']}.ics", safe="")
    description = "\n".join(filter(None, [
        str(payload.get("details") or ""),
        f"Основание: «{payload.get('evidence_quote', '')}» ({payload.get('timecode', '')})",
        f"Источник: Nextcloud /Транскрибация встреч/{item['source_name']}",
        "Создано с помощью ИИ после подтверждения пользователем.",
    ]))
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Meeting Bot//Nextcloud//RU",
        "BEGIN:VEVENT", f"UID:{uid}",
        f"DTSTAMP:{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}",
        f"DTSTART:{start.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}",
        f"DTEND:{end.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}",
        f"SUMMARY:{_ics_escape(str(payload.get('title') or '').strip())}",
        f"DESCRIPTION:{_ics_escape(description)}",
        "END:VEVENT", "END:VCALENDAR", "",
    ]
    if not str(payload.get("title") or "").strip():
        raise ValueError("У встречи должно быть название")
    data = "\r\n".join(_ics_fold(line) if line else "" for line in lines).encode("utf-8")
    await _request("PUT", event_path, data=data,
                   extra_headers={"Content-Type": "text/calendar; charset=utf-8", "If-None-Match": "*"},
                   expected=(201, 204))
    return _public_url("/apps/calendar/") + f" (UID: {uid})"
