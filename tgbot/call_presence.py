"""Numeric observed presence, separate from calendar invitations and identities."""
import time
import workflow_store as store

def initialize():
    with store._connect() as db:
        db.execute('''CREATE TABLE IF NOT EXISTS call_presence(material_id TEXT PRIMARY KEY,total INTEGER,humans INTEGER,peak_humans INTEGER,seen_others INTEGER,updated_at INTEGER,reason TEXT,wait_seconds INTEGER,leave_seconds INTEGER)''')
        if 'leave_seconds' not in {r[1] for r in db.execute('PRAGMA table_info(call_presence)')}:db.execute('ALTER TABLE call_presence ADD COLUMN leave_seconds INTEGER DEFAULT 60')

def record(material_id,result):
    presence=result.get('presence')
    if not material_id or not isinstance(presence,dict):return
    updated=presence.get('updated_at')
    if type(updated) is not int or abs(time.time()-updated)>120:return
    total=presence.get('total')
    if total is not None and (type(total) is not int or not 1<=total<=1000):return
    seen=presence.get('seen_others');peak=presence.get('peak_humans');wait=presence.get('wait_seconds')
    if type(seen) is not bool or type(peak) is not int or not 0<=peak<=999 or type(wait) is not int or not 60<=wait<=1800:return
    leave=presence.get('leave_seconds',60)
    if type(leave) is not int or not 30<=leave<=300:return
    initialize()
    with store._connect() as db:
        db.execute('''INSERT INTO call_presence VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(material_id) DO UPDATE SET total=excluded.total,humans=excluded.humans,peak_humans=MAX(call_presence.peak_humans,excluded.peak_humans),seen_others=MAX(call_presence.seen_others,excluded.seen_others),updated_at=excluded.updated_at,reason=excluded.reason,wait_seconds=excluded.wait_seconds,leave_seconds=excluded.leave_seconds WHERE excluded.updated_at>=call_presence.updated_at''',(material_id,total,max(0,total-1) if total is not None else None,peak,int(seen),updated,result.get('reason'),wait,leave))
