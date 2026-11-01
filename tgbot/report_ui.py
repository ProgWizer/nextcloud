"""Read-only office and employee reports, with per-account scope and fresh sources."""
import logging
import re

from aiogram import F, Router
from aiogram.filters import Command

import history_ui
import material_ui as ui
import project_history as history
import project_reports as reports
import conference_attendance as attendance

router = Router(name="project_reports")
OFFICE, EMPLOYEE = "Отчёт проектного офиса", "Отчёт по сотруднику"


def default(kind="office"):
    return {**history_ui.default(), "kind": kind}


def parse(text):
    words = text.split()
    command = words[0].split("@")[0]
    value = default("employee" if command == "/employee" else "office")
    if (command == "/employee" and len(words) > 1 and "=" not in words[1]
            and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", words[1])):
        value["employee"] = words.pop(1)
    parsed = history_ui.parse_args(" ".join(["/history", *words[1:]]))
    if set(parsed)-{"first", "last", "board"}:
        raise ValueError("Для отчёта выберите доску: board=ID. Wiki и карточки доступны в /history.")
    return {**value, **parsed}


async def people(value):
    snapshot = await reports.snapshot(value.get("board"))
    changes = await history.collect(value["first"], value["last"], board=value.get("board"))
    selected = {int(board['id']) for board in snapshot['boards']}
    if value.get('direction') is not None:
        labels = reports.directions()
        selected = {bid for bid in selected if labels.get(bid)==value['direction']}
    observed = await attendance.collect(value['first'],value['last'],selected)
    members,warnings = await reports.participants(snapshot,changes['events'])
    observed['entries'],notes = await attendance.revalidate(observed['entries'])
    known = {person['uid']:person for person in members}
    for entry in observed['entries']:known.setdefault(entry['uid'],{'uid':entry['uid'],'name':entry['uid']})
    return sorted(known.values(),key=lambda value:(value['name'],value['uid'])),warnings+observed['warnings']+notes


async def choose_person(message, user, page=0):
    value = reports.view() or default("employee")
    members, warnings = await people(value)
    page = min(max(0, page), max(0, (len(members)-1)//15))
    rows = [[ui.button(f'{person["name"]} ({person["uid"]})', "rep:person:"+reports.person_key(person["uid"]))]
            for person in members[page*15:(page+1)*15]]
    if page:
        rows.append([ui.button("← Назад", f"rep:people:{page-1}")])
    if (page+1)*15 < len(members):
        rows.append([ui.button("Дальше →", f"rep:people:{page+1}")])
    rows.append([ui.button(ui.HOME, "m:home")])
    text = "Выберите аккаунт сотрудника из доступных участников, назначений и авторов событий за период."
    if warnings:
        text += "\nСписок неполный: "+" ".join(warnings)
    await message.answer(text, reply_markup=ui.markup(rows), parse_mode=None)


async def show(message, user, page=0):
    value = reports.view() or default()
    if value["kind"] == "employee" and not value.get("employee"):
        await choose_person(message, user)
        return
    result = await reports.build(value["first"], value["last"], **{
        key: value[key] for key in ("board", "employee", "direction") if value.get(key) is not None})
    pages = ui.pages(reports.render(result), 3400)
    page = min(max(0, page), len(pages)-1)
    rows, nav = [], []
    if page:
        nav.append(ui.button("← Назад", f"rep:list:{page-1}"))
    if page+1 < len(pages):
        nav.append(ui.button("Дальше →", f"rep:list:{page+1}"))
    if nav:
        rows.append(nav)
    rows += [[ui.button("За 7 дней", "rep:days:7"), ui.button("За 30 дней", "rep:days:30")],
             [ui.button("Проект", "rep:boards:0"), ui.button("Направление", "rep:directions:0")]]
    if value["kind"] == "employee":
        rows.append([ui.button("Другой сотрудник", "rep:people:0")])
    rows += [[ui.button("Обновить", f"rep:list:{page}"), ui.button(ui.HOME, "m:home")]]
    await message.answer(f"Страница {page+1}/{len(pages)}\n\n"+pages[page], reply_markup=ui.markup(rows), parse_mode=None)


@router.message(Command("report", "employee"))
@router.message(F.text.in_({OFFICE, EMPLOYEE}))
async def entry_message(message):
    user = message.from_user.id
    if not history_ui.allowed(message, user):
        return
    try:
        history_ui.prepare(user)
        value = parse(message.text) if message.text.startswith("/") else default("employee" if message.text == EMPLOYEE else "office")
        reports.view(value)
        await show(message, user)
    except ValueError as exc:
        await message.answer(str(exc))
    except Exception as exc:
        logging.warning("Report unavailable (%s)", type(exc).__name__)
        await message.answer("Не удалось проверить источники и права для отчёта. Повторите запрос позже.")


@router.message(Command("direction"))
async def direction_message(message):
    user = message.from_user.id
    if not history_ui.allowed(message, user):
        return
    try:
        words = message.text.split(maxsplit=2)
        if len(words) != 3:
            raise ValueError("Укажите ID доски и направление: /direction 12 Разработка. Для удаления: /direction 12 -")
        await reports.set_direction(history.positive(words[1]), "" if words[2] == "-" else words[2])
        await message.answer("Направление сохранено для ваших отчётов. Настройки других пользователей не меняются.")
    except ValueError as exc:
        await message.answer(str(exc))
    except Exception as exc:
        logging.warning("Direction unavailable (%s)", type(exc).__name__)
        await message.answer("Не удалось проверить доступную доску и сохранить направление.")


@router.callback_query(F.data.startswith("rep:"))
async def callback(query):
    user = query.from_user.id
    if not history_ui.allowed(query.message, user):
        await query.answer("Нет доступа.", show_alert=True)
        return
    await query.answer()
    parts = query.data.split(":")
    try:
        history_ui.prepare(user)
        value = reports.view() or default()
        action = parts[1]
        if action == "office":
            reports.view({**value, "kind": "office", "employee": None})
            await show(query.message, user)
            return
        if action == "people":
            reports.view({**value, "kind": "employee"})
            await choose_person(query.message, user, int(parts[2]))
            return
        if action == "person":
            members, _ = await people(value)
            matches = [person for person in members if reports.person_key(person["uid"]) == parts[2]]
            if len(matches) != 1:
                raise ValueError("Аккаунт больше не доступен. Выберите сотрудника заново.")
            value.update(kind="employee", employee=matches[0]["uid"])
        elif action == "days" and parts[2] in {"7", "30"}:
            value.update(history_ui.default(int(parts[2])))
        elif action == "scope":
            value.pop("board", None)
            value.pop("direction", None)
            if parts[2] != "0":
                value["board"] = history.positive(parts[2])
        elif action in {"boards", "directions", "direction"}:
            snapshot = await reports.snapshot()
            allowed = {int(board["id"]) for board in snapshot["boards"]}
            labels = sorted({label for bid, label in reports.directions().items() if bid in allowed})
            if action == "direction":
                matches = [label for label in labels if reports.person_key(label) == parts[2]]
                if len(matches) != 1:
                    raise ValueError("Направление изменилось. Выберите заново.")
                value.pop("board", None)
                value["direction"] = matches[0]
            else:
                page = max(0, int(parts[2]))
                entries = ([(int(board["id"]), str(board.get("title") or board["id"])) for board in snapshot["boards"]]
                           if action == "boards" else [(reports.person_key(label), label) for label in labels])
                page = min(page, max(0, (len(entries)-1)//15))
                prefix = "rep:scope:" if action == "boards" else "rep:direction:"
                rows = [[ui.button("Все доступные проекты", "rep:scope:0")]]
                rows += [[ui.button(title, prefix+str(key))] for key, title in entries[page*15:(page+1)*15]]
                if page:
                    rows.append([ui.button("← Назад", f"rep:{action}:{page-1}")])
                if (page+1)*15 < len(entries):
                    rows.append([ui.button("Дальше →", f"rep:{action}:{page+1}")])
                text = ("Выберите доступный проект." if action == "boards" else
                        "Выберите направление. Настройка: /direction ID_доски Название направления")
                await query.message.answer(text, reply_markup=ui.markup(rows))
                return
        elif action != "list":
            raise ValueError("Откройте отчёт заново.")
        reports.view(value)
        await show(query.message, user, int(parts[2]) if action == "list" else 0)
    except (ValueError, IndexError, KeyError) as exc:
        await query.message.answer(str(exc) if isinstance(exc, ValueError) else "Откройте отчёт заново.")
    except Exception as exc:
        logging.warning("Report unavailable (%s)", type(exc).__name__)
        await query.message.answer("Не удалось проверить источники и права для отчёта. Повторите запрос позже.")
