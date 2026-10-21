"""Explicit live smoke test for Nextcloud Wiki/Calendar using synthetic data only.

Run only against a disposable/test Nextcloud after setting
RUN_NEXTCLOUD_SYNTHETIC_SMOKE=1. It removes its exact WebDAV source files and
Calendar event; the successfully created Wiki page remains tagged [ТЕСТ].
"""

from __future__ import annotations

import asyncio
import os
import secrets
from datetime import datetime, timedelta
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo

import nextcloud_objects as nc


async def _upload(folder: str, name: str, body: bytes) -> None:
    _, user, _ = nc._configuration()
    path = f"/remote.php/dav/files/{quote(user, safe='')}/{nc._safe_path(folder, name)}"
    await nc._request("PUT", path, data=body,
                      extra_headers={"Content-Type": "text/plain; charset=utf-8"},
                      expected=(200, 201, 204))


async def _delete(folder: str, name: str) -> None:
    _, user, _ = nc._configuration()
    path = f"/remote.php/dav/files/{quote(user, safe='')}/{nc._safe_path(folder, name)}"
    await nc._request("DELETE", path, expected=(204, 404))


async def run() -> None:
    if os.getenv("RUN_NEXTCLOUD_SYNTHETIC_SMOKE") != "1":
        raise SystemExit("Для запуска задайте RUN_NEXTCLOUD_SYNTHETIC_SMOKE=1.")
    suffix = secrets.token_hex(4)
    marker = f"[ТЕСТ] smoke-{suffix}"
    source_file = f"{marker}.txt"
    transcript_file = f"{marker}.md"
    recording_folder = os.getenv("NEXTCLOUD_RECORDINGS_FOLDER", "Записи встреч")
    transcript_folder = os.getenv("NEXTCLOUD_RAW_FOLDER", "Транскрибация встреч")
    uploaded: list[tuple[str, str]] = []
    event_path: str | None = None
    try:
        collectives = await nc.list_collectives()
        collective = next((item for item in collectives if "[ТЕСТ]" in str(item.get("name", ""))), None)
        if not collective:
            raise nc.NextcloudError("Нет тестового раздела Collectives с доступом на запись")
        calendars = await nc.list_calendars()
        calendar = next((item for item in calendars if "[ТЕСТ]" in str(item.get("name", ""))), None)
        if not calendar:
            raise nc.NextcloudError("Нет тестового календаря с доступом на запись")

        await _upload(recording_folder, source_file, b"synthetic smoke test source; no meeting data")
        uploaded.append((recording_folder, source_file))
        checked_transcript = (
            f"# {marker}\n\nСинтетический текст для проверки интеграции. "
            "[СКРЫТО: тестовая категория]\n"
        )
        await _upload(transcript_folder, transcript_file, checked_transcript.encode("utf-8"))
        uploaded.append((transcript_folder, transcript_file))

        wiki_item = {
            "id": f"smoke-{suffix}", "source_name": transcript_file,
            "source_recording_name": source_file, "approved_text": checked_transcript,
            "payload": {
                "collective_id": int(collective["id"]), "collective_name": str(collective["name"]),
                "title": f"{marker} Collectives", "body": "Синтетический протокол для проверки публикации.",
            },
        }
        wiki_link = await nc.create_collective_page(wiki_item)
        page_id = (urlparse(wiki_link).query and
                   dict(part.split("=", 1) for part in urlparse(wiki_link).query.split("&") if "=" in part).get("fileId"))
        if not page_id:
            raise nc.NextcloudError("Collectives создал страницу, но ссылка не содержит fileId")
        pages_response = await nc._json(
            "GET", f"{nc.COLLECTIVES_PATH}/collectives/{int(collective['id'])}/pages"
        )
        pages = pages_response.get("pages", []) if isinstance(pages_response, dict) else []
        page = next((item for item in pages if str(item.get("id")) == str(page_id)), None)
        if not page or not page.get("fileName"):
            raise nc.NextcloudError("Не удалось перечитать опубликованную тестовую страницу")
        setting = await nc._json("GET", nc.COLLECTIVES_PATH + "/settings/user/user_folder")
        user_folder = (setting.get("user_folder") if isinstance(setting, dict) else "") or "/.Collectives"
        _, user, _ = nc._configuration()
        wiki_path = nc._safe_path(
            user_folder, str(collective["name"]), str(page.get("filePath") or ""), str(page["fileName"])
        )
        _, wiki_body = await nc._request(
            "GET", f"/remote.php/dav/files/{quote(user, safe='')}/{wiki_path}"
        )
        decoded_wiki = wiki_body.decode("utf-8")
        if checked_transcript not in decoded_wiki or "[Оригинальная запись](http" not in decoded_wiki \
                or "[Расшифровка](http" not in decoded_wiki:
            raise nc.NextcloudError("Проверенная расшифровка или ссылки отсутствуют в опубликованной странице")

        zone = ZoneInfo(os.getenv("MEETING_TIMEZONE", "Europe/Moscow"))
        start = (datetime.now(zone) + timedelta(days=1)).replace(second=0, microsecond=0)
        end = start + timedelta(minutes=30)
        event_item = {
            "id": f"smoke-{suffix}", "source_name": transcript_file,
            "source_recording_name": source_file,
            "payload": {
                "calendar_url": calendar["url_path"], "title": f"{marker} Calendar",
                "start": start.isoformat(timespec="minutes"),
                "end": end.isoformat(timespec="minutes"), "details": "Синтетическая проверка Calendar",
                "evidence_quote": "Синтетическая цитата", "timecode": "00:00:01",
            },
        }
        await nc.create_event(event_item)
        event_path = calendar["url_path"] + quote(f"meeting-{event_item['id']}.ics", safe="")
        _, event_body = await nc._request("GET", event_path)
        unfolded = event_body.decode("utf-8").replace("\r\n ", "")
        expected_start = f"DTSTART:{start.astimezone(ZoneInfo('UTC')):%Y%m%dT%H%M%SZ}"
        if expected_start not in unfolded or "Расшифровка: http" not in unfolded:
            raise nc.NextcloudError("Созданное событие не прошло обратную проверку")
        print(f"Collectives: verified {wiki_link}")
        print(f"Calendar: verified {event_item['payload']['title']}")
        print("Only synthetic content was used; temporary source files and event will be removed.")
    finally:
        if event_path:
            try:
                await nc._request("DELETE", event_path, expected=(204, 404))
            except Exception:
                print("Could not remove the synthetic Calendar event; inspect the [ТЕСТ] item manually.")
        for folder, name in uploaded:
            try:
                await _delete(folder, name)
            except Exception:
                print(f"Could not remove synthetic source file: {name}")


if __name__ == "__main__":
    import identity
    with identity.service_scope():
        asyncio.run(run())
