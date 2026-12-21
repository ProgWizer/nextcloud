"""Start recordings from explicitly enabled personal Nextcloud calendars."""
import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import logging
from zoneinfo import ZoneInfo

import calendar_read
import identity
import nextcloud_objects as nc
import telemost_jobs
import workflow_store as store


def initialize():
    with store._connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS telemost_schedule (
            user_id INTEGER PRIMARY KEY, server TEXT NOT NULL, uid TEXT NOT NULL)""")


def set_enabled(user, account, enabled):
    with store._connect() as db:
        if enabled:
            db.execute("INSERT OR REPLACE INTO telemost_schedule VALUES(?,?,?)",
                       (user, account.base.rstrip("/"), account.uid))
        else:
            db.execute("DELETE FROM telemost_schedule WHERE user_id=?", (user,))


def is_enabled(user, account):
    with store._connect() as db:
        return bool(db.execute("SELECT 1 FROM telemost_schedule WHERE user_id=? AND server=? AND uid=?",
                               (user, account.base.rstrip("/"), account.uid)).fetchone())


async def start_due(row, now):
    user = row["user_id"]
    with identity.acting_as(user):
        actor = await identity.validate_current()
        if (actor.base.rstrip("/"), actor.uid) != (row["server"], row["uid"]):
            return
        calendars = await nc.list_calendars(include_readonly=True)
        selected = calendar_read.preferences(user)["calendars"]
        for calendar in calendars:
            if calendar["read_only"] or (selected is not None and calendar["url_path"] not in selected):
                continue
            try:
                events = await calendar_read.read_calendar(
                    calendar, now - timedelta(minutes=2), now + timedelta(minutes=1),
                    ZoneInfo("Europe/Moscow"), for_recording=True)
                for event in events:
                    if (event["private"] or event["all_day"] or len(event["recording_links"]) != 1
                            or not now - timedelta(minutes=2) <= event["start"] <= now):
                        continue
                    occurrence = event["instance"] or ""
                    key = hashlib.sha256(f'{user}\n{event["uid"]}\n{occurrence}'.encode()).hexdigest()
                    await telemost_jobs.auto_start(user, event["recording_links"][0], "calendar:" + key,
                                                  title=event["title"])
            except (ValueError, nc.NextcloudError) as exc:
                logging.warning("Calendar recording deferred (%s)", type(exc).__name__)


async def serve(allowed):
    while True:
        with store._connect() as db:
            rows = [dict(row) for row in db.execute("SELECT * FROM telemost_schedule")]
        now = datetime.now(timezone.utc)
        for row in rows:
            if row["user_id"] not in allowed():
                continue
            try:
                async with asyncio.timeout(20):
                    await start_due(row, now)
            except Exception as exc:
                logging.warning("Calendar schedule unavailable (%s)", type(exc).__name__)
        await asyncio.sleep(20)
