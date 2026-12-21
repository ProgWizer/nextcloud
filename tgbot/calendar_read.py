"""Fresh CalDAV agenda and free intervals; recurrence expansion stays on server."""
import asyncio
from datetime import date, datetime, time, timedelta, timezone
import json
import os
import re
import time as clock_time
import xml.etree.ElementTree as ET
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import nextcloud_objects as nc
import workflow_store as store

DAV, CAL = "{DAV:}", "{urn:ietf:params:xml:ns:caldav}"
DEFAULT = {"calendars": None, "timezone": "Europe/Moscow", "work_start": "09:00", "work_end": "18:00",
           "weekdays": [0, 1, 2, 3, 4], "duration": 60, "buffer": 0}


def initialize():
    with store._connect() as db:
        db.execute("CREATE TABLE IF NOT EXISTS calendar_preferences(user_id INTEGER PRIMARY KEY,value_json TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS calendar_inputs(user_id INTEGER PRIMARY KEY,kind TEXT NOT NULL,created_at INTEGER NOT NULL)")


def clear_input(user):
    from miniapp_tools import cabinet_input
    scope = cabinet_input.get()
    if scope is not None:
        scope.pop("calendar", None)
        return
    with store._connect() as db:
        db.execute("DELETE FROM calendar_inputs WHERE user_id=?", (user,))


def input_request(user):
    from miniapp_tools import cabinet_input
    scope = cabinet_input.get()
    if scope is not None:
        return scope.get("calendar")
    with store._connect() as db:
        row = db.execute("SELECT * FROM calendar_inputs WHERE user_id=?", (user,)).fetchone()
    return {**dict(row), "expired": row["created_at"] < int(clock_time.time())-1800} if row else None


def set_input(user, kind):
    if kind not in {"range", "hours", "weekdays", "timezone", "duration", "buffer"}:
        raise ValueError("Неизвестная настройка.")
    from miniapp_tools import cabinet_input
    scope = cabinet_input.get()
    if scope is not None:
        scope["calendar"] = {"kind": kind, "expired": False}
        return
    store.clear_edit_request(user)
    store.cancel_ready_actions(user)
    store.set_input_mode(user, None)
    import material_checks
    material_checks.clear_input(user)
    from review_ui import _deck_edit_requests
    _deck_edit_requests.pop(user, None)
    with store._connect() as db:
        db.execute("INSERT OR REPLACE INTO calendar_inputs VALUES(?,?,?)", (user, kind, int(clock_time.time())))


def preferences(user, changes=None):
    with store._connect() as db:
        row = db.execute("SELECT value_json FROM calendar_preferences WHERE user_id=?", (user,)).fetchone()
        value = {**DEFAULT, "timezone": os.getenv("MEETING_TIMEZONE", DEFAULT["timezone"]),
                 **(json.loads(row[0]) if row else {}), **(changes or {})}
        ZoneInfo(value["timezone"])
        start, end = time.fromisoformat(value["work_start"]), time.fromisoformat(value["work_end"])
        if (not all(re.fullmatch(r"\d{2}:\d{2}", value[name]) for name in ("work_start", "work_end"))
                or start.tzinfo or end.tzinfo or end <= start):
            raise ValueError("Рабочий интервал должен заканчиваться позже начала в тот же день.")
        if not value["weekdays"] or any(type(day) is not int or day not in range(7) for day in value["weekdays"]):
            raise ValueError("Укажите рабочие дни от 1 до 7.")
        if type(value["duration"]) is not int or not 1 <= value["duration"] <= 10080:
            raise ValueError("Длительность должна быть от 1 до 10080 минут.")
        if type(value["buffer"]) is not int or not 0 <= value["buffer"] <= 240:
            raise ValueError("Буфер должен быть от 0 до 240 минут.")
        if value["calendars"] is not None and (not isinstance(value["calendars"], list)
                                               or any(not isinstance(path, str) for path in value["calendars"])):
            raise ValueError("Выберите календари заново.")
        if changes is not None:
            db.execute("INSERT OR REPLACE INTO calendar_preferences VALUES(?,?)", (user, json.dumps(value)))
    return value


