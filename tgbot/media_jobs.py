"""Owner-scoped durable local jobs; no external API consent or publication."""
from contextlib import nullcontext
import json
import os
import time

import workflow_store as store
from media_limits import PERMANENT_MEDIA_FAILURES


class QueueFull(ValueError):
    pass


def _job(row):
    return dict(row) if row else None


def get(material_id, user_id):
    with store._connect() as db:
        return _job(db.execute('SELECT * FROM media_jobs WHERE material_id=? AND user_id=?',
                               (material_id,user_id)).fetchone())


def telegram_original(material_id, user_id):
    """Return the original of a completed upload from the owner's private chat."""
    with store._connect() as db:
        return _job(db.execute('''SELECT file_id,file_size,original_filename FROM media_jobs
            WHERE material_id=? AND user_id=? AND chat_id=? AND state='done'
            AND submission_key LIKE ? AND source_recording_name='' AND file_id!='' ''',
            (material_id,user_id,user_id,f'telegram:{user_id}:{user_id}:%')).fetchone())


def by_submission_key(user_id, key):
    with store._connect() as db:
        return _job(db.execute('SELECT * FROM media_jobs WHERE user_id=? AND submission_key=?',
                               (user_id,key)).fetchone())


def can_retry(material_id, user_id):
    with store._connect() as db:
        row = db.execute('''SELECT j.state,m.generation_state,m.draft_id,m.failure_stage FROM media_jobs j
            JOIN materials m ON m.id=j.material_id WHERE j.material_id=? AND j.user_id=?''',
                         (material_id,user_id)).fetchone()
        return bool(row and row['state']=='failed' and row['generation_state']=='ready' and not row['draft_id']
                    and row['failure_stage'] not in PERMANENT_MEDIA_FAILURES)


