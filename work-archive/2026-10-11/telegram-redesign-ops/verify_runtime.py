"""Read-only runtime verification without credentials or meeting contents."""
import asyncio
import json
import os
import sqlite3

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
import healthcheck
import nextcloud_objects as nc

async def main():
    client = Bot(os.environ['BOT_TOKEN'],session=AiohttpSession(api=TelegramAPIServer.from_base(
        os.environ['TELEGRAM_API_BASE'],is_local=True)))
    try:
        me = await client.get_me()
        commands = await client.get_my_commands()
        assert {'start','materials','task','tasks','reprocess','cancel'} <= {c.command for c in commands}
        boards, collectives, calendars = await asyncio.gather(nc.list_boards(),nc.list_collectives(),nc.list_calendars())
        assert boards and collectives and calendars
        with sqlite3.connect(os.environ['REVIEW_DB_PATH']) as db:
            assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            assert {'drafts','items','api_approvals','materials','pending_uploads','input_modes'} <= tables
        assert healthcheck.main() == 0
        assert os.environ.get('ALLOWED_TELEGRAM_USER_IDS','').strip()
        print(json.dumps({'bot_username':me.username,'commands':[c.command for c in commands],
            'health':'passed','database_integrity':'ok','deck_boards':len(boards),
            'collectives':len(collectives),'writable_calendars':len(calendars),
            'allowlist_configured':True,'external_protocol_configured':bool(os.environ.get('OPENAI_API_KEY','').strip()),
            'whisper_model':os.environ.get('WHISPER_MODEL'),'batch':os.environ.get('WHISPER_BATCH_SIZE'),
            'moderator':os.environ.get('OLLAMA_MODEL')},ensure_ascii=False))
    finally:
        await client.session.close()

asyncio.run(main())
