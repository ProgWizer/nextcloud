"""Personal native activity journal. Observations never invent actors or past edits."""
import asyncio
from datetime import date, datetime, time as day_time, timedelta, timezone
import json
import os
import time
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import identity
import nextcloud_objects as nc
import wiki_sources as wiki
import workflow_store as store
import activity_text

ACTIVITY = "/ocs/v2.php/apps/activity/api/v2/activity/all"
PAGE_SIZE, MAX_PAGES = 100, 20
MAX_RESULTS = 2000


def initialize():
    with store._connect() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS project_history_events(
                user_id INTEGER NOT NULL,server TEXT NOT NULL,uid TEXT NOT NULL,
                activity_id INTEGER NOT NULL,kind TEXT NOT NULL,object_id INTEGER NOT NULL,
                occurred_at INTEGER NOT NULL,actor_uid TEXT NOT NULL,subject TEXT NOT NULL,
                observed_at INTEGER NOT NULL,PRIMARY KEY(user_id,server,uid,activity_id,kind,object_id));
            CREATE INDEX IF NOT EXISTS project_history_period
                ON project_history_events(user_id,server,uid,occurred_at);
            CREATE TABLE IF NOT EXISTS project_history_scans(
                id INTEGER PRIMARY KEY,user_id INTEGER NOT NULL,server TEXT NOT NULL,uid TEXT NOT NULL,
                observed_at INTEGER NOT NULL,start_at INTEGER NOT NULL,end_at INTEGER NOT NULL,
                oldest_at INTEGER,status TEXT NOT NULL);
        """)
        columns = {row[1] for row in db.execute("PRAGMA table_info(project_history_events)")}
        if "event_board_id" not in columns:
            db.execute("ALTER TABLE project_history_events ADD COLUMN event_board_id INTEGER")
        if "subject_display" not in columns:
            db.execute("ALTER TABLE project_history_events ADD COLUMN subject_display TEXT NOT NULL DEFAULT ''")


def context():
    user = identity.actor_id()
    if user is None:
        raise ValueError("История доступна только через личный аккаунт.")
    credential = identity.credentials()
    return user, credential.base, credential.uid


def period(first, last):
    first, last = date.fromisoformat(first), date.fromisoformat(last)
    if not 0 <= (last-first).days < 366:
        raise ValueError("Выберите период от 1 до 366 дней.")
    zone = ZoneInfo(os.getenv("MEETING_TIMEZONE", "Europe/Moscow"))
    start = datetime.combine(first, day_time(), zone).astimezone(timezone.utc)
    end = datetime.combine(last+timedelta(days=1), day_time(), zone).astimezone(timezone.utc)
    return int(start.timestamp()), int(end.timestamp())


def positive(value):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError()
    result = int(value)
    if result <= 0:
        raise ValueError()
    return result


def stamp(value):
    # Use the documented ISO timestamp. Naive time has no trustworthy timezone.
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError()
    return int(parsed.timestamp())


async def activity(start, end):
    """Read stable v2 parameters; date filtering also works on older servers."""
    events, warnings, seen, cursor = [], [], set(), None
    oldest, state, previous = None, "limited", None
    for _ in range(MAX_PAGES):
        params = {"format": "json", "limit": PAGE_SIZE, "sort": "desc"}
        if cursor is not None:
            params["since"] = cursor
        try:
            status, body, raw_headers = await nc._request(
                "GET", ACTIVITY+"?"+urlencode(params), expected=(200, 204, 304),
                extra_headers={"Accept-Language": "ru"},
                include_headers=True, response_limit=4*1024*1024)
            headers = {key.lower(): value for key, value in raw_headers.items()}
            if status == 204:
                state = "disabled"
                warnings.append("В личном журнале Nextcloud не выбраны источники активности.")
                break
            if status == 304:
                state = "end"
                break
            values = nc._unwrap(json.loads(body))
            if not isinstance(values, list):
                raise ValueError()
        except Exception:
            state = "unavailable"
            warnings.append("Часть журнала Nextcloud не прочитана; сохранённая история не подтверждает её полноту.")
            break
        if cursor is not None and headers.get("x-activity-first-known"):
            warnings.append("Nextcloud сообщил о разрыве курсора журнала; часть изменений могла быть утрачена.")
            state = "gap"
            break
        page_times = []
        malformed = False
        for value in values:
            try:
                if not isinstance(value, dict):
                    raise ValueError()
                ident, occurred = positive(value["activity_id"]), stamp(value["datetime"])
                page_times.append(occurred)
                if ident in seen:
                    continue
                seen.add(ident)
                if start <= occurred < end:
                    events.append(value | {"occurred_at": occurred})
                oldest = occurred if oldest is None else min(oldest, occurred)
            except (KeyError, TypeError, ValueError, OverflowError):
                malformed = True
        ordered = all(a >= b for a, b in zip(page_times, page_times[1:]))
        if previous is not None and page_times and page_times[0] > previous:
            ordered = False
        if not ordered or malformed:
            warnings.append("Журнал содержит неполные данные или нарушенный порядок; граница периода не подтверждена.")
        if page_times:
            previous = page_times[-1]
        if page_times and min(page_times) < start and ordered and not malformed:
            state = "period"
            break
        if not values or (len(values) < PAGE_SIZE and not headers.get("link")):
            state = "end" if not malformed else "gap"
            break
        try:
            next_cursor = positive(headers.get("x-activity-last-given"))
            if next_cursor == cursor or next_cursor not in seen:
                raise ValueError()
        except (ValueError, TypeError):
            state = "gap"
            warnings.append("Не удалось проверить следующую страницу журнала.")
            break
        cursor = next_cursor
    if state == "limited":
        warnings.append("Достигнут предел чтения журнала; более ранние изменения не проверены.")
    return events, {"oldest": oldest, "state": state, "warnings": warnings}


async def resources():
    """Fresh native IDs; a missing or unreadable object never grants history access."""
    result, warnings = {}, []
    try:
        boards = await nc.list_boards(include_readonly=True)
    except Exception:
        boards = []
        warnings.append("Не удалось проверить доступные доски Deck.")
    if len(boards) > 100:
        boards = boards[:100]
        warnings.append("Прочитаны только первые 100 досок.")
    semaphore = asyncio.Semaphore(4)
    async def read(board):
        async with semaphore:
            return await nc.list_stacks(int(board["id"]))
    stacks = await asyncio.gather(*(read(board) for board in boards), return_exceptions=True)
    for board, lists in zip(boards, stacks):
        if isinstance(lists, BaseException):
            warnings.append("Не удалось проверить карточки одной из досок.")
            continue
        board_id = int(board["id"])
        result[("board", board_id)] = {
            "title": str(board.get("title") or board_id), "board": board_id,
            "url": nc._public_url(f"/apps/deck/#/board/{board_id}")}
        for stack in lists:
            for card in stack.get("cards") or []:
                if card.get("deletedAt"):
                    continue
                try:
                    ident = positive(card["id"])
                    result[("card", ident)] = {
                        "title": str(card.get("title") or ident), "board": board_id,
                        "url": nc._public_url(f"/apps/deck/#/board/{board_id}/card/{ident}")}
                except (KeyError, ValueError, TypeError):
                    warnings.append("Не удалось проверить одну из карточек.")
    try:
        pages, notes = await wiki.catalogue()
        warnings.extend(notes)
        for entry in pages[:5000]:
            ident = int(entry["page"]["id"])
            result[("wiki", ident)] = {"title": str(entry["page"].get("title") or entry["page"]["fileName"]),
                                      "collective": int(entry["collective"]["id"]),
                                      "url": wiki.page_link(entry["collective"], entry["page"]), "entry": entry}
        if len(pages) > 5000:
            warnings.append("Прочитаны только первые 5000 ссылок Wiki.")
    except Exception:
        warnings.append("Не удалось проверить доступные статьи Wiki.")
    return result, list(dict.fromkeys(warnings))


def native_events(value):
    """No subject parsing for IDs/roles: map only native object types and file IDs."""
    app, kind = value.get("app"), value.get("object_type")
    if app == "deck" and kind in {"deck_card", "deck_board"}:
        return [("card" if kind == "deck_card" else "board", positive(value["object_id"]))]
    if app in {"files", "files_sharing", "collectives"} and kind == "files":
        ids = {positive(value["object_id"])}
        # Grouped file changes can refer to multiple files.
        if isinstance(value.get("objects"), dict):
            for key in value["objects"]:
                try:
                    ids.add(positive(key))
                except (ValueError, TypeError):
                    pass
        return [("wiki", ident) for ident in sorted(ids)]
    return []


def native_board(value):
    if value.get("app") != "deck" or value.get("object_type") not in {"deck_card", "deck_board"}:
        return None
    if value.get("object_type") == "deck_board":
        return positive(value["object_id"])
    rich = value.get("subject_rich")
    params = rich.get("1", {}) if isinstance(rich, dict) else (rich[1] if isinstance(rich, list) and len(rich) == 2 else {})
    board = params.get("board") if isinstance(params, dict) else None
    try:
        return positive(board["id"]) if isinstance(board, dict) else None
    except (KeyError, ValueError, TypeError):
        return None


def remember(owner, values, available):
    now = int(time.time())
    with store._connect() as db:
        for value in values:
            try:
                keys = native_events(value)
                ident = positive(value["activity_id"])
                occurred = int(value["occurred_at"])
                actor = str(value.get("user") or "")[:255]
                if actor in {"DECK_NOAUTHOR_COMMENT_SYSTEM_ENFORCED", "deleted_users"}:
                    actor = ""
                subject = str(value.get("subject") or "Изменение, зарегистрированное Nextcloud.")[:1600]
                subject_display = activity_text.subject(value)[:1600]
                if len(keys) > 1:
                    subject = "Изменение Wiki в сгруппированной записи Nextcloud; подробности в исходном журнале."
                    subject_display = subject
                for kind, object_id in keys:
                    if (kind, object_id) in available:
                        db.execute("""INSERT INTO project_history_events
                            (user_id,server,uid,activity_id,kind,object_id,occurred_at,actor_uid,subject,observed_at,event_board_id,subject_display)
                            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                            ON CONFLICT(user_id,server,uid,activity_id,kind,object_id) DO UPDATE SET
                            actor_uid=excluded.actor_uid,subject=excluded.subject,event_board_id=excluded.event_board_id,
                            subject_display=excluded.subject_display""",
                                   (*owner, ident, kind, object_id, occurred, actor, subject, now, native_board(value),subject_display))
            except (ValueError, TypeError, KeyError):
                continue


def observed(owner, start, end):
    with store._connect() as db:
        rows = db.execute("""SELECT * FROM project_history_events WHERE user_id=? AND server=? AND uid=?
            AND occurred_at>=? AND occurred_at<? ORDER BY occurred_at DESC,activity_id DESC LIMIT ?""",
                          (*owner, start, end, MAX_RESULTS+1)).fetchall()
        first = db.execute("""SELECT min(observed_at) FROM project_history_scans
            WHERE user_id=? AND server=? AND uid=? AND status NOT IN ('unavailable','disabled')""", owner).fetchone()[0]
    return [dict(row) for row in rows], first


async def revalidate(events):
    """Reports assembled later must check Wiki/file permissions again before delivery."""
    current, warnings = await resources()
    allowed_wiki, denied_wiki = set(), set()
    folder, result = None, []
    for event in events:
        key = event["kind"], event["object_id"]
        resource = current.get(key)
        board = event.get("event_board_id")
        if not resource or (board is not None and ("board", board) not in current):
            continue
        if key in denied_wiki:
            continue
        if key[0] == "wiki" and key not in allowed_wiki:
            try:
                folder = folder if folder is not None else await wiki.user_folder()
                await wiki.read(resource["entry"], folder)
                allowed_wiki.add(key)
            except Exception:
                denied_wiki.add(key)
                warnings.append("История недоступной статьи скрыта.")
                continue
        result.append({**event, "resource": {k: v for k, v in resource.items() if k != "entry"}})
    return result, list(dict.fromkeys(warnings))


async def collect(first, last, *, board=None, collective=None, card=None, actor=None):
    start, end = period(first, last)
    owner = context()
    available, notes = await resources()
    if board is not None and ("board", int(board)) not in available:
        raise ValueError("Доска больше недоступна.")
    if card is not None and ("card", int(card)) not in available:
        raise ValueError("Карточка больше недоступна.")
    if collective is not None and not any(v.get("collective") == int(collective) for v in available.values()):
        raise ValueError("Раздел Wiki больше недоступен или пуст.")
    values, coverage = await activity(start, end)
    if context() != owner:
        raise ValueError("Личное подключение изменилось. Повторите запрос.")
    # Cached events can never rescue a revoked/unavailable Activity endpoint.
    if coverage["state"] not in {"unavailable", "disabled"}:
        remember(owner, values, available)
    with store._connect() as db:
        db.execute("""INSERT INTO project_history_scans
            (user_id,server,uid,observed_at,start_at,end_at,oldest_at,status) VALUES(?,?,?,?,?,?,?,?)""",
                   (*owner, int(time.time()), start, end, coverage["oldest"], coverage["state"]))
    rows, observed_since = observed(owner, start, end)
    if len(rows) > MAX_RESULTS:
        notes.append("Достигнут предел 2000 сохранённых событий; сузьте период.")
        rows = rows[:MAX_RESULTS]
    if coverage["state"] in {"unavailable", "disabled"}:
        rows = []
    # Re-fetch native permissions after reading the log and any archived metadata.
    current, current_notes = await resources()
    notes.extend(current_notes)
    if context() != owner:
        raise ValueError("Личное подключение изменилось. Повторите запрос.")
    await identity.validate_current()
    filtered = []
    verified_wiki = set()
    denied_wiki = set()
    live_ids = {int(value["activity_id"]) for value in values}
    folder = None
    for row in rows:
        key = row["kind"], row["object_id"]
        resource = current.get(key)
        if not resource:
            continue
        if board is not None:
            if row["event_board_id"] is None:
                notes.append("События без подтверждённого ID доски в исходном журнале не вошли в фильтр проекта.")
                continue
            if row["event_board_id"] != int(board):
                continue
        if row["event_board_id"] is not None and ("board", row["event_board_id"]) not in current:
            # A card moved from a project the person can no longer read.
            continue
        if collective is not None and resource.get("collective") != int(collective):
            continue
        if card is not None and key != ("card", int(card)):
            continue
        if actor is not None and row["actor_uid"] != actor:
            continue
        if key in denied_wiki:
            continue
        if key[0] == "wiki" and key not in verified_wiki:
            try:
                folder = folder if folder is not None else await wiki.user_folder()
                await wiki.read(resource["entry"], folder)
                verified_wiki.add(key)
            except Exception:
                denied_wiki.add(key)
                notes.append("История недоступной статьи скрыта.")
                continue
        filtered.append({**row, "resource": {k: v for k, v in resource.items() if k != "entry"},
                         "cached": row["activity_id"] not in live_ids})
    await identity.validate_current()
    if context() != owner:
        raise ValueError("Личное подключение изменилось. Повторите запрос.")
    notes += coverage["warnings"]
    notes += ["История ограничена настройками и сроком хранения Nextcloud. Пропуски до начала наблюдений и между запросами исключить нельзя.",
              "Удалённые и недоступные объекты скрыты. Отсутствие событий не означает отсутствие работы.",
              "Журнал изменений не подтверждает участие во встрече."]
    return {"events": filtered, "warnings": list(dict.fromkeys(notes)), "observed_since": observed_since,
            "coverage": coverage, "resources": current, "first": first, "last": last}
