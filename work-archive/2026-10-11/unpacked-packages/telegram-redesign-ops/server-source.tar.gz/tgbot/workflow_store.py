"""Durable, user-owned review queue for GPT meeting drafts.

No Nextcloud object is created by this module. A confirmed item is claimed in
SQLite before the external write; uncertain outcomes stay blocked to avoid a
duplicate card/page/event after a timeout or container restart.
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path


def database_path() -> Path:
    return Path(os.getenv("REVIEW_DB_PATH", "/state/reviews.sqlite3"))


@contextmanager
def _connect():
    path = database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=10000")
    connection.execute("PRAGMA foreign_keys=ON")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def initialize() -> None:
    with _connect() as connection:
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS drafts (
                id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                source_name TEXT NOT NULL,
                source_recording_name TEXT NOT NULL DEFAULT '',
                approved_text TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS items (
                id TEXT PRIMARY KEY,
                draft_id TEXT NOT NULL REFERENCES drafts(id),
                kind TEXT NOT NULL CHECK(kind IN ('task', 'wiki', 'event')),
                position INTEGER NOT NULL,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK(status IN ('pending', 'publishing', 'done', 'rejected', 'attention')),
                resource_url TEXT,
                error_hint TEXT,
                updated_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS items_by_draft ON items(draft_id, position);
            CREATE TABLE IF NOT EXISTS edit_requests (
                user_id INTEGER PRIMARY KEY,
                item_id TEXT NOT NULL REFERENCES items(id),
                field TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS api_approvals (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                source_name TEXT NOT NULL,
                source_recording_name TEXT NOT NULL DEFAULT '',
                approved_text TEXT NOT NULL,
                mode TEXT NOT NULL CHECK(mode IN ('meeting', 'task')),
                created_at INTEGER NOT NULL,
                consumed_at INTEGER
            );
            CREATE INDEX IF NOT EXISTS approvals_by_user ON api_approvals(user_id, created_at);
            CREATE TABLE IF NOT EXISTS processing_metrics (
                audio_seconds REAL NOT NULL,
                wall_seconds REAL NOT NULL,
                created_at INTEGER NOT NULL
            );
        """)
        for table in ("drafts", "api_approvals"):
            columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            if "source_recording_name" not in columns:
                connection.execute(
                    f"ALTER TABLE {table} ADD COLUMN source_recording_name TEXT NOT NULL DEFAULT ''"
                )


def _id() -> str:
    return secrets.token_urlsafe(9)


def save_api_approval(user_id: int, source_name: str, approved_text: str,
                      mode: str = "meeting", ttl_seconds: int = 24 * 3600,
                      source_recording_name: str | None = None) -> str:
    if mode not in {"meeting", "task"} or not approved_text.strip():
        raise ValueError("Некорректная проверенная копия")
    token = _id()
    now = int(time.time())
    with _connect() as connection:
        connection.execute("DELETE FROM api_approvals WHERE created_at<? OR consumed_at IS NOT NULL",
                           (now - ttl_seconds,))
        connection.execute("""
            INSERT INTO api_approvals(token,user_id,source_name,source_recording_name,approved_text,mode,created_at)
            VALUES(?,?,?,?,?,?,?)
        """, (token, user_id, source_name[:255], (source_recording_name or "")[:255],
              approved_text, mode, now))
    return token


def consume_api_approval(token: str, user_id: int,
                         ttl_seconds: int = 24 * 3600) -> dict | None:
    """Claim a cloud request once, including across restarts and double clicks."""
    now = int(time.time())
    with _connect() as connection:
        row = connection.execute("""
            SELECT source_name,source_recording_name,approved_text,mode FROM api_approvals
            WHERE token=? AND user_id=? AND consumed_at IS NULL AND created_at>=?
        """, (token, user_id, now - ttl_seconds)).fetchone()
        if not row:
            return None
        changed = connection.execute("""
            UPDATE api_approvals SET consumed_at=?
            WHERE token=? AND user_id=? AND consumed_at IS NULL
        """, (now, token, user_id))
        return dict(row) if changed.rowcount == 1 else None


