"""Atomic account custody while no Telegram user is linked. Never moves cloud files."""
import time

import identity


def owner_tables(db):
    # All user_id columns in this application denote the local data owner.
    # Telegram routing/payloads are handled separately before moving these rows.
    tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
    for row in tables:
        name = row[0]
        quoted = '"' + name.replace('"', '""') + '"'
        columns = {entry[1] for entry in db.execute(f"PRAGMA table_info({quoted})")}
        if "user_id" in columns:
            yield quoted, columns


def move(db, source, target):
    for table, columns in owner_tables(db):
        if "status_message_id" in columns:
            db.execute(f"UPDATE {table} SET status_message_id=NULL WHERE user_id=?", (source,))
        if "chat_id" in columns:
            db.execute(f"UPDATE {table} SET chat_id=? WHERE user_id=? AND chat_id=?", (target, source, source))
        db.execute(f"UPDATE {table} SET user_id=? WHERE user_id=?", (target, source))


def release(db, user, server, uid):
    busy = (
        "SELECT 1 FROM media_jobs WHERE user_id=? AND state='running'",
        "SELECT 1 FROM material_checks WHERE user_id=? AND state='running'",
        "SELECT 1 FROM materials WHERE user_id=? AND generation_state='generating'",
        "SELECT 1 FROM items i JOIN drafts d ON d.id=i.draft_id WHERE d.user_id=? AND i.status='publishing'",
        "SELECT 1 FROM object_actions WHERE user_id=? AND phase='running'",
    )
    if any(db.execute(query, (user,)).fetchone() for query in busy):
        raise identity.IdentityError("Дождитесь завершения текущей обработки и повторите отвязку.")
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table, predicate in (
        ("conference_sessions", "phase IN ('requesting_start','starting','recording','stopping')"),
        ("telemost_jobs", "state IN ('queued','submitted')"),
        ("zoom_jobs", "state='waiting'"),
    ):
        if table in tables and db.execute(f"SELECT 1 FROM {table} WHERE user_id=? AND {predicate}", (user,)).fetchone():
            raise identity.IdentityError("Завершите текущую обработку или запись конференции и повторите отвязку.")
    archive = db.execute("INSERT INTO identity_archives(server,uid,released_at) VALUES(?,?,?)",
                         (server, uid, int(time.time()))).lastrowid
    # Telegram private user IDs are positive. A fresh, never reused negative ID
    # keeps every original row/foreign key while making it unreachable by a chat.
    owner = -archive
    for table in ("edit_requests", "input_modes", "object_choices", "material_check_inputs",
                  "personal_task_inputs", "calendar_inputs", "wiki_inputs", "conference_views"):
        db.execute(f"DELETE FROM {table} WHERE user_id=?", (user,))
    db.execute("UPDATE api_approvals SET consumed_at=COALESCE(consumed_at,?) WHERE user_id=?", (int(time.time()), user))
    db.execute("UPDATE object_actions SET phase='cancelled' WHERE user_id=? AND phase='ready'", (user,))
    db.execute("UPDATE task_role_sessions SET state='cancelled' WHERE user_id=? AND state='open'", (user,))
    db.execute("UPDATE material_checks SET state='cancelled' WHERE user_id=? AND state IN ('preview','queued')", (user,))
    db.execute("UPDATE materials SET status='review' WHERE user_id=? AND status='review_queued'", (user,))
    db.execute("""UPDATE materials SET status='failed',failure_stage='access' WHERE user_id=? AND id IN
                  (SELECT material_id FROM media_jobs WHERE user_id=? AND state IN ('queued','paused'))""", (user, user))
    db.execute("UPDATE media_jobs SET state='failed' WHERE user_id=? AND state IN ('queued','paused')", (user,))
    db.execute("UPDATE media_jobs SET status_message_id=NULL WHERE user_id=?", (user,))
    # Old Telegram payloads remain available for manual inspection, never replay.
    db.execute("""UPDATE telegram_receipts SET phase='attention',replay_safe=0
                  WHERE user_id=? AND phase IN ('pending','running')""", (user,))
    db.execute("""UPDATE conference_watches SET status='stopped',stopped_at=?
                  WHERE user_id=? AND status='active'""", (int(time.time()), user))
    move(db, user, owner)


def restore(db, user, server, uid):
    row = db.execute("SELECT id FROM identity_archives WHERE server=? AND uid=?", (server, uid)).fetchone()
    if not row:
        return False
    owner = -row[0]
    # Do not combine unscoped legacy material belonging to an unknown account.
    if (db.execute("SELECT 1 FROM materials WHERE user_id=?", (user,)).fetchone()
            or db.execute("SELECT 1 FROM drafts WHERE user_id=?", (user,)).fetchone()):
        raise identity.IdentityError("В этом Telegram уже есть материалы. Для их объединения обратитесь к администратору.")
    move(db, owner, user)
    db.execute("DELETE FROM identity_archives WHERE id=?", (row[0],))
    return True