def enqueue(user_id, *, submission_key, chat_id, file_id, file_size, source_name, kind,
            original_filename, stamp, recording_target, source_recording_name='', upload_id=None,
            connection=None, material_id=None, clear_input=True, received_at=None):
    """Receipt, material, mode and optional upload choice commit together."""
    now = int(time.time())
    with (store._connect() if connection is None else nullcontext(connection)) as db:
        if connection is None:
            db.execute('BEGIN IMMEDIATE')
        existing = db.execute('SELECT * FROM media_jobs WHERE submission_key=? AND user_id=?',
                              (submission_key,user_id)).fetchone()
        if existing:
            return dict(existing), False
        count = db.execute("SELECT count(*) FROM media_jobs WHERE user_id=? AND state IN ('queued','running')",
                           (user_id,)).fetchone()[0]
        if count >= int(os.getenv('MAX_PENDING_MEDIA_PER_USER','20')):
            raise QueueFull('Очередь заполнена')
        if upload_id:
            upload = db.execute('SELECT * FROM pending_uploads WHERE id=? AND user_id=? AND claimed=0 AND created_at>=?',
                                (upload_id,user_id,now-3600)).fetchone()
            if not upload or upload['file_id'] != file_id or upload['filename'] != source_name:
                return None, False
            db.execute('UPDATE pending_uploads SET claimed=1 WHERE id=? AND user_id=?', (upload_id,user_id))
        ident = material_id or store._id()
        if material_id is None:
            db.execute("INSERT INTO materials(id,user_id,source_name,kind,status,created_at,updated_at) VALUES(?,?,?,?,'queued',?,?)",
                       (ident,user_id,source_name[:255],kind,received_at if received_at is not None else now,now))
        else:
            owned = db.execute("SELECT 1 FROM materials WHERE id=? AND user_id=? AND kind='meeting' AND draft_id IS NULL AND generation_state='ready'",
                               (ident,user_id)).fetchone()
            if not owned:
                raise ValueError("Материал встречи недоступен.")
            db.execute("UPDATE materials SET status='queued',source_name=?,updated_at=? WHERE id=? AND user_id=?",
                       (source_name[:255],now,ident,user_id))
        db.execute('''INSERT INTO media_jobs(material_id,user_id,submission_key,chat_id,file_id,file_size,
            source_recording_name,original_filename,stamp,recording_target,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
            (ident,user_id,submission_key,chat_id,file_id,file_size,source_recording_name,
             original_filename,stamp,recording_target,now,now))
        if clear_input:
            db.execute('DELETE FROM input_modes WHERE user_id=?', (user_id,))
        return dict(db.execute('SELECT * FROM media_jobs WHERE material_id=?', (ident,)).fetchone()), True


def position(material_id):
    with store._connect() as db:
        return db.execute("""SELECT count(*) FROM media_jobs WHERE state IN ('queued','running') AND rowid<=
            (SELECT rowid FROM media_jobs WHERE material_id=?)""", (material_id,)).fetchone()[0]


def set_status_message(material_id, user_id, message_id):
    if isinstance(message_id,int) and not isinstance(message_id,bool):
        with store._connect() as db:
            db.execute('UPDATE media_jobs SET status_message_id=? WHERE material_id=? AND user_id=?',
                       (message_id,material_id,user_id))


def recover():
    maximum = int(os.getenv('MAX_MEDIA_RESUME_ATTEMPTS','3'))
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute("UPDATE media_jobs SET state='queued',claim_token=NULL WHERE state='running' AND attempts<?", (maximum,))
        db.execute("UPDATE media_jobs SET state='failed',claim_token=NULL WHERE state='running' AND attempts>=?", (maximum,))
        db.execute("""UPDATE materials SET status='failed',failure_stage='restart'
            WHERE id IN (SELECT material_id FROM media_jobs WHERE state='failed')
            AND status IN ('queued','transcribing','checking','saving','saving_recording','creating_card')""")
        db.execute("""UPDATE materials SET status='queued',failure_stage=NULL
            WHERE id IN (SELECT material_id FROM media_jobs WHERE state='queued')
            AND generation_state='ready'""")


SAVE_DELAYS = (30, 120, 600, 1800)


def defer_save(job):
    """Release only this claim. Retain the checked text and ASR checkpoint."""
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute("""SELECT attempts FROM media_jobs WHERE material_id=? AND user_id=?
            AND state='running' AND claim_token=? AND phase='saving' AND checked_status='passed'
            AND transcript_json IS NOT NULL""",
            (job['material_id'], job['user_id'], job['claim_token'])).fetchone()
        if not row or not 1 <= row['attempts'] <= len(SAVE_DELAYS):
            return False
        now = int(time.time())
        db.execute("""UPDATE media_jobs SET state='queued',claim_token=NULL,updated_at=?
                    WHERE material_id=? AND user_id=?""", (now, job['material_id'], job['user_id']))
        db.execute("""UPDATE materials SET status='queued',failure_stage='saving',updated_at=?
                    WHERE id=? AND user_id=?""", (now, job['material_id'], job['user_id']))
        return True


def claim_next(allowed_users):
    """The oldest receipt is claimed atomically; revoked users never download."""
    allowed_users = set(allowed_users)
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        for row in db.execute("SELECT * FROM media_jobs WHERE state='queued' ORDER BY rowid").fetchall():
            if (row['phase'] == 'saving' and 1 <= row['attempts'] <= len(SAVE_DELAYS)
                    and row['updated_at'] + SAVE_DELAYS[row['attempts'] - 1] > time.time()):
                continue
            material = db.execute('SELECT generation_state FROM materials WHERE id=?', (row['material_id'],)).fetchone()
            if row['user_id'] not in allowed_users or not material or material['generation_state'] != 'ready':
                db.execute("UPDATE media_jobs SET state='paused' WHERE material_id=?", (row['material_id'],))
                db.execute("UPDATE materials SET status='failed',failure_stage='access' WHERE id=? AND generation_state='ready'", (row['material_id'],))
                continue
            token = store._id()
            db.execute("UPDATE media_jobs SET state='running',attempts=attempts+1,claim_token=?,updated_at=? WHERE material_id=? AND state='queued'",
                       (token,int(time.time()),row['material_id']))
            return dict(db.execute('SELECT * FROM media_jobs WHERE material_id=?', (row['material_id'],)).fetchone())
    return None


def checkpoint(job, phase, *, transcript=None, raw_text=None, duration=None, checked_status=None):
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        fields = {'phase':phase,'updated_at':int(time.time())}
        if transcript is not None:
            fields['transcript_json'] = json.dumps(transcript,ensure_ascii=False)
        if checked_status is not None:
            fields['checked_status'] = checked_status
        changed = db.execute('UPDATE media_jobs SET '+','.join(key+'=?' for key in fields)+
                             " WHERE material_id=? AND user_id=? AND state='running' AND claim_token=?",
                             (*fields.values(),job['material_id'],job['user_id'],job['claim_token']))
        if changed.rowcount != 1:
            raise RuntimeError('Local job claim lost')
        if raw_text is not None:
            db.execute('UPDATE materials SET raw_text=?,duration=?,updated_at=? WHERE id=? AND user_id=?',
                       (raw_text,duration,int(time.time()),job['material_id'],job['user_id']))


def finish(job, status, *, failure_stage=None):
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        changed = db.execute("UPDATE media_jobs SET state=?,claim_token=NULL,updated_at=? WHERE material_id=? AND user_id=? AND state='running' AND claim_token=?",
                             ('failed' if status=='failed' else 'done',int(time.time()),job['material_id'],job['user_id'],job['claim_token']))
        if changed.rowcount != 1:
            raise RuntimeError('Local job claim lost')
        db.execute('UPDATE materials SET status=?,failure_stage=?,updated_at=? WHERE id=? AND user_id=?',
                   (status,failure_stage,int(time.time()),job['material_id'],job['user_id']))


def retry(material_id, user_id, *, cabinet=False):
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('''SELECT j.state,m.generation_state,m.draft_id,m.failure_stage,m.recording_name,
                         j.source_recording_name,j.file_id FROM media_jobs j JOIN materials m ON m.id=j.material_id
                         WHERE j.material_id=? AND j.user_id=?''',
                         (material_id,user_id)).fetchone()
        if (not row or row['state']!='failed' or row['generation_state']!='ready' or row['draft_id']
                or row['failure_stage'] in PERMANENT_MEDIA_FAILURES):
            return False
        if cabinet and not (row["recording_name"] or row["source_recording_name"]
                            or row["file_id"].startswith("miniapp:")
                            or row["file_id"] in {"talk-recording", "zoom-rtms", "telemost-recording"}):
            return False
        db.execute("""UPDATE media_jobs SET state='queued',attempts=0,claim_token=NULL,
                     chat_id=CASE WHEN ? THEN 0 ELSE chat_id END,
                     status_message_id=CASE WHEN ? THEN NULL ELSE status_message_id END
                     WHERE material_id=? AND user_id=?""", (cabinet, cabinet, material_id, user_id))
        db.execute("UPDATE materials SET status='queued',failure_stage=NULL WHERE id=? AND user_id=?", (material_id,user_id))
        return True


def pending_upload(ident, user_id):
    with store._connect() as db:
        return _job(db.execute('SELECT * FROM pending_uploads WHERE id=? AND user_id=? AND claimed=0 AND created_at>=?',
                               (ident,user_id,int(time.time())-3600)).fetchone())
