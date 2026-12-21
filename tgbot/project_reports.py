"""Source-based on-demand office and employee reports; no invented retrospective state."""
import asyncio
import hashlib
import json
import time

import identity
import conference_attendance as attendance
import nextcloud_objects as nc
import project_history as history
import task_control
import task_schema
import workflow_store as store
import display_dates as dates
import activity_text


def initialize():
    with store._connect() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS report_directions(
                user_id INTEGER NOT NULL,server TEXT NOT NULL,uid TEXT NOT NULL,
                board_id INTEGER NOT NULL,label TEXT NOT NULL,
                PRIMARY KEY(user_id,server,uid,board_id));
            CREATE TABLE IF NOT EXISTS report_views(
                user_id INTEGER NOT NULL,server TEXT NOT NULL,uid TEXT NOT NULL,value_json TEXT NOT NULL,
                PRIMARY KEY(user_id,server,uid));
        """)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def person_key(uid):
    return hashlib.sha256(uid.encode()).hexdigest()[:16]


def view(value=None):
    owner = history.context()
    with store._connect() as db:
        if value is not None:
            history.period(value["first"], value["last"])
            db.execute("INSERT OR REPLACE INTO report_views VALUES(?,?,?,?)", (*owner, json.dumps(value)))
        row = db.execute("SELECT value_json FROM report_views WHERE user_id=? AND server=? AND uid=?", owner).fetchone()
    return json.loads(row[0]) if row else None


def directions():
    with store._connect() as db:
        rows = db.execute("SELECT board_id,label FROM report_directions WHERE user_id=? AND server=? AND uid=?",
                          history.context()).fetchall()
    return {row["board_id"]: row["label"] for row in rows}


async def set_direction(board_id, label):
    label = label.strip()
    if len(label) > 120 or any(ord(char) < 32 for char in label):
        raise ValueError("Название направления: не более 120 символов в одной строке.")
    boards = await nc.list_boards(include_readonly=True)
    if not any(int(board["id"]) == int(board_id) for board in boards):
        raise ValueError("Доска больше недоступна.")
    with store._connect() as db:
        owner = history.context()
        if label:
            db.execute("INSERT OR REPLACE INTO report_directions VALUES(?,?,?,?,?)", (*owner, board_id, label))
        else:
            db.execute("DELETE FROM report_directions WHERE user_id=? AND server=? AND uid=? AND board_id=?",
                       (*owner, board_id))


async def snapshot(board_id=None):
    """Current native board state, deliberately separate from period history."""
    boards = await nc.list_boards(include_readonly=True)
    if board_id is not None:
        boards = [board for board in boards if int(board["id"]) == int(board_id)]
        if not boards:
            raise ValueError("Проект больше недоступен.")
    warnings, rows = [], []
    if len(boards) > 100:
        boards = boards[:100]
        warnings.append("Прочитаны первые 100 доступных досок; текущий срез неполный.")
    sem = asyncio.Semaphore(4)
    async def read(board):
        async with sem:
            return await nc.list_stacks(int(board["id"]))
    fetched = await asyncio.gather(*(read(board) for board in boards), return_exceptions=True)
    for board, stacks in zip(boards, fetched):
        if isinstance(stacks, BaseException):
            warnings.append("Карточки одной из доступных досок не прочитаны.")
            continue
        seen = set()
        for stack in stacks:
            if not isinstance(stack.get("cards"), list):
                warnings.append("Одна из колонок не вернула карточки; текущий срез неполный.")
                continue
            for card in stack["cards"]:
                from project_summary import is_overview
                if is_overview(card):
                    continue
                if card.get("deletedAt") or card.get("id") in seen:
                    continue
                seen.add(card.get("id"))
                if len(rows) >= 10000:
                    warnings.append("Достигнут предел 10000 карточек; сузьте выбор до проекта.")
                    break
                try:
                    _, _, meta = task_schema.parse(card.get("description"))
                    people = task_schema.assignees(card)
                    state = task_control.state(card, meta)
                except (task_schema.TaskFormatError, ValueError, TypeError):
                    meta, people, state = None, [], "unknown"
                    warnings.append("Некоторые поля карточек не прочитаны и не вошли в подтверждённые результаты.")
                bid, cid = int(board["id"]), int(card["id"])
                rows.append({"card": card, "board": board, "stack": stack, "meta": meta,
                             "assignees": people, "state": state,
                             "url": nc._public_url(f"/apps/deck/#/board/{bid}/card/{cid}")})
    return {"boards": boards, "tasks": rows, "warnings": list(dict.fromkeys(warnings)),
            "version": fingerprint([(row["board"]["id"], row["stack"]["id"], row["card"]) for row in rows])}


async def participants(snapshot, events=(), attendance_entries=()):
    """Exact account IDs from accessible boards, native roles or visible activity."""
    people, warnings = {}, []
    sem = asyncio.Semaphore(4)
    async def members(board):
        async with sem:
            return await nc.list_board_users(int(board["id"]))
    fetched = await asyncio.gather(*(members(board) for board in snapshot["boards"]), return_exceptions=True)
    for group in fetched:
        if isinstance(group, BaseException):
            warnings.append("Участники одной из досок не прочитаны; список сотрудников неполный.")
            continue
        for person in group:
            if isinstance(person.get("uid"), str) and person["uid"]:
                people[person["uid"]] = {"uid": person["uid"], "name": str(person.get("displayname") or person["uid"])[:500]}
    for row in snapshot["tasks"]:
        for person in row["assignees"] + (row["meta"] or {}).get("controllers", []):
            people.setdefault(person["uid"], person)
    for event in events:
        if event["actor_uid"]:
            people.setdefault(event["actor_uid"], {"uid": event["actor_uid"], "name": event["actor_uid"]})
    for observation in attendance_entries:
        people.setdefault(observation['uid'],{'uid':observation['uid'],'name':observation['uid']})
    return sorted(people.values(), key=lambda person: (person["name"], person["uid"])), warnings


def completed_at(row):
    if row["state"] in {"accepted", "completed"}:
        return history.stamp(row["meta"]["control"]["decided_at"])
    if row["state"] == "done":
        try:
            return history.stamp(row["card"]["done"])
        except (KeyError, TypeError, ValueError, OverflowError):
            return None
    return None


def related(row, uid):
    return uid in {person["uid"] for person in row["assignees"]+(row["meta"] or {}).get("controllers", [])}


async def build(first, last, *, board=None, employee=None, direction=None):
    start, end = history.period(first, last)
    owner = history.context()
    current = await snapshot(board)
    changes = await history.collect(first, last, board=board)
    labels = directions()
    selected = {int(entry["id"]) for entry in current["boards"]}
    if direction is not None:
        selected = {ident for ident in selected if labels.get(ident) == direction}
        if not selected:
            raise ValueError("В этом направлении нет доступных досок. Проверьте настройку направления.")
    observed = await attendance.collect(first,last,selected) if employee is not None else {'entries':[],'warnings':[],'status':''}
    people, people_notes = await participants(current, changes['events'])
    rows = [row for row in current["tasks"] if int(row["board"]["id"]) in selected and
            (employee is None or related(row, employee))]
    events = [event for event in changes["events"] if
              (employee is None or event["actor_uid"] == employee) and
              (direction is None or event["event_board_id"] in selected)]
    results = [row for row in rows if completed_at(row) is not None and start <= completed_at(row) < end]
    open_tasks = [row for row in rows if row["state"] not in {"accepted", "completed", "done", "archived"}]
    unassigned = [row for row in open_tasks if not row["assignees"]]
    undated_done = [row for row in rows if row["state"] == "done" and completed_at(row) is None]
    # A report is discarded if native task content or membership changes while it is assembled.
    after = await snapshot(board)
    if after["version"] != current["version"] or fingerprint(after["boards"]) != fingerprint(current["boards"]):
        raise ValueError("Карточки или права изменились при сборе отчёта. Повторите запрос.")
    events, history_notes = await history.revalidate(events)
    observed['entries'],attendance_notes = await attendance.revalidate(observed['entries'])
    known = {person['uid']:person for person in people}
    for entry in observed['entries']:known.setdefault(entry['uid'],{'uid':entry['uid'],'name':entry['uid']})
    people = sorted(known.values(),key=lambda value:(value['name'],value['uid']))
    if employee is not None and employee not in known:
        raise ValueError('Аккаунт сотрудника не подтверждён доступными участниками, ролями, историей или наблюдениями Talk за период.')
    await identity.validate_current()
    if history.context() != owner:
        raise ValueError("Личное подключение изменилось. Повторите запрос.")
    notes = current["warnings"]+after["warnings"]+people_notes+changes["warnings"]+history_notes+observed['warnings']+attendance_notes
    notes += ["Срез задач показывает состояние на момент запроса и не восстанавливает назначения и статусы на прошлую дату.",
              "В результаты периода входят только завершения с подтверждённой датой в текущем источнике.",
              "Нерешённые вопросы вне карточек и неподтверждённое участие во встречах в выводах не восстанавливаются."]
    if employee:
        notes.append("Связанные задачи выбраны по текущим ролям исполнителя/контролирующего; личные действия показаны отдельно по UID автора.")
    if board is not None or direction is not None:
        notes.append("Изменения Wiki без подтверждённой связи с выбранной доской/направлением в проектные действия не включены.")
    if undated_done:
        notes.append(f"Выполненных карточек без проверяемой даты завершения: {len(undated_done)}; в результаты периода не включены.")
    if not labels:
        notes.append("Направления не заданы; отчёт сгруппирован по проектным доскам.")
    return {"first": first, "last": last, "employee": employee, "direction": direction,
            "source_version": current["version"], "source_boards": fingerprint(current["boards"]),
            "as_of": int(time.time()), "results": results, "open": open_tasks, "unassigned": unassigned,
            "events": events, "people": people, "boards": [entry for entry in current["boards"] if int(entry["id"]) in selected],
            "directions": labels, "warnings": list(dict.fromkeys(notes)), "history_since": changes["observed_since"],
            "attendance": [entry for entry in observed['entries'] if entry['uid']==employee],
            "attendance_status": observed['status']}


def person_name(report, uid, unknown="Имя не указано"):
    return next((person["name"] for person in report.get("people", [])
                 if person["uid"] == uid and person["name"] != uid), unknown)


def render(report, *, telegram=False):
    """Plain text pages and same-origin native source URLs for Telegram."""
    lines, links = [], {}
    def source(title, url):
        if telegram:
            from protocol_links import markdown_label
            return f"[{markdown_label(title)}]({url})"
        if url not in links:
            links[url] = (len(links)+1, title)
        return f'[{links[url][0]}]'
    def task_line(row):
        card, meta = row["card"], row["meta"] or {}
        people = ", ".join(person["name"] for person in row["assignees"]) or "не назначен"
        role = ""
        if report["employee"]:
            uid = report["employee"]
            names = []
            if uid in {person["uid"] for person in row["assignees"]}:
                names.append("исполнитель")
            if uid in {person["uid"] for person in meta.get("controllers", [])}:
                names.append("контролирующий")
            role = "  Роль сотрудника: "+", ".join(names)+"\n"
        link = source(str(card.get("title") or "Карточка"), row["url"])
        title = f"- {link}" if telegram else f'{card.get("title") or "Без названия"} {link}'
        if telegram:
            result = str(meta.get("result") or "").strip()
            return (f'{title}\n  {task_control.LABELS[row["state"]]} · {people[:180]} · срок {dates.due(card.get("duedate"))}'
                    + ("\n" + role.rstrip() if role else "")
                    + (f"\n  Результат: {result[:450]}" if result else ""))
        return (f'{title}\n'+role+
                f'  {task_control.LABELS[row["state"]]} · исполнитель: {people[:250]}; срок: {dates.due(card.get("duedate"))}\n'
                f'  Заявленный результат: {str(meta.get("result") or "не указан")[:800]}')
    kind = "Отчёт по сотруднику "+person_name(report, report["employee"]) if report["employee"] else "Отчёт проектного офиса"
    lines += [kind, f'Период: {dates.day(report["first"])} — {dates.day(report["last"])}',
              "Текущий срез: "+dates.moment(report["as_of"]),
              f'По прочитанным данным: результаты периода — {len(report["results"])}; текущие незавершённые — {len(report["open"])}; '
              f'без личного исполнителя: {len(report["unassigned"])}.']
    if telegram:
        lines.clear()
    groups = {}
    for board in report["boards"]:
        label = report["directions"].get(int(board["id"]), "Без направления")
        groups.setdefault(label, []).append(board)
    for direction, boards in sorted(groups.items()):
        if not telegram or direction != "Без направления":
            lines += ["", ("## " if telegram else "") + "Направление: "+direction]
        for board in boards:
            bid = int(board["id"])
            lines += ["", ("## " if telegram else "") + "Проект: "+str(board.get("title") or bid)]
            for key, title in (("results", "Завершено за период"), ("open", "Остаётся в работе на момент запроса")):
                rows = [row for row in report[key] if int(row["board"]["id"]) == bid]
                if telegram and not rows:
                    continue
                lines.append(f"### {title} · {len(rows)}" if telegram else f"{title}: {len(rows)}")
                lines += [task_line(row) for row in rows]
    lines += ["", ("## " if telegram else "") + f'Зарегистрированные действия за период: {len(report["events"])}']
    for event in report["events"]:
        resource = event["resource"]
        lines += [("- " if telegram else "") + f'{dates.moment(event["occurred_at"])} · '
                  f'{person_name(report, event["actor_uid"], "Автор не указан")} · '
                  f'{source(resource["title"], resource["url"])} {activity_text.display(event)[:1000]}']
    if report["employee"]:
        lines += ["", ("## " if telegram else "") + "Подтверждённое участие во встречах", report["attendance_status"]]
        for entry in report['attendance']:
            first = dates.moment(entry['first_seen'])
            last = dates.moment(entry['last_seen'])
            call = dates.moment(entry['call_start'])
            lines += [f'{entry["room_title"]} · проект: {entry["board_title"]} '
                      f'{source("Talk: "+entry["room_title"],entry["url"])}\n'
                      f'  Звонок начался: {call}; подтверждённых наблюдений: {entry["samples"]}.\n'
                      f'  Первое наблюдение в периоде: {first}; последнее: {last}. '
                      'Непрерывность и длительность участия не установлены.']
    lines += ["", ("## Как читать данные" if telegram else "Неполнота данных"), *report["warnings"]]
    if report["history_since"]:
        lines.append("Начало наблюдений: "+dates.moment(report["history_since"]))
    if not telegram:
        lines += ["", "Источники"]
        lines += [f'[{number}] {title}: {url}' for url, (number, title) in links.items()]
    return "\n\n".join(lines).strip()
