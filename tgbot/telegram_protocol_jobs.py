"""Durable Telegram summary handoff; one core consumer, no external replay.

Only references and version hashes are stored here. Consent and the material
claim commit together. Running jobs are never automatically sent to a model
again after restart because an external response may already have been produced.
"""
import asyncio
import logging
import secrets
import time
import workflow_store as store


def initialize():
    with store._connect() as db:
        db.execute('''CREATE TABLE IF NOT EXISTS telegram_protocol_jobs (
            id TEXT PRIMARY KEY, material_id TEXT NOT NULL REFERENCES materials(id),
            user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,
            source_version TEXT NOT NULL, claim_nonce TEXT NOT NULL UNIQUE,
            state TEXT NOT NULL CHECK(state IN ('queued','running','done','attention','cancelled')),
            reason TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)''')
        db.execute("CREATE INDEX IF NOT EXISTS telegram_protocol_pending ON telegram_protocol_jobs(state,created_at)")


def enqueue(material_id, user_id, version, chat_id):
    if not isinstance(chat_id, int) or isinstance(chat_id, bool) or not chat_id:
        raise ValueError('Invalid reply destination')
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT * FROM materials WHERE id=? AND user_id=?', (material_id,user_id)).fetchone()
        if not row:
            return None
        item = dict(row)
        if (item['status'] != 'passed' or not item['checked_text'] or item['policy_hash'] is None
                or (item['generation_state'] != 'ready' and not store.can_retry_generation(item))
                or store.generation_version(item) != version):
            return None
        ident = secrets.token_hex(16)
        nonce = 'telegram:queued:' + ident
        now = int(time.time())
        db.execute('''INSERT INTO telegram_protocol_jobs
            (id,material_id,user_id,chat_id,source_version,claim_nonce,state,created_at,updated_at)
            VALUES(?,?,?,?,?,?,'queued',?,?)''',
            (ident,material_id,user_id,chat_id,store.material_version(item),nonce,now,now))
        db.execute('''UPDATE materials SET generation_state='generating',generation_nonce=?,updated_at=?,
            failure_stage=CASE WHEN failure_stage IN ('openai_region','openai_auth','template_settings') THEN NULL ELSE failure_stage END
            WHERE id=? AND user_id=?''', (nonce,now,material_id,user_id))
        return ident


def _attention(db, job, reason, *, cancelled=False):
    now = int(time.time())
    db.execute('UPDATE telegram_protocol_jobs SET state=?,reason=?,updated_at=? WHERE id=?',
               ('cancelled' if cancelled else 'attention',reason,now,job['id']))
    db.execute('''UPDATE materials SET generation_state='attention',failure_stage=?,updated_at=?
        WHERE id=? AND user_id=? AND generation_state='generating' AND generation_nonce=?''',
        (reason,now,job['material_id'],job['user_id'],job['claim_nonce']))


def claim_next(allowed_users, unavailable_ids=()):
    allowed, unavailable = set(allowed_users), set(unavailable_ids)
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        for row in db.execute("SELECT * FROM telegram_protocol_jobs WHERE state='queued' ORDER BY created_at,rowid").fetchall():
            job = dict(row)
            item = db.execute('SELECT * FROM materials WHERE id=? AND user_id=?',
                              (job['material_id'],job['user_id'])).fetchone()
            if job['user_id'] not in allowed or job['material_id'] in unavailable:
                _attention(db,job,'access',cancelled=True)
                continue
            if (not item or item['status'] != 'passed' or item['generation_state'] != 'generating'
                    or item['generation_nonce'] != job['claim_nonce']
                    or store.material_version(dict(item)) != job['source_version']):
                _attention(db,job,'source_changed',cancelled=True)
                continue
            now = int(time.time())
            db.execute("UPDATE telegram_protocol_jobs SET state='running',updated_at=? WHERE id=? AND state='queued'",(now,job['id']))
            job['state'] = 'running'
            return job, dict(item)
    return None


def finish(job):
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT state FROM telegram_protocol_jobs WHERE id=?',(job['id'],)).fetchone()
        if not row or row[0] != 'running':
            return
        item = db.execute('SELECT generation_state FROM materials WHERE id=? AND user_id=?',
                          (job['material_id'],job['user_id'])).fetchone()
        if item and item[0] == 'done':
            db.execute("UPDATE telegram_protocol_jobs SET state='done',updated_at=? WHERE id=?",(int(time.time()),job['id']))
        else:
            # Keep specific failure stage/nonce set by the existing generator.
            db.execute("UPDATE telegram_protocol_jobs SET state='attention',reason='generation_failed',updated_at=? WHERE id=?",
                       (int(time.time()),job['id']))
            db.execute('''UPDATE materials SET generation_state='attention',failure_stage=COALESCE(failure_stage,'protocol_interrupted')
                WHERE id=? AND user_id=? AND generation_state='generating' AND generation_nonce=?''',
                (job['material_id'],job['user_id'],job['claim_nonce']))


def recover():
    """Called by core under its exclusive role lock, never by Telegram startup."""
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        for row in db.execute("SELECT * FROM telegram_protocol_jobs WHERE state='running'").fetchall():
            job = dict(row)
            item = db.execute('SELECT generation_state FROM materials WHERE id=? AND user_id=?',
                              (job['material_id'],job['user_id'])).fetchone()
            if item and item[0] == 'done':
                db.execute("UPDATE telegram_protocol_jobs SET state='done',updated_at=? WHERE id=?",(int(time.time()),job['id']))
            else:
                _attention(db,job,'protocol_interrupted')


async def process_next(backend, bot):
    import identity
    from media_runner import Messenger
    unavailable = set()
    if __import__('os').getenv('WEB_STATE_PATH'):
        import meeting_trash
        unavailable = meeting_trash.deleted_ids()
    claimed = claim_next(backend.allowed_user_ids(),unavailable)
    if not claimed:
        return False
    job, item = claimed
    try:
        with identity.acting_as(job['user_id']):
            await identity.validate_current()
            await backend.generate_protocol(item,Messenger(bot,job['chat_id']))
    except asyncio.CancelledError:
        # Preserve running: core startup will reconcile and block uncertain replay.
        raise
    except MemoryError:
        raise
    except Exception as exc:
        logging.warning('Queued Telegram summary stopped (%s)',type(exc).__name__)
    finish(job)
    return True
