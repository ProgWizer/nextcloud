"""Record Bitrix24 events that invite the Transcriber, across its calendars."""

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import html
import logging
import os
from pathlib import Path
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import aiohttp

import identity
from telemost_bridge import INVITE
import telemost_jobs
import workflow_store as store

PORTAL = os.getenv('BITRIX_HOST','example.bitrix24.ru')
OWNER = int(os.getenv('WEB_BITRIX_AUTHOR','103'))
# Keep the original receipt namespace to avoid replaying pilot recordings.
LEGACY_RECEIPT_SECTION = 81
RECEIPT_PREFIX = "bitrix:"
MOSCOW = ZoneInfo("Europe/Moscow")
ROOM_LINK = re.compile(INVITE.pattern + r"(?![0-9A-Za-z/_-])")


def attendee_ids(event):
    result = set()
    for entry in event.get("ATTENDEE_LIST") or ():
        if isinstance(entry, dict) and entry.get("status") in {"H", "Y", "Q", "N"}:
            value = str(entry.get("id") or "")
            if re.fullmatch(r"[1-9][0-9]{0,17}", value) and value != str(OWNER):
                result.add(value)
    return sorted(result)


def meeting_details(value):
    description = str(value or "")
    description = re.sub(r"<br\s*/?>|</(?:p|div|li)>", "\n", description, flags=re.I)
    # Preserve linked URLs when the editor renders the link as a text label.
    description = re.sub(r'<a\b[^>]*\bhref\s*=\s*(["\'])(.*?)\1[^>]*>', r' \2 ', description, flags=re.I)
    description = html.unescape(re.sub(r"<[^>]*>", "", description))
    fields = {"основная": [], "резервная": [], "проект": []}
    unlabelled = []
    for line in description.splitlines():
        match = re.match(r"\s*(основная|резервная|проект)\s*:\s*(.*?)\s*$", line, re.I)
        if match:
            fields[match[1].casefold()].append(match[2])
        else:
            unlabelled.append(line)
    if any(len(values) > 1 for values in fields.values()):
        return None
    main = fields["основная"]
    if fields["резервная"] and not main:
        return None
    candidates = list(dict.fromkeys(match.group() for match in ROOM_LINK.finditer(" ".join(main or unlabelled))))
    reserve = list(dict.fromkeys(match.group() for match in ROOM_LINK.finditer(" ".join(fields["резервная"]))))
    if not candidates or len(candidates) > (1 if main else 2) or len(reserve) > 1:
        return None
    project = fields["проект"][0].strip() if fields["проект"] else ""
    backup = (reserve or candidates[1:] or [""])[0]
    return candidates[0], project[:160], backup if backup != candidates[0] else ""


def _date(value, zone):
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        parsed = datetime.strptime(value, "%d.%m.%Y %H:%M:%S")
    return parsed.replace(tzinfo=ZoneInfo(zone)) if parsed.tzinfo is None else parsed