def split_unquoted(value, separator):
    result, start, quoted = [], 0, False
    for index, char in enumerate(value):
        if char == '"':
            quoted = not quoted
        elif char == separator and not quoted:
            result.append(value[start:index])
            start = index+1
    if quoted:
        raise ValueError("Некорректное свойство iCalendar.")
    result.append(value[start:])
    return result


def properties(ics):
    lines = re.sub(r"\r?\n[ \t]", "", ics).replace("\r\n", "\n").split("\n")
    stack, events, event, calendar_count = [], [], None, 0
    for line in lines:
        if not line:
            continue
        pieces = split_unquoted(line, ":")
        if len(pieces) < 2:
            raise ValueError("Некорректная строка iCalendar.")
        left, value = pieces[0], ":".join(pieces[1:])
        parts = split_unquoted(left, ";")
        name = parts[0].upper()
        if name == "BEGIN":
            if value.upper() == "VCALENDAR":
                if stack or calendar_count:
                    raise ValueError("Некорректный контейнер iCalendar.")
                calendar_count += 1
            if value.upper() == "VEVENT" and stack != ["VCALENDAR"]:
                raise ValueError("Событие находится вне календаря.")
            stack.append(value.upper())
            if value.upper() == "VEVENT":
                if event is not None:
                    raise ValueError("Вложенное событие iCalendar.")
                event = {}
            continue
        if name == "END":
            if not stack or stack.pop() != value.upper():
                raise ValueError("Незавершённый компонент iCalendar.")
            if value.upper() == "VEVENT":
                events.append(event)
                event = None
            continue
        if event is None or not stack or stack[-1] != "VEVENT":
            continue  # VALARM and VTIMEZONE properties do not become event fields.
        if name not in {"UID", "DTSTART", "DTEND", "DURATION", "RECURRENCE-ID", "SUMMARY", "CLASS", "STATUS",
                        "TRANSP", "RRULE", "RDATE", "EXDATE", "EXRULE", "URL", "DESCRIPTION", "LOCATION"}:
            continue
        parameters = {}
        for part in parts[1:]:
            key, separator, content = part.partition("=")
            if not separator or key.upper() in parameters:
                raise ValueError("Некорректные параметры iCalendar.")
            parameters[key.upper()] = content.strip('"')
        if name in event:
            raise ValueError("Сервер не раскрыл повторяющееся свойство iCalendar.")
        event[name] = (value, parameters)
    if stack or event is not None or calendar_count != 1 or not events:
        raise ValueError("Незавершённый iCalendar.")
    return events


def calendar_time(prop, zone):
    value, params = prop
    if params.get("VALUE") == "DATE" or re.fullmatch(r"\d{8}", value):
        return datetime.combine(datetime.strptime(value, "%Y%m%d").date(), time.min, zone), True
    if value.endswith("Z"):
        return datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc), False
    local_zone = ZoneInfo(params.get("TZID") or str(zone))
    result = datetime.strptime(value, "%Y%m%dT%H%M%S").replace(tzinfo=local_zone)
    if (result.astimezone(timezone.utc).astimezone(local_zone).replace(tzinfo=None) != result.replace(tzinfo=None)
            or result.replace(fold=0).utcoffset() != result.replace(fold=1).utcoffset()):
        raise ValueError("Неоднозначное время календаря; свободное время не подтверждено.")
    return result, False


def ical_duration(value):
    match = re.fullmatch(r"P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", value)
    if not match or not any(match.groups()):
        raise ValueError("Неизвестная длительность календарного события.")
    weeks, days, hours, minutes, seconds = (int(part or 0) for part in match.groups())
    return timedelta(weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds)


def text_property(value):
    return re.sub(r"\\([nN,;\\])", lambda match: "\n" if match[1] in "nN" else match[1], value)