def save_draft(user_id: int, source_name: str, approved_text: str, draft: dict,
               source_recording_name: str | None = None) -> str:
    """Persist the reviewed copy and proposed objects, without publishing any."""
    if not approved_text.strip():
        raise ValueError("Пустая проверенная копия")
    draft_id = _id()
    now = int(time.time())
    candidates: list[tuple[str, int, dict]] = []
    for index, task in enumerate(draft.get("tasks", [])):
        if isinstance(task, dict):
            candidates.append(("task", index, {
                **task,
                "board_id": None,
                "board_name": None,
                "stack_id": None,
                "stack_name": None,
                "assignee_uid": None,
                "assignee_custom": None,
                "assignee_resolved": not bool(task.get("assignee")),
            }))
    wiki = draft.get("wiki_draft")
    if isinstance(wiki, dict) and (wiki.get("title") or wiki.get("body")):
        candidates.append(("wiki", 0, {**wiki, "collective_id": None, "collective_name": None}))
    for index, event in enumerate(draft.get("calendar_events", [])):
        if isinstance(event, dict):
            candidates.append(("event", index, {**event, "calendar_url": None, "calendar_name": None}))
    if len(candidates) > 50:
        raise ValueError("Слишком много предложений в одном черновике")
    with _connect() as connection:
        connection.execute(
        "INSERT INTO drafts(id,user_id,source_name,source_recording_name,approved_text,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (draft_id, user_id, source_name[:255], (source_recording_name or "")[:255], approved_text, now),
        )
        for kind, position, payload in candidates:
            connection.execute(
                "INSERT INTO items(id,draft_id,kind,position,payload_json,updated_at) VALUES(?,?,?,?,?,?)",
                (_id(), draft_id, kind, position, json.dumps(payload, ensure_ascii=False), now),
            )
    return draft_id


def _item(row: sqlite3.Row) -> dict:
    result = dict(row)
    result["payload"] = json.loads(result.pop("payload_json"))
    return result


def get_item(item_id: str, user_id: int) -> dict | None:
    with _connect() as connection:
        row = connection.execute("""
            SELECT i.*, d.user_id, d.source_name, d.source_recording_name, d.approved_text
            FROM items i JOIN drafts d ON d.id=i.draft_id
            WHERE i.id=? AND d.user_id=?
        """, (item_id, user_id)).fetchone()
    return _item(row) if row else None


def list_items(draft_id: str, user_id: int) -> list[dict]:
    with _connect() as connection:
        rows = connection.execute("""
            SELECT i.*, d.user_id, d.source_name, d.source_recording_name, d.approved_text
            FROM items i JOIN drafts d ON d.id=i.draft_id
            WHERE d.id=? AND d.user_id=? ORDER BY i.kind, i.position
        """, (draft_id, user_id)).fetchall()
    return [_item(row) for row in rows]


def recent_drafts(user_id: int, limit: int = 10) -> list[dict]:
    with _connect() as connection:
        rows = connection.execute("""
            SELECT d.id, d.source_name, d.created_at,
                   count(i.id) AS item_count,
                   sum(CASE WHEN i.status='pending' THEN 1 ELSE 0 END) AS pending_count,
                   sum(CASE WHEN i.status='done' THEN 1 ELSE 0 END) AS done_count,
                   sum(CASE WHEN i.status='rejected' THEN 1 ELSE 0 END) AS rejected_count,
                   sum(CASE WHEN i.status='attention' THEN 1 ELSE 0 END) AS attention_count
            FROM drafts d LEFT JOIN items i ON i.draft_id=d.id
            WHERE d.user_id=? GROUP BY d.id ORDER BY d.created_at DESC LIMIT ?
        """, (user_id, limit)).fetchall()
    return [dict(row) for row in rows]


def change_payload(item_id: str, user_id: int, changes: dict) -> bool:
    item = get_item(item_id, user_id)
    if not item or item["status"] != "pending":
        return False
    payload = item["payload"]
    payload.update(changes)
    with _connect() as connection:
        cursor = connection.execute("""
            UPDATE items SET payload_json=?, updated_at=?
            WHERE id=? AND status='pending'
        """, (json.dumps(payload, ensure_ascii=False), int(time.time()), item_id))
        return cursor.rowcount == 1


