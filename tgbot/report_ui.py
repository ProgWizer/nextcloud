"""Read-only office and employee reports, with per-account scope and fresh sources."""
import logging
import re
import asyncio

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import BufferedInputFile

import history_ui
import material_ui as ui
import rich_ui
import display_dates as dates
import project_history as history
import project_reports as reports
import conference_attendance as attendance
import workflow_store as store
import nextcloud_objects as nc
import identity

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
    rows = [[ui.button(person["name"], "rep:person:"+reports.person_key(person["uid"]))]
            for person in members[page*15:(page+1)*15]]
    if page:
        rows.append([ui.button("← Назад", f"rep:people:{page-1}")])
    if (page+1)*15 < len(members):
        rows.append([ui.button("Дальше →", f"rep:people:{page+1}")])
    rows.append([ui.button(ui.HOME, "m:home")])
    text = "Выберите аккаунт сотрудника из доступных участников, назначений и авторов событий за период."
    if warnings:
        text += "\nСписок неполный: "+" ".join(warnings)
    await rich_ui.send(message, text, ui.markup(rows), html=rich_ui.detail(text))


async def show(message, user, page=0):
    value = reports.view() or default()
    if value["kind"] == "employee" and not value.get("employee"):
        await choose_person(message, user)
        return
    result = await reports.build(value["first"], value["last"], **{
        key: value[key] for key in ("board", "employee", "direction") if value.get(key) is not None})
    pages = ui.pages(reports.render(result, telegram=True), 2600)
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
    rows += [[ui.button("Скачать Excel", "rep:export:xlsx"), ui.button("Скачать Word", "rep:export:docx")],
             [ui.button("Обновить", f"rep:list:{page}"), ui.button(ui.HOME, "m:home")]]
    employee = result["employee"]
    title = f"{EMPLOYEE} {reports.person_name(result, employee)}" if employee else OFFICE
    period = f'{dates.day(result["first"])} — {dates.day(result["last"])}'
    label = f"Страница {page + 1} из {len(pages)}" if len(pages) > 1 else ""
    subtitle = "\n".join(part for part in (period, label) if part)
    metrics = []
    if page == 0:
        metrics = [
            ("Завершено за период", len(result["results"])),
            ("Сейчас в работе", len(result["open"])),
            ("Без исполнителя", len(result["unassigned"])),
            ("Действия за период", len(result["events"])),
        ]
        if employee:
            metrics.append(("Подтверждённое участие во встречах", len(result["attendance"])))
    snapshot = f'Состояние задач на {dates.moment(result["as_of"])}.'
    markdown = pages[page]
    plain = re.sub(r"(?m)^#{1,6}\s+", "", markdown)
    plain = re.sub(r"\[([^\]\n]+)\]\((https?://[^\s()]+)\)", r"\1 — \2", plain)
    intro = "\n".join(f"{name} — {count}" for name, count in metrics)
    text = "\n\n".join(part for part in (title, subtitle, intro, snapshot if metrics else "", plain) if part)
    html = rich_ui.heading(title) + rich_ui.paragraph(subtitle)
    if metrics:
        html += rich_ui.table(metrics, ("Показатель", "Количество")) + rich_ui.paragraph(snapshot)
    html += rich_ui.reading("", "", markdown, links=True)
    await rich_ui.send(message, text, ui.markup(rows), html=html)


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
        history_ui.prepare(user)
        words = message.text.split(maxsplit=2)
        if len(words) == 1:
            await direction_boards(message)
            return
        if len(words) == 2:
            await direction_board(message, history.positive(words[1]))
            return
        await reports.set_direction(history.positive(words[1]), "" if words[2] == "-" else words[2])
        await message.answer("Направление сохранено для ваших отчётов. Настройки других пользователей не меняются.")
    except ValueError as exc:
        await message.answer(str(exc))
    except Exception as exc:
        logging.warning("Direction unavailable (%s)", type(exc).__name__)
        await message.answer("Не удалось проверить доступную доску и сохранить направление.")


