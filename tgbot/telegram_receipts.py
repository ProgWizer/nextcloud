"""Durable admission before polling acknowledgement; no automatic external replay."""
import asyncio
import hashlib
import logging
import time

from aiogram import Dispatcher
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.types import ReplyKeyboardRemove, Update

import workflow_store as store

KEYBOARD_REVISION = 3


def initialize_keyboard():
    with store._connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS telegram_keyboards(
            telegram_id INTEGER PRIMARY KEY, revision INTEGER NOT NULL)""")


async def refresh_keyboard(bot, user, update):
    from material_ui import menu_keyboard

    with store._connect() as db:
        previous = db.execute("SELECT revision FROM telegram_keyboards WHERE telegram_id=?", (user,)).fetchone()
    if previous and previous[0] == KEYBOARD_REVISION:
        return
    message = update.message or update.callback_query.message
    if message.chat.type != "private" or message.chat.id != user:
        return
    try:
        await bot.send_message(user, "Обновляю кнопки под полем сообщения.", reply_markup=ReplyKeyboardRemove())
        command = (update.message.text or "").split() if update.message else []
        if not command or command[0].split("@")[0] != "/start" or len(command) > 1:
            await bot.send_message(user, "Нижние кнопки обновлены. Все команды находятся слева.",
                                   reply_markup=menu_keyboard())
    except Exception as exc:
        logging.warning("Telegram keyboard refresh deferred (%s)", type(exc).__name__)
        return
    with store._connect() as db:
        db.execute("INSERT OR REPLACE INTO telegram_keyboards VALUES(?,?)", (user, KEYBOARD_REVISION))


def text_key(message, user_id):
    bot_id = getattr(getattr(message,'bot',None),'id',0)
    return f'telegram:{bot_id}:{user_id}:{message.chat.id}:{message.message_id}'


def identity(bot_id, update):
    if update.message and update.message.from_user:
        event = update.message
        key = f'message:{event.chat.id}:{event.message_id}'
        return hashlib.sha256(f'{bot_id}:{key}'.encode()).hexdigest()[:32],event.from_user.id,event.chat.id
    if update.callback_query and update.callback_query.message:
        event = update.callback_query
        return hashlib.sha256(f'{bot_id}:callback:{event.id}'.encode()).hexdigest()[:32],event.from_user.id,event.message.chat.id
    return None


def receive(bot_id, update, allowed):
    from identity_ui import is_credential_reply
    if is_credential_reply(update.message, bot_id):
        return None
    owner = identity(bot_id,update)
    if owner is None or owner[1] not in allowed:
        return None
    key,user,chat = owner
    # Save fields received from Telegram, including nested objects. Aiogram adds
    # non-JSON Default values to missing fields such as link preview options.
    payload = update.model_dump_json(exclude_none=True, exclude_unset=True)
    now = int(time.time())
    with store._connect() as connection:
        connection.execute('''INSERT OR IGNORE INTO telegram_receipts
            (receipt_key,bot_id,user_id,chat_id,payload_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?)''',
            (key,bot_id,user,chat,payload,now,now))
    return owner


def claim(key, replay_safe):
    with store._connect() as connection:
        changed = connection.execute("UPDATE telegram_receipts SET phase='running',replay_safe=?,updated_at=? WHERE receipt_key=? AND phase='pending'",
                                     (int(replay_safe),int(time.time()),key))
    return changed.rowcount == 1


def finish(key, phase):
    with store._connect() as connection:
        connection.execute('''UPDATE telegram_receipts SET phase=?,updated_at=?,
            payload_json=CASE WHEN ?='done' THEN NULL ELSE payload_json END WHERE receipt_key=?''',
            (phase,int(time.time()),phase,key))


def attention(user_id, limit=8, offset=0):
    with store._connect() as connection:
        rows = connection.execute("SELECT * FROM telegram_receipts WHERE user_id=? AND phase='attention' ORDER BY created_at DESC,rowid DESC LIMIT ? OFFSET ?",
                                  (user_id,limit,max(0,offset))).fetchall()
    return [dict(row) for row in rows]


def attention_message(user_id, receipt_key):
    with store._connect() as connection:
        row = connection.execute("SELECT * FROM telegram_receipts WHERE user_id=? AND receipt_key=? AND phase='attention'",
                                 (user_id,receipt_key)).fetchone()
    return dict(row) if row else None


def recover(bot_id, allowed):
    with store._connect() as connection:
        connection.execute("UPDATE telegram_receipts SET phase=CASE WHEN replay_safe=1 THEN 'pending' ELSE 'attention' END WHERE bot_id=? AND phase='running'",(bot_id,))
        rows = connection.execute("SELECT * FROM telegram_receipts WHERE bot_id=? AND phase='pending' ORDER BY rowid",(bot_id,)).fetchall()
    return [row for row in rows if row['user_id'] in allowed]


def may_replay(update):
    """Only local text admission/media queues have stable operation identities."""
    message = update.message
    if message is None:
        return False
    user = message.from_user.id
    from telemost_ui import links
    if links(message):
        # Durable telemost_inputs prevents a replay from starting a second capture,
        # even when the original meeting has already ended before recovery.
        return True
    if store.get_input_mode(user) in {"direction", "telemost"}:
        return False
    from review_ui import _deck_edit_requests
    from personal_tasks import get_input
    from calendar_read import input_request
    from wiki_ui import input_request as wiki_input, natural_question
    if store.get_edit_request(user) or user in _deck_edit_requests or get_input(user) or input_request(user) or wiki_input(user):
        return False
    if message.text:
        from material_ui import MENU_LABELS
        text = message.text.strip()
        if natural_question(text):
            return False
        return bool(text and text not in MENU_LABELS and
                    (not text.startswith('/') or text.split()[0].split('@')[0] in {'/task', '/event'}))
    return bool(message.document or message.audio or message.voice or message.video or message.video_note)


class DurableDispatcher(Dispatcher):
    def __init__(self, allowed_user_ids, *, refresh_keyboards=False, **kwargs):
        super().__init__(**kwargs)
        from identity_ui import IdentityMiddleware
        self.update.outer_middleware(IdentityMiddleware())
        self.allowed_user_ids = allowed_user_ids
        self.refresh_keyboards = refresh_keyboards
        self.owner_locks = {}
        self.owner_revisions = {}

    async def _listen_updates(self, bot, **kwargs):
        async for update in super()._listen_updates(bot, **kwargs):
            # The parent advances getUpdates.offset only after this yield resumes.
            # A storage failure propagates and terminates polling before that ACK.
            receive(bot.id,update,self.allowed_user_ids())
            yield update

    async def feed_update(self, bot, update, **kwargs):
        from identity_ui import credential_reply, is_credential_reply
        if is_credential_reply(update.message, bot.id):
            user = update.message.from_user.id
            async with self.owner_locks.setdefault(user, asyncio.Lock()):
                try:
                    await credential_reply(update.message.as_(bot), user in self.allowed_user_ids())
                except Exception as exc:
                    logging.warning("Credential update could not be processed (%s)", type(exc).__name__)
            return None
        owner = receive(bot.id,update,self.allowed_user_ids())
        if owner is None:
            return await super().feed_update(bot,update,**kwargs)
        key,user,chat = owner
        async with self.owner_locks.setdefault(user,asyncio.Lock()):
            if not claim(key,may_replay(update)):
                return UNHANDLED
            self.owner_revisions[user] = self.owner_revisions.get(user, 0) + 1
            try:
                if self.refresh_keyboards and chat == user:
                    await refresh_keyboard(bot, user, update)
                result = await super().feed_update(bot,update,**kwargs)
            except Exception as exc:
                finish(key,'attention')
                logging.warning('Received action needs review (%s)',type(exc).__name__)
                try:
                    await bot.send_message(chat,'Сообщение сохранено, но действие завершилось с ошибкой. '
                        'Откройте «Мои материалы» → «Прерванные действия» и проверьте результат.')
                except Exception:
                    pass
                return UNHANDLED
            finish(key,'done')
            return result

    async def resume_received(self, bot):
        for row in recover(bot.id,self.allowed_user_ids()):
            update = Update.model_validate_json(row['payload_json'],context={'bot':bot})
            await self.feed_update(bot,update)
