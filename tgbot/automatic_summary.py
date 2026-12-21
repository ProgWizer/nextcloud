"""Automatic generation for newly accepted meeting recordings of every source."""
import identity
import workflow_store as store


def initialize():
    with store._connect() as db:
        db.execute("CREATE TABLE IF NOT EXISTS automatic_summary_materials(material_id TEXT PRIMARY KEY)")


def enroll(material_id):
    initialize()
    with store._connect() as db:
        db.execute("INSERT OR IGNORE INTO automatic_summary_materials VALUES(?)", (material_id,))


def owns(item):
    initialize()
    with store._connect() as db:
        return bool(db.execute("SELECT 1 FROM automatic_summary_materials WHERE material_id=?",
                               (item['id'],)).fetchone())


async def generate_ready(backend, bot):
    from media_runner import Messenger
    from material_ui import can_prepare_protocol
    initialize()
    with store._connect() as db:
        rows = [dict(row) for row in db.execute("""SELECT m.* FROM materials m
            JOIN automatic_summary_materials a ON a.material_id=m.id
            JOIN media_jobs j ON j.material_id=m.id AND j.state='done'
            WHERE m.kind='meeting' AND m.status='passed' AND m.generation_state='ready'
            AND m.cloud_saved=1 AND m.cloud_access=1 AND m.capture_partial=0
            ORDER BY m.created_at LIMIT 20""")]
    for item in rows:
        user = item['user_id']
        if user not in backend.allowed_user_ids() or not can_prepare_protocol(item):
            continue
        with identity.acting_as(user):
            await identity.validate_current()
            try:
                claimed = store.claim_generation(item['id'], user, store.generation_version(item),claim_prefix='auto:summary:')
            except store.MaterialNeedsLocalReview:
                continue
            if claimed:
                # Publication and participant dispatch remain separate confirmed actions.
                await backend.generate_protocol(claimed, Messenger(bot, 0))



def recover():
    """Only the automatic consumer reconciles its uncertain model claims."""
    import time
    with store._connect() as db:
        db.execute("""UPDATE materials SET generation_state='attention',failure_stage='protocol_interrupted',updated_at=?
            WHERE generation_state='generating' AND generation_nonce LIKE 'auto:summary:%'""",(int(time.time()),))


async def serve(backend,bot):
    import asyncio
    import logging
    import bitrix_schedule
    recover()
    while True:
        try:
            await generate_ready(backend,bot)
            await bitrix_schedule.generate_ready(backend,bot)
        except asyncio.CancelledError:
            raise
        except MemoryError:
            raise
        except Exception as error:
            logging.warning('Automatic summary unavailable (%s)',type(error).__name__)
        await asyncio.sleep(3)
