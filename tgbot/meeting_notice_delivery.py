"""Durable pacing for meeting status cards; uncertain sends are not replayed."""
import time
import workflow_store as store


def initialize():
    with store._connect() as db:
        db.executescript('''
            CREATE TABLE IF NOT EXISTS meeting_notice_limits(key TEXT PRIMARY KEY,until REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS meeting_notice_delivery(
                run_id TEXT PRIMARY KEY,state TEXT NOT NULL,not_before REAL NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0,failure TEXT);
        ''')


def reserve(run_id, chat_id, *, sending):
    now=time.time()
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute('SELECT * FROM meeting_notice_delivery WHERE run_id=?',(run_id,)).fetchone()
        if row and (row['state'] in {'sending','uncertain','disabled'} or row['not_before']>now):
            return False
        keys=('global','chat:'+str(chat_id))
        if db.execute('SELECT 1 FROM meeting_notice_limits WHERE key IN (?,?) AND until>?',(*keys,now)).fetchone():
            return False
        for key,delay in zip(keys,(0.2,2.0)):
            db.execute('INSERT INTO meeting_notice_limits VALUES(?,?) ON CONFLICT(key) DO UPDATE SET until=excluded.until',(key,now+delay))
        db.execute('''INSERT INTO meeting_notice_delivery(run_id,state,attempts) VALUES(?,?,1)
            ON CONFLICT(run_id) DO UPDATE SET state=excluded.state,attempts=attempts+1''',
            (run_id,'sending' if sending else 'editing'))
    return True


def success(run_id, message_id, text):
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('UPDATE telemost_jobs SET status_message_id=?,last_notice=? WHERE id=?',(message_id,text,run_id))
        db.execute("UPDATE meeting_notice_delivery SET state='done',attempts=0,failure=NULL,not_before=0 WHERE run_id=?",(run_id,))


def defer(run_id, *, reason, sending=False, retry_after=None, disabled=False):
    now=time.time()
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute('SELECT attempts FROM meeting_notice_delivery WHERE run_id=?',(run_id,)).fetchone()
        delay=min(300,5*2**min((row['attempts'] if row else 1),6))
        if retry_after is not None:
            # Telegram explicitly rejected the request: safe to retry after its deadline.
            delay=max(1,float(retry_after))+1
            db.execute('''INSERT INTO meeting_notice_limits VALUES('global',?) ON CONFLICT(key)
                DO UPDATE SET until=max(until,excluded.until)''',(now+delay,))
        state='disabled' if disabled else 'uncertain' if sending and retry_after is None else 'waiting'
        db.execute('UPDATE meeting_notice_delivery SET state=?,not_before=?,failure=? WHERE run_id=?',
                   (state,now+delay,reason,run_id))
