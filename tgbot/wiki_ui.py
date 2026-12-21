"""Private Wiki questions and source scope; no question becomes a task by replay."""
import logging
import re
import time

from aiogram import F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton

import material_ui as ui
import rich_ui
import nextcloud_objects as nc
import wiki_answers
import workflow_store as store

router = Router(name="wiki_questions")
LABEL = "Спросить Wiki"


def initialize():
    with store._connect() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS wiki_preferences(user_id INTEGER PRIMARY KEY,scope_id INTEGER);
            CREATE TABLE IF NOT EXISTS wiki_inputs(user_id INTEGER PRIMARY KEY,created_at INTEGER NOT NULL);
        """)


def scope(user, value=False):
    with store._connect() as db:
        if value is not False:
            if value is not None and (type(value) is not int or value <= 0):
                raise ValueError("Выберите раздел Wiki заново.")
            db.execute("INSERT OR REPLACE INTO wiki_preferences VALUES(?,?)", (user, value))
        row = db.execute("SELECT scope_id FROM wiki_preferences WHERE user_id=?", (user,)).fetchone()
    return row[0] if row else None


def clear_input(user):
    with store._connect() as db:
        db.execute("DELETE FROM wiki_inputs WHERE user_id=?", (user,))


def input_request(user):
    return None


def prepare(user):
    from miniapp_tools import running_in_cabinet
    if running_in_cabinet.get():
        return
    store.clear_edit_request(user)
    store.cancel_ready_actions(user)
    store.set_input_mode(user, None)
    import material_checks
    material_checks.clear_input(user)
    from review_ui import _deck_edit_requests
    _deck_edit_requests.pop(user, None)


def natural_question(text):
    return False


def allowed(message, user):
    return bool(message and ui.authorized(user) and message.chat.type == "private" and message.chat.id == user)


def buttons(sources=()):
    rows = [[InlineKeyboardButton(text=f'{source["number"]}. {source["title"]}'[:60], url=source["url"])]
            for source in sources]
    rows += [[ui.button("Ещё вопрос", "w:ask"), ui.button("Раздел Wiki", "w:scopes:0")],
             [ui.button(ui.HOME, "m:home")]]
    return ui.markup(rows)


async def begin(message, user):
    await message.answer("Откройте материалы встречи. Работа с Collectives отключена.")


async def respond(message, user, question):
    await message.answer("Работа с Collectives отключена.")


@router.message(Command("wiki"))
@router.message(F.text == LABEL)
async def entry_message(message):
    user = message.from_user.id
    if not allowed(message, user):
        return
    parts = (message.text or "").split(maxsplit=1)
    if (message.text or "").startswith("/") and len(parts) > 1:
        prepare(user)
        await respond(message, user, parts[1])
    else:
        await begin(message, user)


@router.message(F.text)
async def natural_message(message):
    if not natural_question(message.text or ""):
        raise SkipHandler()
    user = message.from_user.id
    if not allowed(message, user):
        return
    import calendar_read
    import material_checks
    import personal_tasks
    from review_ui import _deck_edit_requests
    if (store.get_edit_request(user) or user in _deck_edit_requests or store.get_input_mode(user)
            or calendar_read.input_request(user) or material_checks.input_request(user) or personal_tasks.get_input(user)):
        raise SkipHandler()
    await respond(message, user, message.text)


@router.callback_query(F.data.startswith("w:"))
async def callback(query):
    await query.answer("Работа с Collectives отключена.")


async def consume_text(message):
    return False
