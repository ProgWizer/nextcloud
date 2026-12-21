"""Copy the Bitrix list once. A manual selection (including []) always wins."""
import json
import logging
import os
import re
import time


def enqueue(db, material, meeting):
    if not meeting or str(meeting.get('event_id','')).startswith('web:'):
        return
    members = meeting.get('attendees')
    if not isinstance(members,list):
        return
    excluded = {os.getenv('WEB_BITRIX_AUTHOR','103')}
    ids = sorted({str(i) for i in members if re.fullmatch('[1-9][0-9]{0,17}',str(i))
                  and str(i) not in excluded})
    if not ids:
        return
    db.execute('CREATE TABLE IF NOT EXISTS calendar_roster_queue(material TEXT PRIMARY KEY,ids TEXT NOT NULL)')
    db.execute('INSERT OR IGNORE INTO calendar_roster_queue VALUES(?,?)',(material,json.dumps(ids)))


def seed(db, material, ids):
    db.execute('BEGIN IMMEDIATE')
    inserted = db.execute('INSERT OR IGNORE INTO web_selected_members(material,ids) VALUES(?,?)',
                          (material,ids)).rowcount
    if inserted:
        db.execute('INSERT INTO web_access_audit(created,actor,target,kind,value) VALUES(?,?,?,?,?)',
                   (int(time.time()),'system',material,'calendar_roster',ids))


def flush():
    try:
        import web_access, workflow_store
        if not web_access.enabled():
            return
        with workflow_store._connect() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='calendar_roster_queue'").fetchone():
                return
            pending = db.execute('SELECT material,ids FROM calendar_roster_queue LIMIT 50').fetchall()
        for material,ids in pending:
            item = web_access.material(material)
            if item and web_access.meeting_mode(item) != 'legacy':
                with web_access.c.connect() as web:
                    seed(web,material,ids)
            with workflow_store._connect() as db:
                db.execute('DELETE FROM calendar_roster_queue WHERE material=?',(material,))
    except Exception as exc:
        logging.warning('Calendar roster sync deferred (%s)',type(exc).__name__)
