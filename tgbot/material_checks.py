"""Owner/version-bound local review jobs. Originals and previous copies survive."""
import secrets
import time

import workflow_store as store

MAX_TEXT = 100_000
PREVIEW_TTL = 1800


def initialize():
    with store._connect() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS material_checks (
                id TEXT PRIMARY KEY, material_id TEXT NOT NULL REFERENCES materials(id),
                user_id INTEGER NOT NULL, base_version TEXT NOT NULL,
                origin TEXT NOT NULL, candidate TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'preview', chat_id INTEGER,
                created_at INTEGER NOT NULL, result_text TEXT, policy_hash TEXT,
                result_status TEXT, error_code TEXT, receipt TEXT UNIQUE
            );
            CREATE UNIQUE INDEX IF NOT EXISTS one_active_material_check
                ON material_checks(material_id) WHERE state IN ('queued','running');
            CREATE TABLE IF NOT EXISTS material_check_inputs (
                user_id INTEGER PRIMARY KEY, material_id TEXT NOT NULL REFERENCES materials(id),
                base_version TEXT NOT NULL, created_at INTEGER NOT NULL
            );
        """)
        columns = {row["name"] for row in db.execute("PRAGMA table_info(material_checks)")}
        for name in ("previous_text", "previous_policy_hash"):
            if name not in columns:
                db.execute(f"ALTER TABLE material_checks ADD COLUMN {name} TEXT")


def eligible(item):
    return bool(item and item["kind"] == "meeting" and item["status"] in {"flagged", "review"}
                and item["generation_state"] == "ready" and not item["draft_id"]
                and item["checked_text"])


def body_of_copy(text):
    if text.startswith("# Проверенная копия: ") and "\n---\n\n" in text:
        return text.split("\n---\n\n", 1)[1]
    return text


def clear_input(user):
    from miniapp_tools import cabinet_input
    scope = cabinet_input.get()
    if scope is not None:
        scope.pop("review", None)
        return
    with store._connect() as db:
        db.execute("DELETE FROM material_check_inputs WHERE user_id=?", (user,))
        db.execute("UPDATE material_checks SET state='cancelled' WHERE user_id=? AND state='preview'", (user,))


def begin_input(ident, user):
    from miniapp_tools import cabinet_input
    scope = cabinet_input.get()
    if scope is not None:
        item = store.get_material(ident, user)
        if not eligible(item):
            return False
        scope["review"] = {"material_id": ident, "base_version": store.material_version(item),
                           "created_at": int(time.time())}
        return True
    import personal_tasks
    personal_tasks.clear_input(user)
    import calendar_read
    calendar_read.clear_input(user)
    import wiki_ui
    wiki_ui.clear_input(user)
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        item = db.execute("SELECT * FROM materials WHERE id=? AND user_id=?", (ident, user)).fetchone()
        if not eligible(item):
            return False
        db.execute("INSERT OR REPLACE INTO material_check_inputs VALUES(?,?,?,?)",
                   (user, ident, store.material_version(item), int(time.time())))
    return True


def input_request(user):
    from miniapp_tools import cabinet_input
    scope = cabinet_input.get()
    if scope is not None:
        return scope.get("review")
    with store._connect() as db:
        row = db.execute("SELECT * FROM material_check_inputs WHERE user_id=?", (user,)).fetchone()
    return dict(row) if row else None


def get(token, user):
    with store._connect() as db:
        row = db.execute("SELECT * FROM material_checks WHERE id=? AND user_id=?", (token, user)).fetchone()
    return dict(row) if row else None


def history(ident, user, offset=0):
    with store._connect() as db:
        rows = db.execute("""SELECT id,origin,state,created_at FROM material_checks
                             WHERE material_id=? AND user_id=? AND state!='cancelled'
                             ORDER BY created_at DESC,rowid DESC LIMIT 9 OFFSET ?""",
                          (ident, user, max(0, offset))).fetchall()
    return [dict(row) for row in rows]


def by_receipt(receipt, user):
    with store._connect() as db:
        row = db.execute("SELECT * FROM material_checks WHERE receipt=? AND user_id=?", (receipt, user)).fetchone()
    return dict(row) if row else None


def prepare(ident, user, text=None, *, base_version=None, receipt=None):
    """Save an immutable candidate; this is not approval or a cloud consent."""
    from miniapp_tools import running_in_cabinet
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if receipt:
            previous = db.execute("SELECT * FROM material_checks WHERE receipt=? AND user_id=?",
                                  (receipt, user)).fetchone()
            if previous:
                return dict(previous)
        item = db.execute("SELECT * FROM materials WHERE id=? AND user_id=?", (ident, user)).fetchone()
        if not eligible(item):
            return None
        version = store.material_version(item)
        if base_version and base_version != version:
            return None
        candidate = body_of_copy(item["checked_text"]) if text is None else text.strip()
        if not candidate.strip() or len(candidate) > MAX_TEXT:
            return None
        token = secrets.token_urlsafe(9)
        db.execute("UPDATE material_checks SET state='cancelled' WHERE material_id=? AND state='preview'", (ident,))
        db.execute("""INSERT INTO material_checks
                   (id,material_id,user_id,base_version,origin,candidate,created_at,receipt,previous_text,previous_policy_hash)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                   (token, ident, user, version, "cleaned" if text is None else "manual",
                    candidate, int(time.time()), receipt, item["checked_text"], item["policy_hash"]))
        if not running_in_cabinet.get():
            db.execute("DELETE FROM material_check_inputs WHERE user_id=?", (user,))
    return get(token, user)


