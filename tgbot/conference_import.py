"""Explicitly associate a native Talk recording file with a saved project session."""
from datetime import datetime
import hashlib
import json
import os
import secrets
from zoneinfo import ZoneInfo

import conference_workflow as flow
import identity
import media_jobs as jobs
from media_limits import safe_filename
import talk_recording_files as files
import workflow_store as store

KIND = "conference_import"
SOURCE = "talk-recording"


def initialize():
    with store._connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS conference_imports(
            material_id TEXT PRIMARY KEY REFERENCES materials(id),
            session_id TEXT NOT NULL UNIQUE REFERENCES conference_sessions(id),
            server TEXT NOT NULL, actor_uid TEXT NOT NULL, file_id INTEGER NOT NULL,
            etag TEXT NOT NULL, size INTEGER NOT NULL, project_name TEXT NOT NULL DEFAULT '',
            UNIQUE(server,actor_uid,file_id))""")
        columns = {row[1] for row in db.execute("PRAGMA table_info(conference_imports)")}
        if "project_name" not in columns:
            db.execute("ALTER TABLE conference_imports ADD COLUMN project_name TEXT NOT NULL DEFAULT ''")


def existing(user, ident):
    saved = flow.own_session(user, ident)
    with store._connect() as db:
        row = db.execute("SELECT material_id FROM conference_imports WHERE session_id=?", (saved["id"],)).fetchone()
        return row[0] if row else None


async def pending(user, ident):
    state = await flow.refresh(user, ident)
    if state["run"]["phase"] != "awaiting_file":
        raise ValueError("Сначала дождитесь окончания записи и обновите её статус.")
    return state


async def choices(user, ident):
    state = await pending(user, ident)
    return state, await files.notices(state["run"])


async def preview(user, ident, notice_id):
    state = await pending(user, ident)
    if existing(user, ident):
        raise ValueError("У этой записи уже есть материал. Откройте её статус.")
    saved = state["run"]
    notice = await files.selected_notice(saved, notice_id)
    file = await files.file_version(notice["file_id"])
    return {"session_id": ident, "uid": saved["actor_uid"], "server": saved["server"],
            "board": state["board"], "room_id": saved["room_id"], "call_start": saved["call_start"],
            "room_title": state["room"]["title"],
            "notice_id": notice_id, "published_at": notice["published_at"],
            "file": {key: file[key] for key in ("file_id", "etag", "size", "name")}}


def resource(value):
    return {"type": "talk_recording_file", "server": value["server"],
            "uid": value["uid"], "file_id": value["file"]["file_id"]}


async def stage(user, ident, notice_id):
    value = await preview(user, ident, notice_id)
    token = store.stage_object_action(user, KIND, resource(value), value)
    if not token:
        raise ValueError("Импорт этой записи уже проверяется. Откройте её статус.")
    return token, value


async def enqueue(user, chat_id, claimed, token, *, cabinet=False):
    if claimed["kind"] != KIND or chat_id != user:
        raise ValueError("Импорт доступен только в личном чате владельца.")
    value = claimed["value"]
    current = await preview(user, value["session_id"], value["notice_id"])
    if current != value or claimed["resource"] != resource(current):
        raise ValueError("Запись, проект или права изменились. Откройте новый предпросмотр.")
    file = value["file"]
    zone = ZoneInfo(os.getenv("MEETING_TIMEZONE", "Europe/Moscow"))
    stamp = datetime.now(zone).strftime("%Y-%m-%d_%H-%M-%S") + "_" + secrets.token_hex(3)
    key = hashlib.sha256(json.dumps(resource(value), sort_keys=True).encode()).hexdigest()
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        action = db.execute("""SELECT resource_json,value_json FROM object_actions
            WHERE token=? AND user_id=? AND kind=? AND phase='running'""", (token, user, KIND)).fetchone()
        if (not action or json.loads(action["resource_json"]) != claimed["resource"]
                or json.loads(action["value_json"]) != value):
            raise ValueError("Подтверждение импорта больше не действует.")
        saved = db.execute("""SELECT 1 FROM conference_sessions WHERE id=? AND user_id=? AND server=?
            AND actor_uid=? AND phase='awaiting_file' AND room_id=? AND call_start=? AND board_id=?""",
            (value["session_id"], user, value["server"], value["uid"], value["room_id"],
             value["call_start"], value["board"]["id"])).fetchone()
        if not saved or db.execute("""SELECT 1 FROM conference_imports WHERE session_id=?
            OR (server=? AND actor_uid=? AND file_id=?)""",
            (value["session_id"], value["server"], value["uid"], file["file_id"])).fetchone():
            raise ValueError("У записи уже есть материал или её состояние изменилось.")
        job, created = jobs.enqueue(user, submission_key="talk:" + key, chat_id=0 if cabinet else chat_id, file_id=SOURCE,
            file_size=file["size"], source_name=file["name"], kind="meeting", original_filename=file["name"],
            stamp=stamp, recording_target=stamp + "_" + safe_filename(file["name"]), connection=db,
            clear_input=not cabinet)
        if not created:
            raise ValueError("Файл уже поставлен в очередь.")
        db.execute("""INSERT INTO conference_imports
            (material_id,session_id,server,actor_uid,file_id,etag,size,project_name)
            VALUES(?,?,?,?,?,?,?,?)""",
            (job["material_id"], value["session_id"], value["server"], value["uid"],
             file["file_id"], file["etag"], file["size"], str(value["board"].get("title") or "").strip()))
        db.execute("UPDATE object_actions SET phase='done' WHERE token=?", (token,))
    return job


async def source(job):
    with store._connect() as db:
        row = db.execute("SELECT * FROM conference_imports WHERE material_id=?", (job["material_id"],)).fetchone()
    actor = identity.credentials()
    if not row or row["server"] != actor.base.rstrip("/") or row["actor_uid"] != actor.uid:
        raise ValueError("Доступ к исходной записи Talk не подтверждён.")
    await pending(job["user_id"], row["session_id"])
    version = await files.file_version(row["file_id"])
    if any(row[key] != version[key] for key in ("etag", "size")):
        raise ValueError("Запись изменилась после подтверждения.")
    return dict(row)


def recover():
    # Enqueue and action completion share one transaction, so interrupted imports never
    # have an unknown external result.
    with store._connect() as db:
        db.execute("UPDATE object_actions SET phase='cancelled' WHERE kind=? AND phase IN ('running','attention')",
                   (KIND,))