def parse_events(ics, calendar, start, end, zone, *, for_recording=False):
    result = []
    source_zone = ZoneInfo(calendar.get("timezone") or str(zone))
    for event in properties(ics):
        value = lambda key, default="": event.get(key, (default, {}))[0]
        if value("STATUS").upper() == "CANCELLED":
            continue
        if {"RRULE", "RDATE", "EXDATE", "EXRULE"} & set(event):
            raise ValueError("Сервер не раскрыл повторения. Свободное время не подтверждено.")
        if not value("UID") or "DTSTART" not in event:
            raise ValueError("Сервер вернул неполное событие.")
        beginning, all_day = calendar_time(event["DTSTART"], source_zone)
        if "DTEND" in event and "DURATION" in event:
            raise ValueError("Противоречащие границы события.")
        if "DTEND" in event:
            ending, end_all_day = calendar_time(event["DTEND"], source_zone)
            if all_day != end_all_day:
                raise ValueError("Несовместимые границы события.")
        elif "DURATION" in event:
            duration = ical_duration(value("DURATION"))
            if all_day:
                if duration.seconds or duration.microseconds:
                    raise ValueError("У события на весь день указана неполная дата.")
                ending = beginning+duration
            else:
                ending = (beginning.astimezone(timezone.utc)+duration).astimezone(beginning.tzinfo)
        else:
            ending = beginning + (timedelta(days=1) if all_day else timedelta())
        beginning, ending = beginning.astimezone(timezone.utc), ending.astimezone(timezone.utc)
        if ending < beginning or (all_day and ending == beginning):
            raise ValueError("Конец события раньше начала.")
        if beginning >= end or ending < start or (ending == start and ending != beginning):
            continue
        private = value("CLASS").upper() in {"PRIVATE", "CONFIDENTIAL"}
        result.append({"uid": value("UID"), "instance": value("RECURRENCE-ID"), "start": beginning, "end": ending,
                       "title": "Занято" if private else " ".join(text_property(value("SUMMARY", "Без названия")).split())[:240],
                       "private": private, "all_day": all_day, "busy": value("TRANSP").upper() != "TRANSPARENT",
                       "calendar": str(calendar["name"])[:100], "calendar_url": calendar["url_path"]})
        if for_recording:
            result[-1]["recording_links"] = list(dict.fromkeys(
                match for field in ("URL", "LOCATION", "DESCRIPTION")
                for match in re.findall(r"https://telemost\.yandex\.ru/j/[0-9]{8,20}(?![0-9A-Za-z_/])",
                                        text_property(value(field)))
            ))
    return result


async def read_calendar(calendar, start, end, zone, *, for_recording=False):
    stamp = lambda value: value.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    body = (f'<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
            f'<d:prop><c:calendar-data><c:expand start="{stamp(start)}" end="{stamp(end)}"/>'
            '</c:calendar-data></d:prop><c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">'
            f'<c:time-range start="{stamp(start)}" end="{stamp(end)}"/></c:comp-filter></c:comp-filter>'
            '</c:filter></c:calendar-query>').encode()
    _, raw = await nc._request("REPORT", calendar["url_path"], data=body,
                              extra_headers={"Depth": "1", "Content-Type": "application/xml; charset=utf-8"},
                              expected=(207,), response_limit=4*1024*1024)
    root = ET.fromstring(raw)
    if root.tag != DAV+"multistatus" or root.find(".//"+DAV+"error") is not None:
        raise ValueError("Неполный ответ календаря.")
    events = []
    for response in root.findall(DAV+"response"):
        href = response.findtext(DAV+"href") or ""
        if not urlparse(href).path.startswith(calendar["url_path"]):
            raise ValueError("Ответ относится к другому календарю.")
        found = False
        for propstat in response.findall(DAV+"propstat"):
            data = propstat.find(DAV+"prop/"+CAL+"calendar-data")
            if data is None:
                continue
            if not re.search(r"\s200(?:\s|$)", propstat.findtext(DAV+"status") or ""):
                raise ValueError("Не удалось прочитать все события календаря.")
            found = True
            events.extend(parse_events(data.text or "", calendar, start, end, zone, for_recording=for_recording))
        if not found:
            raise ValueError("Не удалось прочитать все события календаря.")
    return events


