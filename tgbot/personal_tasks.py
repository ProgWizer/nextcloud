"""Fresh native-role task selections; no cached permission or guessed identity."""
import asyncio
import json
import os
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import nextcloud_objects as nc
import task_control
import task_schema
import workflow_store as store

DEFAULT = {"role": "do", "board": 0, "period": "all", "status": "active", "start": "", "end": ""}
STATUSES = {"active", "all", "work", "review", "accepted", "rejected", "changed", "done"}
PERIODS = {"all", "today", "week", "overdue", "nodate", "custom"}


def initialize():
    with store._connect() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS personal_task_views(
                user_id INTEGER PRIMARY KEY,filters_json TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS personal_task_inputs(
                user_id INTEGER PRIMARY KEY,kind TEXT NOT NULL,value_json TEXT NOT NULL,created_at INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS task_control_history(
                token TEXT PRIMARY KEY,board_id INTEGER NOT NULL,card_id INTEGER NOT NULL,
                actor_uid TEXT NOT NULL,action TEXT NOT NULL,control_json TEXT NOT NULL,confirmed_at INTEGER NOT NULL);
        """)


def filters(user, changes=None):
    with store._connect() as db:
        row = db.execute("SELECT filters_json FROM personal_task_views WHERE user_id=?", (user,)).fetchone()
        value = {**DEFAULT, **(json.loads(row[0]) if row else {}), **(changes or {})}
        if value["role"] not in {"do", "check"} or value["period"] not in PERIODS or value["status"] not in STATUSES:
            raise ValueError("Фильтр устарел. Откройте личные задачи заново.")
        value["board"] = int(value["board"])
        if value["board"] < 0:
            raise ValueError("Некорректный проект.")
        if changes is not None:
            db.execute("INSERT OR REPLACE INTO personal_task_views VALUES(?,?)", (user, json.dumps(value)))
    return value


def set_input(user, kind, value):
    if kind not in {"range", "reject"}:
        raise ValueError("Unknown input")
    from miniapp_tools import cabinet_input
    scope = cabinet_input.get()
    if scope is not None:
        scope["personal"] = {"kind": kind, "value": value, "expired": False}
        return
    with store._connect() as db:
        db.execute("INSERT OR REPLACE INTO personal_task_inputs VALUES(?,?,?,?)",
                   (user, kind, json.dumps(value, ensure_ascii=False), int(time.time())))


def get_input(user):
    from miniapp_tools import cabinet_input
    scope = cabinet_input.get()
    if scope is not None:
        return scope.get("personal")
    with store._connect() as db:
        row = db.execute("SELECT * FROM personal_task_inputs WHERE user_id=?", (user,)).fetchone()
    return {**dict(row), "value": json.loads(row["value_json"]),
            "expired": row["created_at"] < int(time.time())-600} if row else None


def clear_input(user):
    from miniapp_tools import cabinet_input
    scope = cabinet_input.get()
    if scope is not None:
        scope.pop("personal", None)
        return
    with store._connect() as db:
        db.execute("DELETE FROM personal_task_inputs WHERE user_id=?", (user,))

def record_control(token, resource, uid, action, control):
    with store._connect() as db:
        db.execute("INSERT OR IGNORE INTO task_control_history VALUES(?,?,?,?,?,?,?)",
                   (token, resource["board_id"], resource["card_id"], uid, action,
                    json.dumps(control, ensure_ascii=False), int(time.time())))


def local_day(raw):
    if not raw:
        return None
    if isinstance(raw, str) and len(raw) == 10:
        return date.fromisoformat(raw)
    stamp = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    zone = ZoneInfo(os.getenv("MEETING_TIMEZONE", "Europe/Moscow"))
    return (stamp.replace(tzinfo=zone) if stamp.tzinfo is None else stamp.astimezone(zone)).date()


def matches(card, meta, value, today, current=None):
    if meta is None and current != "unknown":
        _, _, meta = task_schema.parse(card.get("description"))
    current = current or task_control.state(card, meta)
    status = value["status"]
    if status == "active":
        if current not in ({"review"} if value["role"] == "check" else {"work", "rejected", "changed", "unknown"}):
            return False
    elif status == "done":
        if current not in {"done", "accepted", "completed"}:
            return False
    elif status != "all" and status != current:
        return False
    if current == "archived":
        return False
    control = (meta or {}).get("control") or {}
    raw = (control.get("decided_at") or control.get("submitted_at")) if value["role"] == "check" else card.get("duedate")
    period = value["period"]
    if period == "all":
        return True
    day = local_day(raw)
    if period == "nodate":
        return day is None
    if day is None:
        return False
    if period == "today":
        return day <= today
    if period == "overdue":
        return day < today
    if period == "week":
        start, end = (today-timedelta(days=6), today) if value["role"] == "check" else (today, today+timedelta(days=6))
    else:
        start, end = date.fromisoformat(value["start"]), date.fromisoformat(value["end"])
    return start <= day <= end


async def collect(uid, value, *, today=None):
    today = today or datetime.now(ZoneInfo(os.getenv("MEETING_TIMEZONE", "Europe/Moscow"))).date()
    boards = await nc.list_boards(include_readonly=True)
    chosen = [b for b in boards if not value["board"] or int(b["id"]) == value["board"]]
    if value["board"] and not chosen:
        raise ValueError("Проект больше недоступен. Выберите другой проект.")
    semaphore = asyncio.Semaphore(4)
    async def read(board):
        async with semaphore:
            return await nc.list_stacks(int(board["id"]))
    fetched = await asyncio.gather(*(read(b) for b in chosen), return_exceptions=True)
    results, warnings = [], []
    for board, stacks in zip(chosen, fetched):
        if isinstance(stacks, BaseException):
            warnings.append(f'Проект «{str(board.get("title") or board["id"])[:100]}» не прочитан.')
            continue
        seen = set()
        for stack in stacks:
            for card in stack.get("cards") or []:
                if card.get("deletedAt") or card.get("archived") or card.get("id") in seen:
                    continue
                seen.add(card.get("id"))
                try:
                    unknown = False
                    try:
                        _, _, meta = task_schema.parse(card.get("description"))
                    except task_schema.TaskFormatError:
                        meta, unknown = None, True
                        warnings.append("Некоторые поля контроля не прочитаны; проверьте их в Deck.")
                    people = task_schema.assignees(card) if value["role"] == "do" else (meta or {}).get("controllers", [])
                    if uid not in {person["uid"] for person in people}:
                        continue
                    current = "unknown" if unknown else task_control.state(card, meta)
                    if not matches(card, meta, value, today, current):
                        continue
                    results.append({"card": card, "meta": meta, "board": board, "stack": stack,
                                    "state": current})
                except (task_schema.TaskFormatError, ValueError, TypeError):
                    warnings.append("Некоторые поля задач не прочитаны; откройте проект в Deck для проверки.")
    results.sort(key=lambda row: (str(row["card"].get("duedate") or "9999"),
                                 str(row["board"].get("title") or ""), int(row["card"]["id"])))
    return results, list(dict.fromkeys(warnings)), boards


def period_label(value):
    if value["period"] == "custom":
        return value["start"] + " — " + value["end"]
    role = value["role"]
    return {
        "all": "Все даты", "today": "Сегодня и ранее",
        "week": "Последние 7 дней" if role == "check" else "Ближайшие 7 дней",
        "overdue": "До сегодняшнего дня" if role == "check" else "Срок прошёл",
        "nodate": "Без даты проверки" if role == "check" else "Без срока",
    }[value["period"]]
