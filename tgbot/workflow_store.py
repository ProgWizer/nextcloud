"""Durable, user-owned review queue for GPT meeting drafts.

No Nextcloud object is created by this module. A confirmed item is claimed in
SQLite before the external write; uncertain outcomes stay blocked to avoid a
duplicate card/page/event after a timeout or container restart.
"""

from __future__ import annotations

import json
import hashlib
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
            CREATE TABLE IF NOT EXISTS materials (
                id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                source_name TEXT NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN ('meeting','voice_card','text_card')),
                status TEXT NOT NULL DEFAULT 'received',
                raw_text TEXT NOT NULL DEFAULT '',
                checked_text TEXT NOT NULL DEFAULT '',
                policy_hash TEXT,
                duration REAL,
                failure_stage TEXT,
                cloud_saved INTEGER NOT NULL DEFAULT 0,
                generation_state TEXT NOT NULL DEFAULT 'ready'
                    CHECK(generation_state IN ('ready','generating','done','attention')),
                draft_id TEXT REFERENCES drafts(id),
                protocol_text TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS materials_by_owner ON materials(user_id,created_at);
            CREATE TABLE IF NOT EXISTS media_jobs (
                material_id TEXT PRIMARY KEY REFERENCES materials(id),
                user_id INTEGER NOT NULL,
                submission_key TEXT NOT NULL UNIQUE,
                chat_id INTEGER NOT NULL,
                status_message_id INTEGER,
                file_id TEXT NOT NULL,
                file_size INTEGER,
                source_recording_name TEXT NOT NULL DEFAULT '',
                original_filename TEXT NOT NULL,
                stamp TEXT NOT NULL,
                recording_target TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'queued'
                    CHECK(state IN ('queued','running','done','failed','paused')),
                phase TEXT NOT NULL DEFAULT 'download',
                attempts INTEGER NOT NULL DEFAULT 0,
                claim_token TEXT,
                transcript_json TEXT,
                checked_status TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS media_jobs_pending ON media_jobs(state,created_at);
            CREATE TABLE IF NOT EXISTS input_modes (
                user_id INTEGER PRIMARY KEY,
                mode TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS text_receipts (
                submission_key TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                material_id TEXT NOT NULL UNIQUE REFERENCES materials(id)
            );
            CREATE TABLE IF NOT EXISTS telegram_receipts (
                receipt_key TEXT PRIMARY KEY,
                bot_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                payload_json TEXT,
                phase TEXT NOT NULL DEFAULT 'pending',
                replay_safe INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS telegram_receipts_pending ON telegram_receipts(bot_id,phase);
            CREATE INDEX IF NOT EXISTS telegram_receipts_owner ON telegram_receipts(user_id,phase,created_at);
            CREATE TABLE IF NOT EXISTS pending_uploads (
                id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                file_id TEXT NOT NULL,
                filename TEXT NOT NULL,
                file_size INTEGER,
                claimed INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS object_choices (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                item_id TEXT NOT NULL REFERENCES items(id),
                kind TEXT NOT NULL,
                value_json TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS object_actions (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                resource_json TEXT NOT NULL,
                value_json TEXT NOT NULL,
                phase TEXT NOT NULL DEFAULT 'ready',
                created_at INTEGER NOT NULL
            );
        """)
        item_columns = {row['name'] for row in connection.execute('PRAGMA table_info(items)')}
        upload_columns = {row['name'] for row in connection.execute('PRAGMA table_info(pending_uploads)')}
        if 'submission_key' not in upload_columns:
            connection.execute('ALTER TABLE pending_uploads ADD COLUMN submission_key TEXT')
        if 'source_sent_at' not in upload_columns:
            connection.execute('ALTER TABLE pending_uploads ADD COLUMN source_sent_at INTEGER')
        connection.execute('CREATE UNIQUE INDEX IF NOT EXISTS pending_upload_receipt ON pending_uploads(submission_key) WHERE submission_key IS NOT NULL')
        if 'deleted_at' not in item_columns:
            connection.execute('ALTER TABLE items ADD COLUMN deleted_at INTEGER')
        columns = {row['name'] for row in connection.execute('PRAGMA table_info(drafts)')}
        if 'source_kind' not in columns:
            connection.execute("ALTER TABLE drafts ADD COLUMN source_kind TEXT NOT NULL DEFAULT 'meeting'")
        edit_columns = {row['name'] for row in connection.execute('PRAGMA table_info(edit_requests)')}
        for name in ('value_json', 'confirmation_token'):
            if name not in edit_columns:
                connection.execute(f'ALTER TABLE edit_requests ADD COLUMN {name} TEXT')
        material_columns = {row['name'] for row in connection.execute('PRAGMA table_info(materials)')}
        if 'text_intent' not in material_columns:
            connection.execute("ALTER TABLE materials ADD COLUMN text_intent TEXT NOT NULL DEFAULT 'task'")
        if 'failure_stage' not in material_columns:
            connection.execute('ALTER TABLE materials ADD COLUMN failure_stage TEXT')
        if 'generation_nonce' not in material_columns:
            connection.execute('ALTER TABLE materials ADD COLUMN generation_nonce TEXT')
        if 'cloud_access' not in material_columns:
            connection.execute('ALTER TABLE materials ADD COLUMN cloud_access INTEGER NOT NULL DEFAULT 0')
        if 'capture_partial' not in material_columns:
            connection.execute('ALTER TABLE materials ADD COLUMN capture_partial INTEGER NOT NULL DEFAULT 0')
        if 'capture_reason' not in material_columns:
            connection.execute('ALTER TABLE materials ADD COLUMN capture_reason TEXT')
        if 'storage_folder' not in material_columns:
            connection.execute("ALTER TABLE materials ADD COLUMN storage_folder TEXT NOT NULL DEFAULT ''")
        for name in ('recording_name','transcript_name','checked_name'):
            if name not in material_columns:
                connection.execute(f"ALTER TABLE materials ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
        for table in ("drafts", "api_approvals"):
            columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            if "source_recording_name" not in columns:
                connection.execute(
                    f"ALTER TABLE {table} ADD COLUMN source_recording_name TEXT NOT NULL DEFAULT ''"
                )


    from material_checks import initialize as initialize_checks
    initialize_checks()
    from task_index import initialize as initialize_tasks
    initialize_tasks()
    from task_metadata_store import initialize as initialize_task_metadata
    initialize_task_metadata()
    from identity import initialize as initialize_identities
    initialize_identities()
    from personal_tasks import initialize as initialize_personal_tasks
    initialize_personal_tasks()
    from calendar_read import initialize as initialize_calendar
    initialize_calendar()
    from wiki_ui import initialize as initialize_wiki_questions
    initialize_wiki_questions()
    from project_history import initialize as initialize_project_history
    initialize_project_history()
    from history_ui import initialize as initialize_history_ui
    initialize_history_ui()
    from project_reports import initialize as initialize_project_reports
    initialize_project_reports()
    from project_summary import initialize as initialize_project_summary
    initialize_project_summary()
    from conference_workflow import initialize as initialize_conferences
    initialize_conferences()
    from conference_attendance import initialize as initialize_attendance
    initialize_attendance()
    from conference_import import initialize as initialize_import
    initialize_import()
    from telegram_receipts import initialize_keyboard
    initialize_keyboard()
    from project_recordings import initialize as initialize_project_recordings
    initialize_project_recordings()
    from project_wiki import initialize as initialize_project_wiki
    initialize_project_wiki()
    from bookstack_staging import initialize as initialize_bookstack_staging
    initialize_bookstack_staging()
    from project_file_access import initialize as initialize_project_file_access
    initialize_project_file_access()
    from meeting_storage import initialize as initialize_meeting_storage
    initialize_meeting_storage()
    from protocol_storage import initialize as initialize_protocol_storage
    initialize_protocol_storage()


def _id() -> str:
    return secrets.token_urlsafe(9)


def stage_object_action(user_id: int, kind: str, resource: dict, value: dict) -> str | None:
    key = json.dumps(resource, sort_keys=True, ensure_ascii=False)
    with _connect() as connection:
        connection.execute('BEGIN IMMEDIATE')
        if connection.execute("SELECT 1 FROM object_actions WHERE resource_json=? AND phase IN ('running','attention')",
                              (key,)).fetchone():
            return None
        connection.execute("UPDATE object_actions SET phase='cancelled' WHERE user_id=? AND resource_json=? AND phase='ready'", (user_id, key))
        token = _id()
        connection.execute('INSERT INTO object_actions VALUES (?,?,?,?,?,?,?)',
                           (token, user_id, kind, key, json.dumps(value, ensure_ascii=False), 'ready', int(time.time())))
    return token


def claim_object_action(token: str, user_id: int, *, accepted_kinds=None) -> dict | None:
    with _connect() as connection:
        connection.execute('BEGIN IMMEDIATE')
        row = connection.execute("SELECT * FROM object_actions WHERE token=? AND user_id=? AND phase='ready' AND created_at>=?",
                                 (token, user_id, int(time.time()) - 600)).fetchone()
        if not row or (accepted_kinds is not None and row['kind'] not in accepted_kinds):
            return None
        if connection.execute("SELECT 1 FROM object_actions WHERE resource_json=? AND phase IN ('running','attention')", (row['resource_json'],)).fetchone():
            return None
        connection.execute("UPDATE object_actions SET phase='running' WHERE token=?", (token,))
        connection.execute("UPDATE object_actions SET phase='cancelled' WHERE resource_json=? AND phase='ready'", (row['resource_json'],))
    result = dict(row)
    result['resource'] = json.loads(result.pop('resource_json'))
    result['value'] = json.loads(result.pop('value_json'))
    return result


def finish_object_action(token: str, phase: str) -> None:
    if phase not in {'done', 'attention', 'cancelled'}:
        raise ValueError('Unsupported action phase')
    with _connect() as connection:
        row = connection.execute("SELECT * FROM object_actions WHERE token=? AND phase='running'", (token,)).fetchone()
        if not row:
            return
        connection.execute('UPDATE object_actions SET phase=? WHERE token=?', (phase, token))
        value = json.loads(row['value_json'])
        if phase == 'done' and row['kind'] == 'delete' and value.get('item_id'):
            connection.execute('UPDATE items SET deleted_at=?,updated_at=? WHERE id=? AND draft_id IN (SELECT id FROM drafts WHERE user_id=?)',
                               (int(time.time()), int(time.time()), value['item_id'], row['user_id']))
        resource = json.loads(row['resource_json'])
        if phase == 'done' and row['kind'] == 'delete' and resource.get('type') == 'task':
            suffix = f"/board/{resource['board_id']}/card/{resource['card_id']}"
            connection.execute("UPDATE items SET deleted_at=?,updated_at=? WHERE kind='task' AND status='done' AND resource_url LIKE ?",
                               (int(time.time()), int(time.time()), '%' + suffix))


def cancel_object_action(token: str, user_id: int, *, accepted_kinds=None) -> bool:
    with _connect() as connection:
        if accepted_kinds is not None:
            row = connection.execute("SELECT kind FROM object_actions WHERE token=? AND user_id=?", (token, user_id)).fetchone()
            if not row or row["kind"] not in accepted_kinds:
                return False
        return connection.execute("UPDATE object_actions SET phase='cancelled' WHERE token=? AND user_id=? AND phase='ready'", (token, user_id)).rowcount == 1


def cancel_ready_actions(user_id: int) -> None:
    with _connect() as connection:
        connection.execute("UPDATE object_actions SET phase='cancelled' WHERE user_id=? AND phase='ready'", (user_id,))
        connection.execute("UPDATE task_role_sessions SET state='cancelled' WHERE user_id=? AND state='open'", (user_id,))
        connection.execute("DELETE FROM personal_task_inputs WHERE user_id=?", (user_id,))
        connection.execute("DELETE FROM calendar_inputs WHERE user_id=?", (user_id,))
        connection.execute("DELETE FROM wiki_inputs WHERE user_id=?", (user_id,))


def save_object_choice(item_id: str, user_id: int, kind: str, value: dict) -> str:
    """Bind a short callback token to the object shown, rather than a list index."""
    token, now = _id(), int(time.time())
    with _connect() as connection:
        owned = connection.execute('SELECT 1 FROM items i JOIN drafts d ON d.id=i.draft_id '
                                   "WHERE i.id=? AND d.user_id=? AND i.status='pending'", (item_id, user_id)).fetchone()
        if not owned:
            raise ValueError('Предложение недоступно')
        connection.execute('DELETE FROM object_choices WHERE created_at<?', (now - 3600,))
        connection.execute('INSERT INTO object_choices VALUES(?,?,?,?,?,?)',
                           (token, user_id, item_id, kind, json.dumps(value, ensure_ascii=False), now))
    return token


def consume_object_choice(token: str, item_id: str, user_id: int, kind: str) -> dict | None:
    with _connect() as connection:
        connection.execute('BEGIN IMMEDIATE')
        row = connection.execute('SELECT value_json FROM object_choices WHERE token=? AND item_id=? '
                                 'AND user_id=? AND kind=? AND created_at>=?',
                                 (token, item_id, user_id, kind, int(time.time()) - 3600)).fetchone()
        if not row:
            return None
        connection.execute('DELETE FROM object_choices WHERE token=?', (token,))
        return json.loads(row['value_json'])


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


def _draft_candidates(draft):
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
                "controllers": [],
                "controllers_confirmed": not bool(task.get("controller_names")),
            }))
    wiki = draft.get("wiki_draft")
    if isinstance(wiki, dict) and (wiki.get("title") or wiki.get("body")):
        candidates.append(("wiki", 0, {**wiki, "collective_id": None, "collective_name": None}))
    for index, event in enumerate(draft.get("calendar_events", [])):
        if isinstance(event, dict):
            candidates.append(("event", index, {**event, "calendar_url": None, "calendar_name": None}))
    if len(candidates) > 50:
        raise ValueError("Слишком много предложений в одном черновике")
    return candidates


def save_draft(user_id: int, source_name: str, approved_text: str, draft: dict,
               source_recording_name: str | None = None, *, source_kind: str = 'meeting',
               material_id: str | None = None) -> str:
    """Persist the reviewed copy and proposed objects, without publishing any."""
    if not approved_text.strip():
        raise ValueError("Пустая проверенная копия")
    draft_id = _id()
    now = int(time.time())
    candidates = _draft_candidates(draft)
    with _connect() as connection:
        if material_id is not None:
            connection.execute('BEGIN IMMEDIATE')
            material = connection.execute('SELECT draft_id,generation_state FROM materials WHERE id=? AND user_id=?',
                                          (material_id,user_id)).fetchone()
            if not material or material['generation_state'] != 'ready':
                raise ValueError('Материал недоступен для локального черновика')
            if material['draft_id']:
                return material['draft_id']
        connection.execute(
            "INSERT INTO drafts(id,user_id,source_name,source_recording_name,approved_text,created_at,source_kind) VALUES(?,?,?,?,?,?,?)",
            (draft_id,user_id,source_name[:255],(source_recording_name or "")[:255],approved_text,now,source_kind),
        )
        for kind, position, payload in candidates:
            connection.execute(
                "INSERT INTO items(id,draft_id,kind,position,payload_json,updated_at) VALUES(?,?,?,?,?,?)",
                (_id(), draft_id, kind, position, json.dumps(payload, ensure_ascii=False), now),
            )
        if material_id is not None:
            connection.execute('UPDATE materials SET draft_id=?,updated_at=? WHERE id=? AND user_id=?',
                               (draft_id,now,material_id,user_id))
    return draft_id


def change_task_controllers(item_id, user_id, expected_version, controllers):
    import task_index
    import task_schema
    controllers = task_schema.people(controllers)
    with _connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("""SELECT i.payload_json FROM items i JOIN drafts d ON d.id=i.draft_id
            WHERE i.id=? AND d.user_id=? AND i.kind='task' AND i.status='pending'""", (item_id, user_id)).fetchone()
        if not row:
            return False
        payload = json.loads(row["payload_json"])
        if task_index.version(payload) != expected_version:
            return False
        payload.update(controllers=controllers, controllers_confirmed=True)
        connection.execute("UPDATE items SET payload_json=?,updated_at=? WHERE id=?",
                           (json.dumps(payload, ensure_ascii=False), int(time.time()), item_id))
    return True


def _item(row: sqlite3.Row) -> dict:
    result = dict(row)
    result["payload"] = json.loads(result.pop("payload_json"))
    return result


def get_item(item_id: str, user_id: int) -> dict | None:
    with _connect() as connection:
        row = connection.execute("""
            SELECT i.*, d.user_id, d.source_name, d.source_recording_name, d.approved_text, d.source_kind,
                d.created_at AS draft_created_at,
                COALESCE((SELECT m.created_at FROM materials m WHERE m.draft_id=d.id AND m.user_id=d.user_id LIMIT 1),
                         d.created_at) AS source_received_at,
                (SELECT m.transcript_name FROM materials m WHERE m.draft_id=d.id AND m.user_id=d.user_id LIMIT 1)
                AS source_transcript_name
            FROM items i JOIN drafts d ON d.id=i.draft_id
            WHERE i.id=? AND d.user_id=?
        """, (item_id, user_id)).fetchone()
    return _item(row) if row else None


def list_items(draft_id: str, user_id: int) -> list[dict]:
    with _connect() as connection:
        rows = connection.execute("""
            SELECT i.*, d.user_id, d.source_name, d.source_recording_name, d.approved_text, d.source_kind,
                d.created_at AS draft_created_at,
                COALESCE((SELECT m.created_at FROM materials m WHERE m.draft_id=d.id AND m.user_id=d.user_id LIMIT 1),
                         d.created_at) AS source_received_at,
                (SELECT m.transcript_name FROM materials m WHERE m.draft_id=d.id AND m.user_id=d.user_id LIMIT 1)
                AS source_transcript_name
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


def change_payload(item_id: str, user_id: int, changes: dict, *, expected_payload=None) -> bool:
    with _connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("""SELECT i.payload_json FROM items i JOIN drafts d ON d.id=i.draft_id
                                    WHERE i.id=? AND d.user_id=? AND i.status='pending'""", (item_id, user_id)).fetchone()
        if not row:
            return False
        payload = json.loads(row["payload_json"])
        if expected_payload is not None and payload != expected_payload:
            return False
        payload.update(changes)
        if 'due_date' in changes:
            payload.update(due_date_error=changes.get('due_date_error'), due_date_origin=changes.get('due_date_origin', 'user'))
        cursor = connection.execute("""
            UPDATE items SET payload_json=?, updated_at=?
            WHERE id=? AND status='pending'
        """, (json.dumps(payload, ensure_ascii=False), int(time.time()), item_id))
        return cursor.rowcount == 1


def set_edit_request(user_id: int, item_id: str, field: str) -> None:
    from miniapp_tools import cabinet_input
    scope = cabinet_input.get()
    if scope is not None:
        item = get_item(item_id, user_id)
        if item and item["status"] == "pending":
            scope["edit"] = {"user_id": user_id, "item_id": item_id, "field": field,
                             "value_json": None, "confirmation_token": None, "payload": item["payload"]}
        return
    import personal_tasks
    personal_tasks.clear_input(user_id)
    import calendar_read
    calendar_read.clear_input(user_id)
    import wiki_ui
    wiki_ui.clear_input(user_id)
    with _connect() as connection:
        connection.execute("""
            INSERT INTO edit_requests(user_id,item_id,field,created_at) VALUES(?,?,?,?)
            ON CONFLICT(user_id) DO UPDATE SET
                item_id=excluded.item_id, field=excluded.field, created_at=excluded.created_at,
                value_json=NULL, confirmation_token=NULL
        """, (user_id, item_id, field, int(time.time())))


def get_edit_request(user_id: int) -> dict | None:
    from miniapp_tools import cabinet_input
    scope = cabinet_input.get()
    if scope is not None:
        value = scope.get("edit")
        return value if value and value["user_id"] == user_id else None
    with _connect() as connection:
        row = connection.execute(
            "SELECT item_id,field,created_at,value_json,confirmation_token FROM edit_requests WHERE user_id=?", (user_id,)
        ).fetchone()
    if row and int(time.time()) - row["created_at"] <= 900:
        return dict(row)
    clear_edit_request(user_id)
    return None


def clear_edit_request(user_id: int) -> None:
    from miniapp_tools import cabinet_input
    scope = cabinet_input.get()
    if scope is not None:
        if get_edit_request(user_id):
            scope.pop("edit", None)
        return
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


def stage_edit_value(user_id: int, item_id: str, value) -> str | None:
    token = _id()
    from miniapp_tools import cabinet_input
    if cabinet_input.get() is not None:
        pending = get_edit_request(user_id)
        item = get_item(item_id, user_id)
        if not pending or pending["item_id"] != item_id or not item or item["status"] != "pending":
            return None
        if item["payload"] != pending["payload"]:
            clear_edit_request(user_id)
            return None
        pending.update(value_json=json.dumps(value, ensure_ascii=False), confirmation_token=token)
        return token
    with _connect() as connection:
        cursor = connection.execute('''UPDATE edit_requests SET value_json=?, confirmation_token=?
            WHERE user_id=? AND item_id=? AND created_at>=?
            AND item_id IN (SELECT i.id FROM items i JOIN drafts d ON d.id=i.draft_id
                           WHERE d.user_id=? AND i.status='pending')''',
            (json.dumps(value, ensure_ascii=False), token, user_id, item_id, int(time.time())-900, user_id))
    return token if cursor.rowcount == 1 else None


def commit_edit(user_id: int, item_id: str, token: str) -> bool:
    """Apply only the latest preview, once, to its owner's pending item."""
    from miniapp_tools import cabinet_input
    scope = cabinet_input.get()
    with _connect() as connection:
        connection.execute('BEGIN IMMEDIATE')
        if scope is None:
            row = connection.execute('''SELECT e.field,e.value_json,i.payload_json,i.kind
                FROM edit_requests e JOIN items i ON i.id=e.item_id JOIN drafts d ON d.id=i.draft_id
                WHERE e.user_id=? AND e.item_id=? AND e.confirmation_token=? AND e.value_json IS NOT NULL
                AND e.created_at>=? AND d.user_id=? AND i.status='pending' ''',
                (user_id, item_id, token, int(time.time())-900, user_id)).fetchone()
        else:
            pending = get_edit_request(user_id)
            current = connection.execute("""SELECT i.payload_json,i.kind FROM items i JOIN drafts d ON d.id=i.draft_id
                WHERE i.id=? AND d.user_id=? AND i.status='pending'""", (item_id, user_id)).fetchone()
            if (not pending or pending["item_id"] != item_id or pending["confirmation_token"] != token
                    or pending["value_json"] is None or not current
                    or pending["payload"] != json.loads(current["payload_json"])):
                return False
            row = {**pending, **dict(current)}
        if not row:
            return False
        payload = json.loads(row['payload_json'])
        payload[row['field']] = json.loads(row['value_json'])
        if row['kind'] == 'event':
            from event_draft import edit
            payload = edit(payload, row['field'], json.loads(row['value_json']))
        if row['field'] == 'due_date':
            payload.update(due_date_error=None, due_date_origin='user')
        connection.execute('UPDATE items SET payload_json=?,updated_at=? WHERE id=?',
                           (json.dumps(payload, ensure_ascii=False), int(time.time()), item_id))
        if scope is None:
            connection.execute('DELETE FROM edit_requests WHERE user_id=?', (user_id,))
        else:
            clear_edit_request(user_id)
    return True


def claim_special_edit(user_id: int, item_id: str, token: str, field: str):
    """Consume an explicit creation preview once without editing the article."""
    from miniapp_tools import cabinet_input
    if cabinet_input.get() is not None:
        pending, item = get_edit_request(user_id), get_item(item_id, user_id)
        if (not pending or not item or item["status"] != "pending" or item["payload"] != pending["payload"]
                or pending["item_id"] != item_id or pending["field"] != field
                or pending["confirmation_token"] != token or pending["value_json"] is None):
            return None
        clear_edit_request(user_id)
        return json.loads(pending["value_json"])
    with _connect() as connection:
        connection.execute('BEGIN IMMEDIATE')
        row = connection.execute('''SELECT e.value_json FROM edit_requests e
            JOIN items i ON i.id=e.item_id JOIN drafts d ON d.id=i.draft_id
            WHERE e.user_id=? AND e.item_id=? AND e.confirmation_token=? AND e.field=?
            AND e.created_at>=? AND d.user_id=? AND i.status='pending' AND e.value_json IS NOT NULL''',
            (user_id, item_id, token, field, int(time.time()) - 900, user_id)).fetchone()
        if not row:
            return None
        connection.execute('DELETE FROM edit_requests WHERE user_id=?', (user_id,))
        return json.loads(row['value_json'])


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


def claim_publish(item_id: str, user_id: int, *, expected_payload: dict | None = None) -> bool:
    """Atomic one-time claim; a crash leaves 'publishing' for manual inspection."""
    with _connect() as connection:
        if expected_payload is not None:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute('''SELECT i.payload_json FROM items i JOIN drafts d ON d.id=i.draft_id
                WHERE i.id=? AND d.user_id=? AND i.status='pending' ''', (item_id, user_id)).fetchone()
            if not row or json.loads(row['payload_json']) != expected_payload:
                return False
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


def release_unstarted_publish(item_id: str, user_id: int) -> None:
    """Release a claim when publication stopped before any remote write."""
    with _connect() as connection:
        connection.execute("""UPDATE items SET status='pending',updated_at=? WHERE id=? AND status='publishing'
            AND draft_id IN (SELECT id FROM drafts WHERE user_id=?)""", (int(time.time()),item_id,user_id))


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
    if item.get('source_kind') == 'text':
        return bool(quote and quote in item['approved_text'])
    return bool(quote and timecode and any(
        quote in line and timecode in line
        for line in item["approved_text"].splitlines()
    ))


def set_input_mode(user_id: int, mode: str | None) -> None:
    from miniapp_tools import cabinet_input
    scope = cabinet_input.get()
    if scope is not None:
        if mode is None:
            scope.pop("mode", None)
        else:
            scope["mode"] = mode
        return
    if mode not in {None, 'card', 'meeting', 'event', 'direction', 'telemost'}:
        import re
        if not re.fullmatch(r'(?:protocol-edit:[A-Za-z0-9_-]{12}:[0-9a-f]{64}:[0-9]{1,6}(?::transcript)?'
                            r'|protocol-replace:[A-Za-z0-9_-]{12}:[0-9a-f]{64})', mode):
            raise ValueError('Unknown input mode')
    with _connect() as connection:
        if mode is None:
            connection.execute('DELETE FROM input_modes WHERE user_id=?', (user_id,))
        else:
            connection.execute('INSERT INTO input_modes VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET mode=excluded.mode,created_at=excluded.created_at',
                               (user_id, mode, int(time.time())))


def get_input_mode(user_id: int) -> str | None:
    from miniapp_tools import cabinet_input
    scope = cabinet_input.get()
    if scope is not None:
        return scope.get("mode")
    with _connect() as connection:
        row = connection.execute('SELECT mode,created_at FROM input_modes WHERE user_id=?', (user_id,)).fetchone()
    return row['mode'] if row and time.time() - row['created_at'] < 3600 else None


def create_material(user_id: int, source_name: str, kind: str) -> str:
    material_id, now = _id(), int(time.time())
    with _connect() as connection:
        connection.execute('INSERT INTO materials(id,user_id,source_name,kind,created_at,updated_at) VALUES(?,?,?,?,?,?)',
                           (material_id,user_id,source_name[:255],kind,now,now))
    return material_id


def text_by_receipt(user_id: int, submission_key: str) -> dict | None:
    with _connect() as connection:
        row = connection.execute('SELECT material_id FROM text_receipts WHERE submission_key=? AND user_id=?',
                                 (submission_key,user_id)).fetchone()
    return get_material(row['material_id'],user_id) if row else None


def admit_text(user_id: int, submission_key: str, text: str, *, kind: str = 'text_card',
               received_at: int | None = None) -> tuple[dict,bool]:
    """Commit the original text and its Telegram identity in one transaction."""
    if kind not in {'text_card', 'text_event'}:
        raise ValueError('Unknown text kind')
    with _connect() as connection:
        connection.execute('BEGIN IMMEDIATE')
        previous = connection.execute('SELECT material_id FROM text_receipts WHERE submission_key=? AND user_id=?',
                                      (submission_key,user_id)).fetchone()
        if previous:
            ident,created = previous['material_id'],False
        else:
            ident,now,created = _id(),int(received_at if received_at is not None else time.time()),True
            connection.execute('''INSERT INTO materials(id,user_id,source_name,kind,status,raw_text,created_at,updated_at,text_intent)
                                  VALUES(?,?,?,'text_card','draft',?,?,?,?)''',
                               (ident,user_id,(('Событие: ' if kind == 'text_event' else 'Поручение: ')+text.splitlines()[0])[:255],
                                text,now,now,'event' if kind == 'text_event' else 'task'))
            connection.execute('INSERT INTO text_receipts VALUES(?,?,?)',(submission_key,user_id,ident))
    return get_material(ident,user_id),created


def is_text_event(material):
    return bool(material and material['kind'] == 'text_card' and material.get('text_intent') == 'event')


def get_material(material_id: str, user_id: int) -> dict | None:
    with _connect() as connection:
        row = connection.execute('''SELECT m.*,
            (SELECT count(*) FROM items i WHERE i.draft_id=m.draft_id AND i.status='pending') AS pending_count
            FROM materials m WHERE m.id=? AND m.user_id=?''', (material_id,user_id)).fetchone()
    return dict(row) if row else None


def update_material(material_id: str, user_id: int, **changes) -> bool:
    allowed = {'status','raw_text','checked_text','policy_hash','duration','cloud_saved','cloud_access','draft_id','protocol_text','failure_stage','recording_name','transcript_name','checked_name'}
    if not changes or set(changes) - allowed:
        raise ValueError('Unsupported material update')
    version_changes = 'checked_text' in changes or 'policy_hash' in changes
    if version_changes:
        # Invalidate every previous confirmation when the checked version changes.
        changes.update(generation_state='ready',generation_nonce=None,draft_id=None,protocol_text='')
    changes['updated_at'] = int(time.time())
    with _connect() as connection:
        cursor = connection.execute('UPDATE materials SET ' + ','.join(f'{key}=?' for key in changes) + ' WHERE id=? AND user_id=?'
                                    + (" AND generation_state!='generating'" if version_changes else ''),
                                    (*changes.values(),material_id,user_id))
    return cursor.rowcount == 1


def material_count(user_id: int, *, meetings_only: bool = False) -> int:
    with _connect() as connection:
        return connection.execute("SELECT count(*) FROM materials WHERE user_id=? AND status!='purged' AND (?=0 OR kind='meeting')",
                                  (user_id, meetings_only)).fetchone()[0]


def recent_materials(user_id: int, offset: int = 0, limit: int = 8, *, meetings_only: bool = False) -> list[dict]:
    with _connect() as connection:
        rows = connection.execute('''SELECT m.*,
            (SELECT count(*) FROM items i WHERE i.draft_id=m.draft_id AND i.status='pending') AS pending_count
            FROM materials m WHERE m.user_id=? AND m.status!='purged' AND (?=0 OR m.kind='meeting')
            ORDER BY m.created_at DESC,m.rowid DESC LIMIT ? OFFSET ?''',
                                  (user_id,meetings_only,limit,max(0,offset))).fetchall()
    return [dict(row) for row in rows]


def material_version(item: dict) -> str:
    return hashlib.sha256((item['checked_text'] + '\0' + (item['policy_hash'] or '')).encode('utf-8')).hexdigest()[:12]


def can_retry_generation(item: dict) -> bool:
    if item['generation_state'] != 'attention':
        return False
    stage = item.get('failure_stage')
    return stage == 'openai_auth' or (stage == 'openai_region' and bool(os.getenv('OPENAI_EGRESS_PROXY_FILE', '').strip()))


def generation_version(item: dict) -> str:
    version = material_version(item)
    if can_retry_generation(item):
        nonce = item.get('generation_nonce') or ''
        return hashlib.sha256(f'{version}:{item["failure_stage"]}:{nonce}'.encode()).hexdigest()[:12]
    return version


class MaterialNeedsLocalReview(Exception):
    """A newer local guard found missed data in the previously approved copy."""


def claim_generation(material_id: str, user_id: int, version: str, *, claim_prefix=None) -> dict | None:
    """A durable, owner/version-bound claim; never rescan an admitted copy."""
    if claim_prefix not in {None,'auto:summary:'}:
        raise ValueError('Unknown generation owner')
    owner_nonce=claim_prefix+secrets.token_hex(16) if claim_prefix else None

    with _connect() as connection:
        connection.execute('BEGIN IMMEDIATE')
        current = connection.execute('SELECT * FROM materials WHERE id=? AND user_id=?',(material_id,user_id)).fetchone()
        if not current:
            return None
        current = dict(current)
        if (current['status'] != 'passed' or not current['checked_text'] or current['policy_hash'] is None
                or (current['generation_state'] != 'ready' and not can_retry_generation(current))
                or generation_version(current) != version):
            return None
        now = int(time.time())
        connection.execute("""UPDATE materials SET generation_state='generating',updated_at=?,
            generation_nonce=CASE WHEN ? IS NULL THEN generation_nonce ELSE ? END,
            failure_stage=CASE WHEN failure_stage IN ('openai_region','openai_auth') THEN NULL ELSE failure_stage END
            WHERE id=? AND user_id=?""", (now,owner_nonce,owner_nonce,material_id,user_id))
        row = connection.execute('SELECT * FROM materials WHERE id=?', (material_id,)).fetchone()
        return dict(row)


def finish_generation(material_id: str, user_id: int, draft_id: str, protocol: str) -> bool:
    with _connect() as connection:
        cursor = connection.execute("UPDATE materials SET generation_state='done',draft_id=?,protocol_text=?,updated_at=? WHERE id=? AND user_id=? AND generation_state='generating'",
                                    (draft_id,protocol,int(time.time()),material_id,user_id))
    return cursor.rowcount == 1


def generation_attention(material_id: str, user_id: int, *, failure_stage: str | None = None) -> None:
    nonce = secrets.token_hex(6) if failure_stage in {'openai_region','openai_auth'} else None
    with _connect() as connection:
        connection.execute("""UPDATE materials SET generation_state='attention',failure_stage=COALESCE(?,failure_stage),
                              generation_nonce=COALESCE(?,generation_nonce),
                              updated_at=? WHERE id=? AND user_id=? AND generation_state='generating'""",
                           (failure_stage,nonce,int(time.time()),material_id,user_id))


def recover_interrupted_materials(*, external_actions=True) -> None:
    """Resume durable local jobs; never repeat uncertain external writes."""
    with _connect() as connection:
        if external_actions:
            connection.execute("UPDATE object_actions SET phase='attention' WHERE phase='running'")
            connection.execute("UPDATE items SET status='attention',error_hint='Результат публикации до перезапуска не подтверждён.' WHERE status='publishing'")
        connection.execute("""UPDATE materials SET status='failed',failure_stage='restart'
            WHERE status IN ('received','queued','transcribing','checking','saving','saving_recording','creating_card')
            AND NOT EXISTS (SELECT 1 FROM media_jobs j WHERE j.material_id=materials.id
                            AND j.state IN ('queued','running'))""")
        connection.execute("""UPDATE materials SET generation_state='ready',generation_nonce='local:failed'
            WHERE generation_state='generating' AND generation_nonce LIKE 'local:running:%'""")
        connection.execute("""UPDATE materials SET generation_state='attention' WHERE generation_state='generating'
            AND COALESCE(generation_nonce,'') NOT LIKE 'local:queued:%'
            AND COALESCE(generation_nonce,'') NOT LIKE 'telegram:queued:%'
            AND COALESCE(generation_nonce,'') NOT LIKE 'web:summary:%'
            AND COALESCE(generation_nonce,'') NOT LIKE 'auto:summary:%'""")
    from media_jobs import recover
    recover()
    from material_checks import recover as recover_checks
    recover_checks()
    if external_actions:
        from project_summary import recover as recover_project_summaries
        recover_project_summaries()
        from conference_workflow import recover as recover_conferences
        recover_conferences()
        from conference_attendance import recover as recover_attendance
        recover_attendance()
        from conference_import import recover as recover_import
        recover_import()


def save_pending_upload(user_id: int, file_id: str, filename: str, file_size: int | None, *,
                        submission_key: str | None = None, received_at: int | None = None) -> str:
    ident = _id()
    with _connect() as connection:
        connection.execute('BEGIN IMMEDIATE')
        connection.execute('DELETE FROM pending_uploads WHERE created_at<?',(int(time.time())-3600,))
        if submission_key:
            existing = connection.execute('SELECT id FROM pending_uploads WHERE submission_key=? AND user_id=?',
                                          (submission_key,user_id)).fetchone()
            if existing:
                return existing['id']
        connection.execute('INSERT INTO pending_uploads(id,user_id,file_id,filename,file_size,created_at,submission_key,source_sent_at) VALUES(?,?,?,?,?,?,?,?)',
                           (ident,user_id,file_id,filename,file_size,int(time.time()),submission_key,received_at))
    return ident


def claim_pending_upload(ident: str, user_id: int) -> dict | None:
    with _connect() as connection:
        cursor = connection.execute('UPDATE pending_uploads SET claimed=1 WHERE id=? AND user_id=? AND claimed=0 AND created_at>=?',
                                    (ident,user_id,int(time.time())-3600))
        if cursor.rowcount != 1:
            return None
        row = connection.execute('SELECT * FROM pending_uploads WHERE id=?',(ident,)).fetchone()
    return dict(row)