async def agenda(user, first, last):
    prefs = preferences(user)
    if not isinstance(first, date) or not isinstance(last, date) or not 0 <= (last-first).days < 31:
        raise ValueError("Выберите период от 1 до 31 дня.")
    zone = ZoneInfo(prefs["timezone"])
    start = datetime.combine(first, time.min, zone).astimezone(timezone.utc)
    end = datetime.combine(last+timedelta(days=1), time.min, zone).astimezone(timezone.utc)
    calendars = await nc.list_calendars(include_readonly=True)
    selected = calendars if prefs["calendars"] is None else [calendar for calendar in calendars
                                                              if calendar["url_path"] in prefs["calendars"]]
    missing = set(prefs["calendars"] or [])-{calendar["url_path"] for calendar in calendars}
    warnings = ["Часть выбранных календарей больше недоступна. Выберите источники заново."] if missing else []
    if not selected:
        warnings.append("Нет выбранных календарей с подтверждённым правом чтения.")
    semaphore = asyncio.Semaphore(4)
    async def read(calendar):
        async with semaphore:
            margin = timedelta(minutes=prefs["buffer"])
            return await read_calendar(calendar, start-margin, end+margin, zone)
    results = await asyncio.gather(*(read(calendar) for calendar in selected), return_exceptions=True)
    events, seen = [], set()
    for calendar, result in zip(selected, results):
        if isinstance(result, BaseException):
            warnings.append(str(calendar["name"])[:100]+": события не удалось полностью прочитать.")
            continue
        for event in result:
            key = event["calendar_url"], event["uid"], event["instance"], event["start"], event["end"]
            if key not in seen:
                seen.add(key)
                events.append(event)
    return {"events": sorted(events, key=lambda event: (event["start"], event["end"], event["calendar"])),
            "calendars": selected, "warnings": warnings, "complete": bool(selected) and not warnings,
            "preferences": prefs, "first": first, "last": last}


def free_intervals(result, *, now=None):
    if not result["complete"]:
        raise ValueError("Занятость прочитана не полностью. Свободные интервалы не подтверждены.")
    prefs = result["preferences"]
    zone = ZoneInfo(prefs["timezone"])
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    buffer = timedelta(minutes=prefs["buffer"])
    busy = sorted((event["start"]-buffer, event["end"]+buffer)
                  for event in result["events"] if event["busy"] and event["end"] > event["start"])
    slots, day = [], result["first"]
    def rounded(value):
        return value.replace(second=0, microsecond=0)+(timedelta(minutes=1) if value.second or value.microsecond else timedelta())
    while day <= result["last"]:
        if day.weekday() in prefs["weekdays"]:
            local_start = datetime.combine(day, time.fromisoformat(prefs["work_start"]), zone)
            local_end = datetime.combine(day, time.fromisoformat(prefs["work_end"]), zone)
            for boundary in (local_start, local_end):
                if (boundary.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) != boundary.replace(tzinfo=None)
                        or boundary.replace(fold=0).utcoffset() != boundary.replace(fold=1).utcoffset()):
                    raise ValueError("Рабочие часы попали на перевод часов; уточните настройки.")
            beginning = rounded(max(local_start.astimezone(timezone.utc), now))
            ending = local_end.astimezone(timezone.utc)
            for busy_start, busy_end in busy:
                if busy_end <= beginning or busy_start >= ending:
                    continue
                if busy_start-beginning >= timedelta(minutes=prefs["duration"]):
                    slots.append((beginning.astimezone(zone), busy_start.astimezone(zone)))
                beginning = rounded(max(beginning, busy_end))
            if ending-beginning >= timedelta(minutes=prefs["duration"]):
                slots.append((beginning.astimezone(zone), ending.astimezone(zone)))
        day += timedelta(days=1)
    return slots
