"""Explicit process ownership for the staged split; fail closed on unknown roles."""
import os
import workflow_store as store
from bot_lock import validate_role

TELEGRAM = frozenset({'telegram_polling','identity_updates'})
AUTOMATIC = frozenset({'automatic_protocols'})
SUMMARY = frozenset({'summary_commands'})
CORE = frozenset({'media_processing','file_access','web_commands','protocol_delivery',
                  'telemost_results','telemost_calendar','bitrix_calendar','bitrix_inbox',
                  'bitrix_files','zoom_results'})


def current_role():
    return validate_role(os.getenv('MEETINGBOT_ROLE','legacy'))


def worker_enabled(role,name):
    validate_role(role)
    if name not in CORE | TELEGRAM | SUMMARY | AUTOMATIC | {'runtime_status'}:
        raise ValueError('Worker ownership is not defined')
    return name == 'runtime_status' or role == 'legacy' or name in (CORE if role=='core' else SUMMARY if role=='summary' else AUTOMATIC if role=='automatic' else TELEGRAM)


def require_schema():
    """Telegram checks the existing contract; migrations belong to core."""
    with store._connect() as db:
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'materials','identities','identity_flows','telegram_protocol_jobs','media_jobs'} <= tables:
            raise RuntimeError('Core state must be initialized before Telegram startup')