def set_edit_request(user_id: int, item_id: str, field: str) -> None:
    with _connect() as connection:
        connection.execute("""
            INSERT INTO edit_requests(user_id,item_id,field,created_at) VALUES(?,?,?,?)
            ON CONFLICT(user_id) DO UPDATE SET
                item_id=excluded.item_id, field=excluded.field, created_at=excluded.created_at
        """, (user_id, item_id, field, int(time.time())))


def get_edit_request(user_id: int) -> dict | None:
    with _connect() as connection:
        row = connection.execute(
            "SELECT item_id,field,created_at FROM edit_requests WHERE user_id=?", (user_id,)
        ).fetchone()
    if row and int(time.time()) - row["created_at"] <= 900:
        return dict(row)
    clear_edit_request(user_id)
    return None


def clear_edit_request(user_id: int) -> None:
    with _connect() as connection:
        connection.execute("DELETE FROM edit_requests WHERE user_id=?", (user_id,))


def estimate_processing_seconds(audio_seconds: float) -> float | None:
    if audio_seconds <= 0:
        return None
    with _connect() as connection:
        rows = connection.execute(
            "SELECT wall_seconds,audio_seconds FROM processing_metrics ORDER BY created_at DESC LIMIT 20"
        ).fetchall()
    if not rows:
        return None
    ratios = [float(row["wall_seconds"]) / float(row["audio_seconds"])
              for row in rows if float(row["audio_seconds"]) > 0]
    return audio_seconds * (sum(ratios) / len(ratios)) if ratios else None


def record_processing_metric(audio_seconds: float, wall_seconds: float) -> None:
    if audio_seconds <= 0 or wall_seconds <= 0:
        return
    with _connect() as connection:
        connection.execute(
            "INSERT INTO processing_metrics(audio_seconds,wall_seconds,created_at) VALUES(?,?,?)",
            (audio_seconds, wall_seconds, int(time.time())),
        )
        connection.execute(
            "DELETE FROM processing_metrics WHERE rowid NOT IN "
            "(SELECT rowid FROM processing_metrics ORDER BY created_at DESC LIMIT 100)"
        )


def reject_item(item_id: str, user_id: int) -> bool:
    item = get_item(item_id, user_id)
    if not item:
        return False
    with _connect() as connection:
        cursor = connection.execute(
            "UPDATE items SET status='rejected',updated_at=? WHERE id=? AND status='pending'",
            (int(time.time()), item_id),
        )
        return cursor.rowcount == 1


def claim_publish(item_id: str, user_id: int) -> bool:
    """Atomic one-time claim; a crash leaves 'publishing' for manual inspection."""
    with _connect() as connection:
        cursor = connection.execute("""
            UPDATE items SET status='publishing',updated_at=?
            WHERE id=? AND status='pending'
              AND draft_id IN (SELECT id FROM drafts WHERE user_id=?)
        """, (int(time.time()), item_id, user_id))
        return cursor.rowcount == 1


def complete_publish(item_id: str, resource_url: str) -> None:
    with _connect() as connection:
        connection.execute("""
            UPDATE items SET status='done',resource_url=?,updated_at=?
            WHERE id=? AND status='publishing'
        """, (resource_url, int(time.time()), item_id))


def mark_attention(item_id: str, hint: str, resource_url: str | None = None) -> None:
    with _connect() as connection:
        connection.execute("""
            UPDATE items SET status='attention',error_hint=?,resource_url=?,updated_at=?
            WHERE id=? AND status='publishing'
        """, (hint[:250], resource_url, int(time.time()), item_id))


def citation_valid(item: dict) -> bool:
    if item["kind"] not in {"task", "event"}:
        return True
    quote = str(item["payload"].get("evidence_quote") or "").strip()
    timecode = str(item["payload"].get("timecode") or "").strip()
    return bool(quote and timecode and any(
        quote in line and timecode in line
        for line in item["approved_text"].splitlines()
    ))
