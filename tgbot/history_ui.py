"""On-demand personal project history; all pagination rechecks native permissions."""
from datetime import datetime, timedelta
import json
import logging
import os
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton

import material_ui as ui
import project_history as history
import workflow_store as store
import display_dates as dates
import activity_text

router = Router(name="project_history")
LABEL = "История проектов"


def initialize():
    with store._connect() as db:
        db.execute("CREATE TABLE IF NOT EXISTS history_views(user_id INTEGER PRIMARY KEY,value_json TEXT NOT NULL)")


def options(user, value=None):
    if value is not None:
        history.period(value["first"], value["last"])
        with store._connect() as db:
            db.execute("INSERT OR REPLACE INTO history_views VALUES(?,?)", (user, json.dumps(value)))
    with store._connect() as db:
        row = db.execute("SELECT value_json FROM history_views WHERE user_id=?", (user,)).fetchone()
    return json.loads(row[0]) if row else default()


def default(days=7):
    today = datetime.now(ZoneInfo(os.getenv("MEETING_TIMEZONE", "Europe/Moscow"))).date()
    return {"first": (today-timedelta(days=days-1)).isoformat(), "last": today.isoformat()}


def parse_args(text):
    args = text.split()[1:]
    value = default()
    if args and "=" not in args[0]:
        if len(args) < 2:
            raise ValueError("Укажите обе даты: /history 2026-10-01 2026-10-20")
        value.update(first=args.pop(0), last=args.pop(0))
    for arg in args:
        name, sep, raw = arg.partition("=")
        name = {"wiki": "collective"}.get(name, name)
        if sep != "=" or name not in {"board", "collective", "card"}:
            raise ValueError("Фильтр: board=ID, wiki=ID или card=ID.")
        value[name] = history.positive(raw)
    if "collective" in value and ({"board", "card"} & value.keys()):
        raise ValueError("Выберите доску/карточку или раздел Wiki для этого запроса.")
    history.period(value["first"], value["last"])
    return value


def allowed(message, user):
    return bool(message and ui.authorized(user) and message.chat.type == "private" and message.chat.id == user)


def prepare(user):
    from wiki_ui import prepare as clear_other_inputs
    clear_other_inputs(user)