def enqueue_cleaned_after_transcription(db, ident, user, chat_id):
    """Queue one extra local check in the transaction completing transcription."""
    item = db.execute("SELECT * FROM materials WHERE id=? AND user_id=?", (ident, user)).fetchone()
    if not eligible(item):
        return False
    candidate = body_of_copy(item["checked_text"])
    if (not candidate.strip() or len(candidate) > MAX_TEXT
            or candidate.strip() == body_of_copy(item["raw_text"] or "").strip()):
        return False
    now = int(time.time())
    inserted = db.execute("""INSERT INTO material_checks
        (id,material_id,user_id,base_version,origin,candidate,state,chat_id,created_at,
         receipt,previous_text,previous_policy_hash)
        VALUES(?,?,?,?,'cleaned',?,'queued',?,?,?,?,?)
        ON CONFLICT(receipt) DO NOTHING""",
        (secrets.token_urlsafe(9), ident, user, store.material_version(item), candidate,
         chat_id, now, f"auto-clean:{ident}", item["checked_text"], item["policy_hash"])).rowcount
    if inserted:
        db.execute("UPDATE materials SET status='review_queued',updated_at=? WHERE id=?", (now, ident))
    return bool(inserted)


def enqueue(token, user, chat_id):
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        job = db.execute("SELECT * FROM material_checks WHERE id=? AND user_id=?", (token, user)).fetchone()
        if not job or job["state"] != "preview" or time.time() - job["created_at"] > PREVIEW_TTL:
            return False
        item = db.execute("SELECT * FROM materials WHERE id=? AND user_id=?",
                          (job["material_id"], user)).fetchone()
        if not eligible(item) or store.material_version(item) != job["base_version"]:
            return False
        db.execute("UPDATE material_checks SET state='queued',chat_id=? WHERE id=?", (chat_id, token))
        db.execute("UPDATE materials SET status='review_queued',updated_at=? WHERE id=?",
                   (int(time.time()), job["material_id"]))
        if chat_id:
            db.execute("DELETE FROM material_check_inputs WHERE user_id=?", (user,))
    return True


def claim_next(allowed):
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        for job in db.execute("SELECT * FROM material_checks WHERE state='queued' ORDER BY created_at,rowid").fetchall():
            item = db.execute("SELECT * FROM materials WHERE id=? AND user_id=?",
                              (job["material_id"], job["user_id"])).fetchone()
            if (job["user_id"] not in allowed or not item or item["status"] != "review_queued"
                    or store.material_version(item) != job["base_version"]
                    or item["generation_state"] != "ready" or item["draft_id"]):
                db.execute("UPDATE material_checks SET state='failed',error_code='stale_or_access' WHERE id=?", (job["id"],))
                db.execute("UPDATE materials SET status='review' WHERE id=? AND status='review_queued'", (job["material_id"],))
                continue
            db.execute("UPDATE material_checks SET state='running' WHERE id=?", (job["id"],))
            db.execute("UPDATE materials SET status='rechecking',updated_at=? WHERE id=?",
                       (int(time.time()), job["material_id"]))
            return dict(job) | {"state": "running", "source_name": item["source_name"]}
    return None


def record_result(job, text, result):
    """Keep the checked result locally before any network upload starts."""
    with store._connect() as db:
        updated = db.execute("""UPDATE material_checks SET result_text=?,policy_hash=?,result_status=?
                                WHERE id=? AND user_id=? AND state='running'""",
                             (text, result.policy_hash, result.status, job["id"], job["user_id"]))
    return updated.rowcount == 1


def finish(job, text, result, *, checked_name="", error_code=None):
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT * FROM material_checks WHERE id=? AND user_id=?",
                             (job["id"], job["user_id"])).fetchone()
        item = db.execute("SELECT * FROM materials WHERE id=? AND user_id=?",
                          (job["material_id"], job["user_id"])).fetchone()
        if not current or current["state"] != "running":
            return False
        valid = (item and item["status"] == "rechecking" and item["generation_state"] == "ready"
                 and not item["draft_id"] and store.material_version(item) == current["base_version"])
        error_code = error_code if valid else "stale"
        status = result.status if checked_name and not error_code else "review"
        db.execute("""UPDATE material_checks SET state=?,result_text=?,policy_hash=?,result_status=?,error_code=?
                      WHERE id=?""",
                   ("failed" if error_code else "done", text, result.policy_hash, status, error_code, job["id"]))
        if not valid:
            return False
        # Never touch raw_text, original names, draft history or previous check rows.
        db.execute("""UPDATE materials SET checked_text=?,policy_hash=?,status=?,checked_name=?,
                      cloud_saved=?,cloud_access=0,failure_stage=?,updated_at=? WHERE id=? AND user_id=?""",
                   (text, result.policy_hash, status, checked_name,
                    int(bool(checked_name and item["recording_name"] and item["transcript_name"])), error_code,
                    int(time.time()), job["material_id"], job["user_id"]))
    return True


def recover():
    """No blind replay of interrupted uploads; preserve the candidate for review."""
    with store._connect() as db:
        db.execute("""UPDATE materials SET status='review',failure_stage='review_restart'
                      WHERE status='rechecking' AND id IN
                      (SELECT material_id FROM material_checks WHERE state='running')""")
        db.execute("UPDATE material_checks SET state='failed',error_code='review_restart' WHERE state='running'")
