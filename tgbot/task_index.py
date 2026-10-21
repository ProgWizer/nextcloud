"""Searchable task roles keyed by native Deck IDs; never infer a person by name."""
import hashlib
import json
import time

import task_schema
import workflow_store as store


def initialize():
    with store._connect() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS task_snapshots (
                board_id INTEGER NOT NULL,card_id INTEGER NOT NULL,stack_id INTEGER NOT NULL,
                payload_json TEXT NOT NULL,role_state TEXT NOT NULL,observed_at INTEGER NOT NULL,
                PRIMARY KEY(board_id,card_id)
            );
            CREATE TABLE IF NOT EXISTS task_roles (
                board_id INTEGER NOT NULL,card_id INTEGER NOT NULL,uid TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('assignee','controller')),
                PRIMARY KEY(board_id,card_id,uid,role),
                FOREIGN KEY(board_id,card_id) REFERENCES task_snapshots(board_id,card_id)
            );
            CREATE INDEX IF NOT EXISTS task_roles_by_person ON task_roles(uid,role,board_id);
            CREATE TABLE IF NOT EXISTS task_role_sessions (
                id TEXT PRIMARY KEY,user_id INTEGER NOT NULL,target_json TEXT NOT NULL,
                base_version TEXT NOT NULL,users_json TEXT NOT NULL,selected_json TEXT NOT NULL,
                revision INTEGER NOT NULL DEFAULT 0,state TEXT NOT NULL DEFAULT 'open',created_at INTEGER NOT NULL
            );
        """)


def observe(board_id, stack_id, card):
    try:
        _, _, meta = task_schema.parse(card.get("description"))
        controllers = meta["controllers"] if meta else []
        state = "structured" if meta else "legacy"
        assigned = task_schema.assignees(card)
    except task_schema.TaskFormatError:
        controllers, assigned, state = [], [], "invalid"
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""INSERT INTO task_snapshots VALUES(?,?,?,?,?,?)
            ON CONFLICT(board_id,card_id) DO UPDATE SET stack_id=excluded.stack_id,
            payload_json=excluded.payload_json,role_state=excluded.role_state,observed_at=excluded.observed_at""",
                   (int(board_id), int(card["id"]), int(stack_id), json.dumps(card, ensure_ascii=False), state, int(time.time())))
        db.execute("DELETE FROM task_roles WHERE board_id=? AND card_id=?", (int(board_id), int(card["id"])))
        if not card.get("deletedAt"):
            for role, users in (("assignee", assigned), ("controller", controllers)):
                db.executemany("INSERT INTO task_roles VALUES(?,?,?,?)",
                               [(int(board_id), int(card["id"]), user["uid"], role) for user in users])


def by_role(uid, role, *, permitted_board_ids):
    """Caller must supply freshly checked human permissions; no global fallback."""
    boards = [int(value) for value in permitted_board_ids]
    if not boards:
        return []
    with store._connect() as db:
        rows = db.execute(f"""SELECT s.* FROM task_snapshots s JOIN task_roles r
            ON r.board_id=s.board_id AND r.card_id=s.card_id WHERE r.uid=? AND r.role=?
            AND s.board_id IN ({','.join('?' for _ in boards)}) ORDER BY s.board_id,s.card_id""",
                          (uid, role, *boards)).fetchall()
    return [dict(row) | {"card": json.loads(row["payload_json"])} for row in rows]


def version(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def begin(user, target, base_version, users, selected):
    users, selected = task_schema.people(users, limit=10_000), task_schema.people(selected)
    token = store._id()
    with store._connect() as db:
        db.execute("UPDATE task_role_sessions SET state='cancelled' WHERE user_id=? AND state='open'", (user,))
        db.execute("""INSERT INTO task_role_sessions
            (id,user_id,target_json,base_version,users_json,selected_json,created_at) VALUES(?,?,?,?,?,?,?)""",
                   (token, user, json.dumps(target, sort_keys=True), base_version,
                    json.dumps(users, ensure_ascii=False), json.dumps(selected, ensure_ascii=False), int(time.time())))
    return get(token, user)


def get(token, user):
    with store._connect() as db:
        row = db.execute("SELECT * FROM task_role_sessions WHERE id=? AND user_id=? AND state='open' AND created_at>=?",
                         (token, user, int(time.time()) - 1800)).fetchone()
    if not row:
        return None
    result = dict(row)
    for key in ("target", "users", "selected"):
        result[key] = json.loads(result.pop(key + "_json"))
    return result


def choose(token, user, index, selected):
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM task_role_sessions WHERE id=? AND user_id=? AND state='open' AND created_at>=?",
                         (token, user, int(time.time()) - 1800)).fetchone()
        if not row:
            return None
        users, current = json.loads(row["users_json"]), json.loads(row["selected_json"])
        if not 0 <= index < len(users):
            return None
        member = users[index]
        chosen = {p["uid"]: p for p in current}
        if selected:
            chosen[member["uid"]] = member
        else:
            chosen.pop(member["uid"], None)
        values = task_schema.people(list(chosen.values()))
        db.execute("UPDATE task_role_sessions SET selected_json=?,revision=revision+1 WHERE id=?",
                   (json.dumps(values, ensure_ascii=False), token))
    return get(token, user)


def claim(token, user, revision):
    with store._connect() as db:
        return db.execute("""UPDATE task_role_sessions SET state='used' WHERE id=? AND user_id=?
                             AND revision=? AND state='open' AND created_at>=?""",
                          (token, user, revision, int(time.time()) - 1800)).rowcount == 1