async def show(message, user, page=0):
    value = options(user)
    result = await history.collect(**value)
    rows = result["events"]
    last = max(0, (len(rows)-1)//6)
    page = min(max(0, page), last)
    moment = dates.moment
    rows = [{**row, "subject": activity_text.display(row)} for row in rows]
    lines = [f'История: {dates.day(value["first"])} — {dates.day(value["last"])}',
             f'Найдено: {len(rows)}; страница {page+1}/{last+1}.',
             "Начало наблюдений: "+(moment(result["observed_since"]) if result["observed_since"] else "нет успешного чтения")]
    coverage = result["coverage"]
    if coverage["oldest"] is not None:
        lines.append("Самая ранняя прочитанная запись: "+moment(coverage["oldest"]))
    links = {}
    for index, row in enumerate(rows[page*6:(page+1)*6], start=page*6+1):
        resource = row["resource"]
        actor = row["actor_uid"] or "автор не указан источником"
        lines += ["", f'{index}. {resource["title"][:100]}',
                  moment(row["occurred_at"])+f" · {actor[:100]}",
                  row["subject"][:270]+("…" if len(row["subject"]) > 270 else "")]
        if row["cached"]:
            lines.append("Ранее сохранённая запись журнала; текущий доступ к объекту проверен.")
        links.setdefault(resource["url"], (index, resource["title"]))
    if not rows:
        lines += ["", "В проверенной части истории подходящих событий нет."]
    lines += ["", "Ограничения:", *result["warnings"]]
    text = "\n".join(lines)
    buttons = [[InlineKeyboardButton(text=f"{number}. {title}"[:60], url=url)]
               for url, (number, title) in links.items()]
    nav = []
    if page:
        nav.append(ui.button("← Назад", f"h:list:{page-1}"))
    if page < last:
        nav.append(ui.button("Дальше →", f"h:list:{page+1}"))
    if nav:
        buttons.append(nav)
    buttons += [[ui.button("За 7 дней", "h:days:7"), ui.button("За 30 дней", "h:days:30")],
                [ui.button("Доска", "h:boards:0"), ui.button("Раздел Wiki", "h:wikis:0")],
                [ui.button("Обновить", f"h:list:{page}"), ui.button(ui.HOME, "m:home")]]
    # Keep every limitation visible even with a long translated subject.
    if len(text) > 4000:
        text = "\n".join(lines[:4])+"\n\n"+\
               "\n\n".join(f'{moment(row["occurred_at"])} · {row["actor_uid"][:60] or "автор неизвестен"}\n'
                           f'{row["resource"]["title"][:65]}: {row["subject"][:130]}'
                           for row in rows[page*6:(page+1)*6])+\
               "\n\nОграничения:\n"+"\n".join(result["warnings"])
    await message.answer(text[:4096], reply_markup=ui.markup(buttons), parse_mode=None)


async def sources(message, user, mode, page):
    available, _ = await history.resources()
    kind = "board" if mode == "boards" else "wiki"
    values = {}
    for (entry_kind, ident), resource in available.items():
        if entry_kind != kind:
            continue
        if mode == "wikis":
            collective = resource["entry"]["collective"]
            values[int(collective["id"])] = str(collective["name"])
        else:
            values[ident] = resource["title"]
    entries = sorted(values.items(), key=lambda pair: (pair[1], pair[0]))
    page = min(max(0, page), max(0, (len(entries)-1)//15))
    rows = [[ui.button("Все доступные объекты", "h:scope:all:0")]]
    rows += [[ui.button(title, f'h:scope:{"board" if mode == "boards" else "collective"}:{ident}')]
             for ident, title in entries[page*15:(page+1)*15]]
    if page:
        rows.append([ui.button("← Назад", f"h:{mode}:{page-1}")])
    if (page+1)*15 < len(entries):
        rows.append([ui.button("Дальше →", f"h:{mode}:{page+1}")])
    rows.append([ui.button(ui.HOME, "m:home")])
    await message.answer("Выберите текущий доступный источник истории.", reply_markup=ui.markup(rows))


@router.message(Command("history"))
@router.message(F.text == LABEL)
async def entry_message(message):
    user = message.from_user.id
    if not allowed(message, user):
        return
    try:
        prepare(user)
        options(user, parse_args(message.text) if message.text.startswith("/") else default())
        await show(message, user)
    except ValueError as exc:
        await message.answer(str(exc))
    except Exception as exc:
        logging.warning("History unavailable (%s)", type(exc).__name__)
        await message.answer("Не удалось проверить личный журнал и текущие права. Повторите запрос позже.")


@router.callback_query(F.data.startswith("h:"))
async def callback(query):
    user = query.from_user.id
    if not allowed(query.message, user):
        await query.answer("Нет доступа.", show_alert=True)
        return
    await query.answer()
    parts = query.data.split(":")
    try:
        prepare(user)
        value = options(user)
        if parts[1] == "days" and parts[2] in {"7", "30"}:
            options(user, {**value, **default(int(parts[2]))})
        elif parts[1] == "card":
            options(user, {**default(30), "card": history.positive(parts[2])})
        elif parts[1] == "scope":
            if parts[2] not in {"all", "board", "collective"}:
                raise ValueError("Откройте историю заново.")
            value = {key: value[key] for key in ("first", "last")}
            if parts[2] != "all":
                value[parts[2]] = history.positive(parts[3])
            options(user, value)
        elif parts[1] in {"boards", "wikis"}:
            await sources(query.message, user, parts[1], int(parts[2]))
            return
        elif parts[1] != "list":
            raise ValueError("Откройте историю заново.")
        await show(query.message, user, int(parts[2]) if parts[1] == "list" else 0)
    except (ValueError, IndexError, KeyError) as exc:
        await query.message.answer(str(exc) if isinstance(exc, ValueError) else "Откройте историю заново.")
    except Exception as exc:
        logging.warning("History unavailable (%s)", type(exc).__name__)
        await query.message.answer("Не удалось проверить личный журнал и текущие права. Повторите запрос позже.")
