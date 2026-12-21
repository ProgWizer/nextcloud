"""Calendar agenda, explicit sources/settings, and scoped free-time suggestions."""
from datetime import date, datetime, time, timedelta
import hashlib
import logging
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.filters import Command

import calendar_read as calendars
import material_ui as ui
import nextcloud_objects as nc
import rich_ui
import workflow_store as store

router = Router(name="calendar")
TODAY, FREE = "Встречи сегодня", "Свободное время"
WEEKDAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
PROMPTS = {"range": "Укажите первую и последнюю даты включительно: 2026-10-20 2026-10-23 (до 31 дня).",
           "hours": "Укажите начало и конец рабочего дня: 09:00 18:00.",
           "weekdays": "Укажите рабочие дни числами через запятую: 1,2,3,4,5 (1 — понедельник, 7 — воскресенье).",
           "timezone": "Укажите часовой пояс, например Europe/Moscow.",
           "duration": "Укажите длительность встречи в минутах, например 45.",
           "buffer": "Укажите буфер до и после каждой встречи в минутах, например 15; 0 — без буфера."}


def allowed(message, user):
    return bool(message and ui.authorized(user) and message.chat.type == "private" and message.chat.id == user)


def today(user):
    return datetime.now(ZoneInfo(calendars.preferences(user)["timezone"])).date()


def key(calendar):
    return hashlib.sha256(calendar["url_path"].encode()).hexdigest()[:12]


def dates(user, first=None, last=None):
    prefs = calendars.preferences(user)
    first = date.fromisoformat(first or prefs.get("view_first") or today(user).isoformat())
    last = date.fromisoformat(last or prefs.get("view_last") or first.isoformat())
    if not 0 <= (last-first).days < 31:
        raise ValueError("Период должен составлять от 1 до 31 дня.")
    return first, last