async def direction_boards(message, page=0):
    boards = await nc.list_boards(include_readonly=True)
    page = min(max(0, page), max(0, (len(boards)-1)//15))
    labels = reports.directions()
    rows = [[ui.button(str(b.get("title") or b["id"])+" · "+labels.get(int(b["id"]), "Без направления"),
                       f'rep:dirboard:{int(b["id"])}')] for b in boards[page*15:(page+1)*15]]
    nav = []
    if page:
        nav.append(ui.button("← Назад", f"rep:dirboards:{page-1}"))
    if (page+1)*15 < len(boards):
        nav.append(ui.button("Дальше →", f"rep:dirboards:{page+1}"))
    if nav:
        rows.append(nav)
    rows.append([ui.button("К отчёту", "rep:list:0"), ui.button(ui.HOME, "m:home")])
    await message.answer("Направление — ваша группа проектов в отчёте, например «Разработка» или «Продажи». "
                         "Один проект можно отнести к одному направлению. Выберите проект для настройки.",
                         reply_markup=ui.markup(rows), parse_mode=None)


async def direction_board(message, board):
    boards = await nc.list_boards(include_readonly=True)
    selected = next((b for b in boards if int(b["id"]) == board), None)
    if selected is None:
        raise ValueError("Проект больше недоступен. Выберите другой.")
    value = reports.view() or default()
    value["direction_board"] = board
    reports.view(value)
    store.set_input_mode(history.context()[0], "direction")
    rows = [[ui.button("Убрать направление", f"rep:dirclear:{board}")],
            [ui.button("Другой проект", "rep:dirboards:0"), ui.button(ui.HOME, "m:home")]]
    await message.answer(f'Проект: {selected.get("title") or board}\n'
                         f'Направление сейчас: {reports.directions().get(board, "Без направления")}\n\n'
                         "Напишите название направления одним сообщением, например «Разработка». "
                         "Одинаковое название объединяет несколько проектов в отчёте. Для отмены — /cancel.",
                         reply_markup=ui.markup(rows), parse_mode=None)


async def consume_text(message):
    user = message.from_user.id
    if store.get_input_mode(user) != "direction":
        return False
    if not history_ui.allowed(message, user):
        return True
    try:
        value = reports.view() or {}
        if not value.get("direction_board"):
            store.set_input_mode(user, None)
            raise ValueError("Выберите проект для направления заново.")
        label = (message.text or "").strip()
        if not label:
            raise ValueError("Напишите непустое название направления.")
        await reports.set_direction(value["direction_board"], label)
        store.set_input_mode(user, None)
        value.pop("direction_board", None)
        reports.view(value)
        await message.answer("Направление сохранено для ваших отчётов.", reply_markup=ui.markup([
            [ui.button("Настроить ещё проект", "rep:dirboards:0"), ui.button("К отчёту", "rep:list:0")]]))
    except ValueError as exc:
        await message.answer(str(exc))
    except Exception as exc:
        logging.warning("Direction input unavailable (%s)", type(exc).__name__)
        await message.answer("Не удалось проверить проект и сохранить направление. Повторите позже.")
    return True


async def export(message, value, extension):
    import report_export
    if extension not in {"xlsx", "docx"}:
        raise ValueError("Выберите Excel или Word.")
    if value["kind"] == "employee" and not value.get("employee"):
        raise ValueError("Сначала выберите сотрудника.")
    owner = history.context()
    result = await reports.build(value["first"], value["last"], **{
        key: value[key] for key in ("board", "employee", "direction") if value.get(key) is not None})
    data = await asyncio.to_thread(report_export.generate, result, extension)
    # Export the whole selected report, not just the displayed Telegram page.
    # Recheck sources after Office generation, before sending the bytes.
    current = await reports.snapshot(value.get("board"))
    events, _ = await history.revalidate(result["events"])
    entries, _ = await attendance.revalidate(result["attendance"])
    await identity.validate_current()
    if (history.context() != owner or current["version"] != result["source_version"]
            or reports.fingerprint(current["boards"]) != result["source_boards"]
            or reports.fingerprint(events) != reports.fingerprint(result["events"])
            or reports.fingerprint(entries) != reports.fingerprint(result["attendance"])):
        raise ValueError("Источники или доступ изменились при подготовке файла. Сформируйте отчёт заново.")
    if len(data) > 45*1024*1024:
        raise ValueError("Отчёт слишком большой для отправки. Выберите проект или сократите период.")
    await message.answer_document(BufferedInputFile(data, filename=report_export.filename(result, extension)),
                                  caption="Полный отчёт за выбранный период с текущими фильтрами.")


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
        if action == "export":
            await export(query.message, value, parts[2])
            return
        if action == "dirboards":
            await direction_boards(query.message, int(parts[2]))
            return
        if action == "dirboard":
            await direction_board(query.message, history.positive(parts[2]))
            return
        if action == "dirclear":
            await reports.set_direction(history.positive(parts[2]), "")
            await query.message.answer("Направление убрано из проекта.")
            await direction_boards(query.message)
            return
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
                if action == "directions":
                    rows.append([ui.button("Настроить направления", "rep:dirboards:0")])
                rows += [[ui.button(title, prefix+str(key))] for key, title in entries[page*15:(page+1)*15]]
                if page:
                    rows.append([ui.button("← Назад", f"rep:{action}:{page-1}")])
                if (page+1)*15 < len(entries):
                    rows.append([ui.button("Дальше →", f"rep:{action}:{page+1}")])
                text = ("Выберите доступный проект." if action == "boards" else
                        "Направление — группа проектов в ваших отчётах, например «Разработка». "
                        "Выберите группу или нажмите «Настроить направления».")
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
