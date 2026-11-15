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
    with store._connect() as db:
        row = db.execute("SELECT created_at FROM wiki_inputs WHERE user_id=?", (user,)).fetchone()
    return {"expired": row[0] < int(time.time())-1800} if row else None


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
    return bool(re.match(r"(?is)^\s*(?:как|где|кто|когда|каков[а-я]*|что|how|where|who|when)\b.{2,}\?\s*$", text))


def allowed(message, user):
    return bool(message and ui.authorized(user) and message.chat.type == "private" and message.chat.id == user)


def buttons(sources=()):
    rows = [[InlineKeyboardButton(text=f'{source["number"]}. {source["title"]}'[:60], url=source["url"])]
            for source in sources]
    rows += [[ui.button("Ещё вопрос", "w:ask"), ui.button("Раздел Wiki", "w:scopes:0")],
             [ui.button(ui.HOME, "m:home")]]
    return ui.markup(rows)


async def begin(message, user):
    from miniapp_tools import running_in_cabinet
    prepare(user)
    if not running_in_cabinet.get():
        with store._connect() as db:
            db.execute("INSERT OR REPLACE INTO wiki_inputs VALUES(?,?)", (user, int(time.time())))
    await message.answer("Задайте вопрос по доступным статьям Wiki, например «Как подключить бота к Zoom?».\n"
                         "Можно выбрать раздел для поиска. Отмена — /cancel.", reply_markup=buttons())


async def respond(message, user, question):
    from miniapp_tools import running_in_cabinet
    if not 3 <= len(question.strip()) <= 2000:
        await message.answer("Задайте вопрос длиной от 3 до 2000 символов.")
        return
    if not running_in_cabinet.get():
        clear_input(user)
    await message.answer("Ищу в доступной Wiki и проверяю актуальные источники…")
    try:
        result = await wiki_answers.answer(question, scope=scope(user))
        labels = {
            "answered": "По актуальным статьям Wiki:",
            "sources": "Короткий ответ не подтверждён. Нашёл связанные статьи и выдержки:",
            "not_found": "Нужную инструкцию в прочитанных доступных статьях Wiki не нашёл. Уточните вопрос или добавьте действующую инструкцию.",
            "clarify": "Найдено несколько вариантов инструкции. Уточните раздел Wiki или процесс:",
            "changed": "Источники или доступ изменились во время поиска. Повторите вопрос для актуальной проверки.",
        }
        lines = [labels[result["status"]]]
        for fragment in result["fragments"]:
            lines += ["", fragment["quote"], f'Источник [{fragment["number"]}].']
        if result["sources"]:
            lines += ["", *[f'[{source["number"]}] {source["title"]}' for source in result["sources"]]]
        if result["warnings"]:
            lines += ["", "Поиск неполный: "+" ".join(result["warnings"])[:400]]
        if result["status"] == "not_found" and result["excluded"]:
            lines.append("Проекты, архивные и заменённые инструкции исключены из действующих источников.")
        text = "\n".join(lines)
        html = rich_ui.heading("Ответ Wiki") + rich_ui.paragraph(text)
        await rich_ui.send(message, text, buttons(result["sources"]), html=html)
    except ValueError as exc:
        await message.answer(str(exc), reply_markup=buttons())
    except Exception as exc:
        logging.warning("Wiki question unavailable (%s)", type(exc).__name__)
        await message.answer("Не удалось проверить Wiki и права. Повторите вопрос после восстановления доступа.",
                             reply_markup=buttons())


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
    user = query.from_user.id
    if not allowed(query.message, user):
        await query.answer("Нет доступа.", show_alert=True)
        return
    await query.answer()
    parts = query.data.split(":")
    try:
        if parts[1] == "ask":
            await begin(query.message, user)
        elif parts[1] in {"scopes", "scope"}:
            collectives = await nc.list_collectives(include_readonly=True)
            if parts[1] == "scope":
                chosen = int(parts[2])
                if chosen and not any(int(entry["id"]) == chosen for entry in collectives):
                    raise ValueError("Раздел больше не доступен. Выберите другой.")
                scope(user, chosen or None)
                await begin(query.message, user)
                return
            page = min(max(0, int(parts[2])), max(0, (len(collectives)-1)//15))
            rows = [[ui.button("Все доступные разделы", "w:scope:0")]]
            rows += [[ui.button(str(entry["name"]), f'w:scope:{int(entry["id"])}')]
                     for entry in collectives[page*15:(page+1)*15]]
            if page:
                rows.append([ui.button("← Назад", f"w:scopes:{page-1}")])
            if (page+1)*15 < len(collectives):
                rows.append([ui.button("Дальше →", f"w:scopes:{page+1}")])
            await query.message.answer("В каком разделе искать? Показаны текущие доступы вашего аккаунта.",
                                       reply_markup=ui.markup(rows), parse_mode=None)
    except (ValueError, IndexError, KeyError) as exc:
        await query.message.answer(str(exc) if isinstance(exc, ValueError) else "Откройте Wiki заново.")
    except Exception as exc:
        logging.warning("Wiki scope unavailable (%s)", type(exc).__name__)
        await query.message.answer("Не удалось проверить доступные разделы Wiki.")


async def consume_text(message):
    user = message.from_user.id
    pending = input_request(user)
    if not pending:
        return False
    if pending["expired"]:
        clear_input(user)
        await message.answer("Время ввода вопроса истекло. Нажмите «Спросить Wiki» заново.")
        return True
    await respond(message, user, message.text or "")
    return True