async def show(message, user, mode="agenda", page=0):
    prefs = calendars.preferences(user, {"view_mode": mode})
    first, last = dates(user)
    result = await calendars.agenda(user, first, last)
    zone = ZoneInfo(prefs["timezone"])
    start, end = datetime.combine(first, time.min, zone), datetime.combine(last+timedelta(days=1), time.min, zone)
    heading = "Встречи" if mode == "agenda" else FREE
    period = f"{first:%d.%m.%Y}" if first == last else f"{first:%d.%m}–{last:%d.%m.%Y}"
    lines = [f"{heading} · {period} ({'МСК' if zone.key == 'Europe/Moscow' else zone.key})"]
    entries = []
    for event in result["events"]:
        if event["start"] >= end or event["end"] < start or (event["end"] == start and event["start"] != event["end"]):
            continue
        a, b = event["start"].astimezone(zone), event["end"].astimezone(zone)
        period = ("весь день" if event["all_day"] else f"{a:%H:%M}–{b:%H:%M}"
                  if a.date() == b.date() else f"{a:%H:%M}–{b:%d.%m %H:%M}")
        if event["all_day"] and (b - timedelta(seconds=1)).date() != a.date():
            period += f" до {(b-timedelta(seconds=1)):%d.%m}"
        title = str(event["title"] or "Встреча")[:180]
        entries.append((max(a, start), period, title + (" · не занимает время" if not event["busy"] else "")))
    if mode == "free":
        try:
            slots = calendars.free_intervals(result)
            entries.extend((a, f"{a:%H:%M}–{b:%H:%M}", "Свободно") for a, b in slots)
            if not slots:
                lines.append("Подходящих свободных интервалов нет.")
        except ValueError as exc:
            lines.append(str(exc))
    elif not entries:
        lines.append("В прочитанных календарях встреч нет." if not result["complete"] else "Встреч нет.")
    if result["warnings"]:
        lines.append("Данные неполны:\n"+"\n".join(result["warnings"][:5]))
    entries.sort(key=lambda entry: entry[0])
    pages = max(1, (len(entries)+11)//12)
    page = min(max(0, page), pages-1)
    html = [rich_ui.heading(lines[0]), *(rich_ui.paragraph(line) for line in lines[1:])]
    table_rows = []
    previous_day = None
    for stamp, hours, entry in entries[page*12:(page+1)*12]:
        if stamp.date() != previous_day:
            if table_rows:
                html.append(rich_ui.table(table_rows, ("Время", "Встречи и интервалы" if mode == "free" else "Встреча")))
                table_rows.clear()
            day_label = f"{WEEKDAYS[stamp.weekday()]}, {stamp:%d.%m}"
            lines.extend(["", day_label])
            html.append(rich_ui.heading(day_label, 3))
            previous_day = stamp.date()
        lines.append(f"{hours} · {entry}")
        table_rows.append((hours, entry))
    if table_rows:
        html.append(rich_ui.table(table_rows, ("Время", "Встречи и интервалы" if mode == "free" else "Встреча")))
    if pages > 1:
        label = f"Страница {page+1} из {pages}."
        lines.append("\n" + label)
        html.append(rich_ui.paragraph(label))
    rows = []
    nav = []
    if page:
        nav.append(ui.button("← Назад", f"cal:show:{mode}:{page-1}"))
    if page+1 < pages:
        nav.append(ui.button("Дальше →", f"cal:show:{mode}:{page+1}"))
    if nav:
        rows.append(nav)
    rows += [[ui.button("Обновить", f"cal:show:{mode}:{page}"), ui.button("Период", "cal:period")],
             [ui.button("Календари", "cal:sources:0"), ui.button("Настройки", "cal:settings")],
             [ui.button(TODAY, "cal:today"), ui.button(FREE, "cal:free")],
             [ui.button(ui.HOME, "m:home")]]
    await rich_ui.send(message, "\n".join(lines), ui.markup(rows), html="".join(html))


async def entry(message, user, mode, args=""):
    from miniapp_tools import running_in_cabinet
    if not running_in_cabinet.get():
        calendars.clear_input(user)
        store.clear_edit_request(user)
        store.cancel_ready_actions(user)
        store.set_input_mode(user, None)
        import material_checks
        material_checks.clear_input(user)
        from review_ui import _deck_edit_requests
        _deck_edit_requests.pop(user, None)
    first = today(user)
    changes = {"view_mode": mode, "view_first": first.isoformat(), "view_last": first.isoformat()}
    parts = args.split()
    if mode == "agenda" and parts:
        if len(parts) not in {1, 2}:
            raise ValueError("Пример: /agenda 2026-10-20 2026-10-23")
        first, last = dates(user, parts[0], parts[-1])
        changes.update(view_first=first.isoformat(), view_last=last.isoformat())
    elif mode == "free":
        if len(parts) > 2:
            raise ValueError("Пример: /free 45 7 — встреча на 45 минут в ближайшие 7 дней.")
        days = int(parts[1]) if len(parts) == 2 else 7
        if not 1 <= days <= 31:
            raise ValueError("Укажите от 1 до 31 дня.")
        changes.update(duration=int(parts[0]) if parts else calendars.preferences(user)["duration"],
                       view_last=(first+timedelta(days=days-1)).isoformat())
    calendars.preferences(user, changes)
    await show(message, user, mode)


@router.message(Command("agenda", "free"))
@router.message(F.text.in_({TODAY, FREE}))
async def entry_message(message):
    user = message.from_user.id
    if not allowed(message, user):
        return
    parts = (message.text or "").split(maxsplit=1)
    mode = "free" if parts[0].split("@")[0] == "/free" or message.text == FREE else "agenda"
    args = parts[1] if (message.text or "").startswith("/") and len(parts) == 2 else ""
    try:
        await entry(message, user, mode, args)
    except ValueError as exc:
        await message.answer(str(exc))
    except Exception as exc:
        logging.warning("Calendar unavailable (%s)", type(exc).__name__)
        await message.answer("Не удалось проверить календари и права. Свободное время не подтверждено.")


async def sources(message, user, page=0):
    available = await nc.list_calendars(include_readonly=True)
    prefs = calendars.preferences(user)
    selected = {calendar["url_path"] for calendar in available} if prefs["calendars"] is None else set(prefs["calendars"])
    page = min(max(0, page), max(0, (len(available)-1)//12))
    rows = [[ui.button(("✓ " if calendar["url_path"] in selected else "○ ")+calendar["name"], "cal:toggle:"+key(calendar))]
            for calendar in available[page*12:(page+1)*12]]
    if page:
        rows.append([ui.button("← Назад", f"cal:sources:{page-1}")])
    if (page+1)*12 < len(available):
        rows.append([ui.button("Дальше →", f"cal:sources:{page+1}")])
    rows += [[ui.button("Все доступные календари", "cal:all")], [ui.button("К результату", "cal:result")]]
    await message.answer("Календари для повестки и занятости. Выбор применяется сразу к вашим спискам.",
                         reply_markup=ui.markup(rows), parse_mode=None)


@router.callback_query(F.data.startswith("cal:"))
async def callback(query):
    user = query.from_user.id
    if not allowed(query.message, user):
        await query.answer("Нет доступа.", show_alert=True)
        return
    await query.answer()
    parts = query.data.split(":")
    prefs = calendars.preferences(user)
    try:
        if parts[1] in {"today", "free"}:
            await entry(query.message, user, "free" if parts[1] == "free" else "agenda")
        elif parts[1] == "show":
            await show(query.message, user, parts[2], int(parts[3]))
        elif parts[1] == "result":
            await show(query.message, user, prefs.get("view_mode", "agenda"))
        elif parts[1] == "period" or parts[1:] == ["input", "range"]:
            calendars.clear_input(user)
            await query.message.answer("За какой период показать календарь?", reply_markup=ui.markup([
                [ui.button("Сегодня", "cal:span:today"), ui.button("Завтра", "cal:span:tomorrow")],
                [ui.button("Ближайшие 7 дней", "cal:span:seven"), ui.button("Следующая неделя", "cal:span:next")],
                [ui.button("← Неделя назад", "cal:span:prev"), ui.button("Неделя вперёд →", "cal:span:forward")],
                [ui.button("Назад", "cal:result")],
            ]))
        elif parts[1] == "span":
            day = today(user)
            selected = parts[2]
            if selected in {"prev", "forward"}:
                current, _ = dates(user)
                first = current + timedelta(days=-7 if selected == "prev" else 7)
            else:
                first = {"today": day, "tomorrow": day + timedelta(days=1), "seven": day,
                         "next": day + timedelta(days=7-day.weekday())}[selected]
            last = first + timedelta(days=0 if selected in {"today", "tomorrow"} else 6)
            calendars.clear_input(user)
            calendars.preferences(user, {"view_first": first.isoformat(), "view_last": last.isoformat()})
            await show(query.message, user, prefs.get("view_mode", "agenda"))
        elif parts[1] in {"sources", "all", "toggle"}:
            if parts[1] == "all":
                calendars.preferences(user, {"calendars": None})
            elif parts[1] == "toggle":
                available = await nc.list_calendars(include_readonly=True)
                matches = [calendar for calendar in available if key(calendar) == parts[2]]
                if len(matches) != 1:
                    raise ValueError("Список календарей изменился. Откройте его заново.")
                selected = {calendar["url_path"] for calendar in available} if prefs["calendars"] is None else set(prefs["calendars"])
                path = matches[0]["url_path"]
                selected.remove(path) if path in selected else selected.add(path)
                calendars.preferences(user, {"calendars": sorted(selected)})
            await sources(query.message, user, int(parts[2]) if parts[1] == "sources" else 0)
        elif parts[1] == "settings":
            rows = [[ui.button(label, "cal:input:"+kind)] for kind, label in
                    (("hours", "Рабочие часы"), ("weekdays", "Рабочие дни"), ("timezone", "Часовой пояс"),
                     ("duration", "Длительность встречи"), ("buffer", "Буфер между встречами"))]
            rows.append([ui.button("К результату", "cal:result")])
            await query.message.answer("Настройки расчёта для вашего аккаунта", reply_markup=ui.markup(rows))
        elif parts[1] == "input":
            calendars.set_input(user, parts[2])
            await query.message.answer(PROMPTS[parts[2]]+" Отмена — /cancel.")
    except (ValueError, KeyError, IndexError) as exc:
        await query.message.answer(str(exc) if isinstance(exc, ValueError) else "Откройте календарь заново.")
    except Exception as exc:
        logging.warning("Calendar action unavailable (%s)", type(exc).__name__)
        await query.message.answer("Не удалось проверить календари и права. Свободное время не подтверждено.")


async def consume_text(message):
    user = message.from_user.id
    pending = calendars.input_request(user)
    if not pending:
        return False
    if pending["expired"]:
        calendars.clear_input(user)
        await message.answer("Время ввода настройки истекло. Откройте календарь заново.")
        return True
    text, kind = (message.text or "").strip(), pending["kind"]
    try:
        if kind == "range":
            parts = text.split()
            if len(parts) != 2:
                raise ValueError(PROMPTS[kind])
            first, last = dates(user, *parts)
            changes = {"view_first": first.isoformat(), "view_last": last.isoformat()}
        elif kind == "hours":
            first, last = text.split()
            changes = {"work_start": first, "work_end": last}
        elif kind == "weekdays":
            changes = {"weekdays": sorted({int(part.strip())-1 for part in text.split(",")})}
        elif kind == "timezone":
            ZoneInfo(text)
            changes = {"timezone": text}
        else:
            changes = {kind: int(text)}
        prefs = calendars.preferences(user, changes)
        calendars.clear_input(user)
        await show(message, user, prefs.get("view_mode", "agenda"))
    except (ValueError, KeyError):
        await message.answer(PROMPTS[kind])
    except Exception as exc:
        logging.warning("Calendar input unavailable (%s)", type(exc).__name__)
        await message.answer("Настройка сохранена, но прочитать календари не удалось. Обновите результат позже.")
    return True