def due_event(event, now):
    participation = [entry.get("status") for entry in event.get("ATTENDEE_LIST") or ()
                     if isinstance(entry, dict) and str(entry.get("id")) == str(OWNER)]
    if (not participation or any(status not in {"H", "Q", "Y"} for status in participation)
            or event.get("ACTIVE") != "Y" or event.get("DELETED") == "Y"
            or event.get("DT_SKIP_TIME") != "N"
            or event.get("MEETING_STATUS") == "N"):
        return None
    event_id = str(event.get("ID") or "")
    if not re.fullmatch(r"[0-9]{1,18}", event_id):
        return None
    try:
        starts = _date(event["DATE_FROM"], event["TZ_FROM"])
        ends = _date(event["DATE_TO"], event["TZ_TO"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if not now - timedelta(minutes=2) <= starts <= now < ends:
        return None
    if not (details := meeting_details(event.get("DESCRIPTION"))):
        return None
    # Copies of an occurrence keep their original date when a user moves them.
    occurrence = event.get("ORIGINAL_DATE_FROM") or (starts.isoformat() if event.get("RRULE") else "")
    parent_id = str(event.get("PARENT_ID") or event_id)
    if not re.fullmatch(r"[1-9][0-9]{0,17}", parent_id):
        parent_id = event_id
    key = hashlib.sha256(f"{PORTAL}\n{LEGACY_RECEIPT_SECTION}\n{parent_id}\n{occurrence}".encode()).hexdigest()
    url, project, backup = details
    # Calendar copies can be created by an assistant/service account. The host
    # owns review and delivery; fall back to creator for older event payloads.
    creator = next((str(value) for value in (event.get("MEETING_HOST"), event.get("CREATED_BY"))
                    if re.fullmatch(r"[1-9][0-9]{0,17}", str(value or ""))), "")
    attendees = attendee_ids(event)
    if creator and creator not in attendees:
        attendees.append(creator)
    return (RECEIPT_PREFIX + key, url, str(event.get("NAME") or ""), {
        "event_id": event_id, "occurrence": occurrence, "project": project, "backup": backup,
        "attendees": attendees, "creator_id": creator,
    })


def _endpoint(url):
    base = urlsplit(url.strip())
    if (base.scheme != "https" or base.netloc != PORTAL or base.query or base.fragment
            or not re.fullmatch(rf"/rest/{OWNER}/[A-Za-z0-9]+/?", base.path)):
        raise ValueError("Invalid Bitrix webhook configuration")
    return f"https://{PORTAL}{base.path.rstrip('/')}/calendar.event.get.json"


def _profile_path():
    return store.database_path().with_name("bitrix-recording.enc")


def enabled():
    return bool(os.getenv("BITRIX_WEBHOOK_FILE")) or _profile_path().is_file()


def _profile():
    if secret_file := os.getenv("BITRIX_WEBHOOK_FILE"):
        return {"url": Path(secret_file).read_text(encoding="utf-8"),
                "user": os.getenv("BITRIX_RECORDING_TELEGRAM_ID"),
                "uid": os.getenv("BITRIX_RECORDING_NEXTCLOUD_UID")}
    return identity.unseal(OWNER, "bitrix-recording", _profile_path().read_text(encoding="utf-8"))


def initialize():
    with store._connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS bitrix_recording_preferences (
            telegram_id INTEGER NOT NULL, server TEXT NOT NULL, uid TEXT NOT NULL,
            PRIMARY KEY (telegram_id, server, uid))""")
        db.execute("""CREATE TABLE IF NOT EXISTS bitrix_recording_events (
            material_id TEXT PRIMARY KEY REFERENCES materials(id),
            event_id TEXT NOT NULL, occurrence TEXT NOT NULL, project_hint TEXT NOT NULL)""")
        if not any(row["name"] == "backup_room" for row in db.execute("PRAGMA table_info(bitrix_recording_events)")):
            db.execute("ALTER TABLE bitrix_recording_events ADD COLUMN backup_room TEXT NOT NULL DEFAULT ''")
        if not any(row["name"] == "attendees_json" for row in db.execute("PRAGMA table_info(bitrix_recording_events)")):
            db.execute("ALTER TABLE bitrix_recording_events ADD COLUMN attendees_json TEXT")
        if not any(row["name"] == "notify_state" for row in db.execute("PRAGMA table_info(bitrix_recording_events)")):
            db.execute("ALTER TABLE bitrix_recording_events ADD COLUMN notify_state TEXT NOT NULL DEFAULT 'legacy'")
        if not any(row["name"] == "creator_id" for row in db.execute("PRAGMA table_info(bitrix_recording_events)")):
            db.execute("ALTER TABLE bitrix_recording_events ADD COLUMN creator_id TEXT NOT NULL DEFAULT ''")
        db.execute("UPDATE bitrix_recording_events SET notify_state='uncertain' WHERE notify_state='sending'")
        db.execute("""CREATE TABLE IF NOT EXISTS bitrix_review_editors (
            material_id TEXT PRIMARY KEY, uid TEXT NOT NULL, share_id INTEGER NOT NULL)""")


def availability(user, account):
    if not enabled():
        return "интеграция с Битрикс24 ещё не настроена"
    try:
        profile = _profile()
        _endpoint(profile["url"])
    except (OSError, ValueError, identity.IdentityError):
        return "вебхук недоступен на сервере"
    if not _matches(profile, user, account):
        return "управление автозаписью доступно назначенному администратору"
    from speaker_diarization import model_available
    if not model_available():
        return "модель диаризации ещё не установлена"
    return ""


def _matches(profile, user, account):
    server = account.base.rstrip("/")
    return (str(user) == str(profile["user"]) and account.uid == profile["uid"]
            and server == profile.get("server", server))


def is_enabled_for(user, account):
    with store._connect() as db:
        return bool(db.execute("""SELECT 1 FROM bitrix_recording_preferences
            WHERE telegram_id=? AND server=? AND uid=?""",
            (user, account.base.rstrip("/"), account.uid)).fetchone())


def set_enabled(user, account, active):
    if reason := availability(user, account):
        raise ValueError(f"Автозапись Битрикс24 недоступна: {reason}.")
    key = (user, account.base.rstrip("/"), account.uid)
    with store._connect() as db:
        if active:
            db.execute("INSERT OR IGNORE INTO bitrix_recording_preferences VALUES(?,?,?)", key)
        else:
            db.execute("DELETE FROM bitrix_recording_preferences WHERE telegram_id=? AND server=? AND uid=?", key)


def owns_summary(item):
    import automatic_summary
    return (not item.get("capture_partial") and item["generation_state"] == "ready"
            and (automatic_summary.owns(item) or enabled() and is_recording(item["id"])))


async def start_due(allowed, now):
    if not enabled():
        return
    profile = _profile()
    user = int(profile["user"])
    from admin_login import admins
    if user not in allowed() or user not in admins():
        return
    with identity.acting_as(user):
        account = identity.credentials()
        if availability(user, account) or not is_enabled_for(user, account):
            return
        current = await identity.validate_current()
        if (current.base.rstrip("/"), current.uid) != (account.base.rstrip("/"), account.uid):
            return
        day = now.astimezone(MOSCOW).date()
        # Invitations appear in the participant's user calendar, including copies
        # originating in another person's/group/company calendar. Do not filter sections.
        params = {"type": "user", "ownerId": OWNER,
                  "from": (day - timedelta(days=1)).isoformat(), "to": (day + timedelta(days=1)).isoformat()}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as session:
            async with session.post(_endpoint(profile["url"]), json=params, allow_redirects=False) as response:
                if response.status != 200:
                    logging.warning("Bitrix calendar returned HTTP %d", response.status)
                    return
                payload = await response.json()
        events = payload.get("result")
        if not isinstance(events, list):
            logging.warning("Bitrix calendar response has no event list")
            return
        for event in events:
            if not isinstance(event, dict) or not (due := due_event(event, now)):
                continue
            key, url, title, meeting = due
            try:
                recording, _ = await telemost_jobs.auto_start(user, url, key, title=title, bitrix_meeting=meeting)
                import bitrix_self
                bitrix_self.bind_calendar_recording(recording, title, url, meeting)
            except ValueError:
                logging.warning("Bitrix recording could not start")


def is_recording(material_id):
    with store._connect() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='telemost_inputs'").fetchone():
            return False
        row = db.execute("""SELECT i.receipt_key FROM telemost_jobs j JOIN telemost_inputs i ON j.id=i.run_id
            WHERE j.material_id=? ORDER BY i.rowid LIMIT 1""", (material_id,)).fetchone()
    return bool(row and row[0].startswith(RECEIPT_PREFIX))


def ready_protocols(user, account):
    with store._connect() as db:
        return db.execute("""SELECT m.* FROM materials m
            JOIN media_jobs media ON media.material_id=m.id AND media.state='done'
            JOIN telemost_jobs j ON j.material_id=m.id
            WHERE m.user_id=? AND j.server=? AND j.actor_uid=?
            AND m.status='passed' AND m.generation_state='ready'
            AND m.cloud_saved=1 AND m.cloud_access=1 AND m.capture_partial=0
            AND (SELECT i.receipt_key FROM telemost_inputs i WHERE i.run_id=j.id
                 ORDER BY i.rowid LIMIT 1) LIKE 'bitrix:%'
            ORDER BY m.created_at LIMIT 5""", (user, account.base.rstrip("/"), account.uid)).fetchall()


async def generate_ready(backend, bot):
    if not enabled():
        return
    from media_runner import Messenger
    from material_ui import can_prepare_protocol

    profile = _profile()
    user = int(profile["user"])
    if user not in backend.allowed_user_ids():
        return
    with identity.acting_as(user):
        local = identity.credentials()
        if not _matches(profile, user, local):
            return
        rows = ready_protocols(user, local)
        if not rows:
            return
        await identity.validate_current()
        for row in rows:
            material = dict(row)
            if not can_prepare_protocol(material):
                continue
            channel = Messenger(bot, 0)
            try:
                claimed = store.claim_generation(material["id"], user, store.generation_version(material),claim_prefix='auto:summary:')
            except store.MaterialNeedsLocalReview:
                await channel.answer("Автосуммаризация приостановлена: в расшифровке остались чувствительные данные.")
                continue
            if claimed:
                await backend.generate_protocol(claimed, channel)


async def serve_schedule(allowed):
    while True:
        try:
            async with asyncio.timeout(20):
                await start_due(allowed, datetime.now(timezone.utc))
        except Exception as exc:
            logging.warning("Bitrix schedule unavailable (%s)", type(exc).__name__)
        await asyncio.sleep(15)


async def serve_protocols(backend, bot, *, generation=True):
    from bitrix_notifications import notify_ready

    while True:
        try:
            import automatic_summary
            if generation:
                await automatic_summary.generate_ready(backend, bot)
                await generate_ready(backend, bot)
            await notify_ready(backend.allowed_user_ids, bot)
        except Exception as exc:
            logging.warning("Bitrix automatic summary unavailable (%s)", type(exc).__name__)
        await asyncio.sleep(3)
