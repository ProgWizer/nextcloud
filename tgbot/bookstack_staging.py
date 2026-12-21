"""Offline BookStack destination registry.

No BookStack HTTP request is made here. A future publisher can consume the
confirmed book ID and material ID after an API token has been configured.
"""

from __future__ import annotations

import time

import workflow_store as store


def initialize() -> None:
    with store._connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS bookstack_project_books (
            server TEXT NOT NULL, board_id INTEGER NOT NULL, book_id INTEGER NOT NULL,
            updated_at INTEGER NOT NULL, PRIMARY KEY(server, board_id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS bookstack_meetings (
            material_id TEXT PRIMARY KEY REFERENCES materials(id),
            server TEXT NOT NULL, board_id INTEGER NOT NULL, book_id INTEGER,
            manual INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL DEFAULT 'awaiting_destination'
                CHECK(state IN ('awaiting_destination','ready','publishing','published','attention')),
            page_id INTEGER, updated_at INTEGER NOT NULL)""")


def set_project_book(server: str, board_id: int, book_id: int) -> None:
    if not server or int(board_id) <= 0 or int(book_id) <= 0:
        raise ValueError("A server, project and book ID are required")
    with store._connect() as db:
        db.execute("""INSERT INTO bookstack_project_books VALUES(?,?,?,?)
            ON CONFLICT(server,board_id) DO UPDATE SET
            book_id=excluded.book_id, updated_at=excluded.updated_at""",
            (server.rstrip('/'), int(board_id), int(book_id), int(time.time())))
        db.execute("""UPDATE bookstack_meetings SET book_id=?,state='ready',updated_at=?
            WHERE server=? AND board_id=? AND manual=0
            AND state IN ('awaiting_destination','ready')""",
            (int(book_id), int(time.time()), server.rstrip('/'), int(board_id)))


def set_meeting_book(material_id: str, book_id: int) -> bool:
    """Explicit destination wins for a single meeting before publication."""
    if int(book_id) <= 0:
        raise ValueError('A BookStack book ID is required')
    with store._connect() as db:
        row = db.execute('SELECT state FROM bookstack_meetings WHERE material_id=?',
                         (material_id,)).fetchone()
        if not row or row['state'] in {'publishing', 'published', 'attention'}:
            return False
        db.execute("UPDATE bookstack_meetings SET book_id=?,manual=1,state='ready',updated_at=? WHERE material_id=?",
                   (int(book_id), int(time.time()), material_id))
        return True


def stage(material_id: str, server: str, board_id: int) -> None:
    """Keep one durable destination record; never publish automatically."""
    now = int(time.time())
    with store._connect() as db:
        mapping = db.execute("SELECT book_id FROM bookstack_project_books WHERE server=? AND board_id=?",
                             (server.rstrip('/'), int(board_id))).fetchone()
        book_id = int(mapping[0]) if mapping else None
        state = 'ready' if book_id else 'awaiting_destination'
        db.execute("""INSERT INTO bookstack_meetings
            (material_id,server,board_id,book_id,state,updated_at) VALUES(?,?,?,?,?,?)
            ON CONFLICT(material_id) DO UPDATE SET
            server=excluded.server,board_id=excluded.board_id,
            book_id=CASE WHEN bookstack_meetings.manual=1 OR bookstack_meetings.state IN ('publishing','published','attention')
                THEN bookstack_meetings.book_id ELSE excluded.book_id END,
            state=CASE WHEN bookstack_meetings.state IN ('publishing','published','attention')
                THEN bookstack_meetings.state WHEN bookstack_meetings.manual=1
                THEN 'ready' ELSE excluded.state END,
            updated_at=excluded.updated_at""",
            (material_id, server.rstrip('/'), int(board_id), book_id, state, now))
