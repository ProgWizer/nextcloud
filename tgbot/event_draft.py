"""Explicit standalone calendar drafts; no recording or model call required."""
from datetime import datetime, timedelta, timezone
import os
import re
from zoneinfo import ZoneInfo

import nextcloud_objects as nc

FIELDS = {"название": "title", "дата": "date", "время": "time", "начало": "start",
          "конец": "end", "длительность": "duration", "календарь": "calendar",
          "описание": "details"}
DEFAULT_DURATION = 60
TIME_HINT = "Укажите дату и время, например 21.10.2026 в 14:00."
DATE_TEXT = (r"(?:\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}(?:\.\d{2,4})?|"
             r"\d{1,2}\s+(?:января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)(?:\s+\d{4})?|"
             r"сегодня|завтра|послезавтра)")
CLOCK = r"\d{1,2}:\d{2}"


def duration_minutes(value):
    text = str(value).strip().lower().replace(",", ".")
    if re.fullmatch(r"\d+", text):
        minutes = int(text)
    else:
        match = re.fullmatch(r"(?:(\d+(?:\.\d+)?)\s*(?:ч|час|часа|часов)\.?\s*)?"
                             r"(?:(\d+)\s*(?:м|мин|минута|минуты|минут)\.?)?", text)
        if not match or not any(match.groups()):
            raise ValueError("Укажите длительность: 45 минут, 1 час 30 минут или число минут.")
        minutes = float(match[1] or 0)*60 + int(match[2] or 0)
    if not 1 <= minutes <= 10080 or int(minutes) != minutes:
        raise ValueError("Длительность должна быть целым числом минут от 1 до 10080 (7 суток).")
    return int(minutes)


def explicit_time(value, *, reference=None, date_hint=None):
    """Require an actual clock time; a date alone must never become midnight."""
    zone = ZoneInfo(os.getenv("MEETING_TIMEZONE", "Europe/Moscow"))
    text = str(value or "").strip().rstrip(".")
    if zone.key == "Europe/Moscow":
        text = re.sub(r"(?:\.\s*|\s+)(?:время московское|мск)$", "", text, flags=re.I).rstrip(". ")
    clock_first = re.fullmatch(rf"(?:в\s+)?({CLOCK})\s+({DATE_TEXT})", text, re.I)
    if clock_first:
        text = f"{clock_first[2]} {clock_first[1]}"
    if date_hint and re.fullmatch(r"\d{1,2}:\d{2}", text):
        date = (datetime.fromisoformat(date_hint).date() if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_hint)
                else explicit_time(date_hint).astimezone(zone).date())
        text = f"{date.isoformat()} {text.zfill(5)}"
    if not re.search(r"\d{1,2}:\d{2}", text):
        raise ValueError(TIME_HINT)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        try:
            parsed = nc.parse_human_datetime(text, timezone_name=str(zone), now=reference,
                                             roll_forward_year=False)
        except ValueError as exc:
            raise ValueError(TIME_HINT) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=zone)
    # Detect nonexistent local wall times in time zones with daylight saving.
    if parsed.astimezone(timezone.utc).astimezone(parsed.tzinfo).replace(tzinfo=None) != parsed.replace(tzinfo=None):
        raise ValueError("Такого местного времени нет; укажите время со смещением UTC.")
    if isinstance(parsed.tzinfo, ZoneInfo) and parsed.replace(fold=0).utcoffset() != parsed.replace(fold=1).utcoffset():
        raise ValueError("Время неоднозначно при переводе часов; укажите смещение UTC.")
    return parsed


def elapsed_minutes(start, end):
    return (end.astimezone(timezone.utc)-start.astimezone(timezone.utc)).total_seconds()/60


def add_duration(start, minutes):
    return (start.astimezone(timezone.utc)+timedelta(minutes=minutes)).astimezone(start.tzinfo)


def _interval_minutes(start, end):
    actual = elapsed_minutes(start, end)
    if actual <= 0:
        raise ValueError("Конец встречи должен быть позже начала.")
    if actual != int(actual):
        raise ValueError("Выберите время, чтобы длительность была в целых минутах.")
    return duration_minutes(int(actual))


def with_default_duration(payload):
    if (not payload.get("start") or payload.get("end") or payload.get("duration_minutes") is not None
            or payload.get("event_input_errors")):
        return payload
    try:
        start = explicit_time(payload["start"])
    except (ValueError, TypeError):
        return payload
    return {**payload, "end": add_duration(start, DEFAULT_DURATION).isoformat(),
            "duration_minutes": DEFAULT_DURATION, "duration_default": True}


def draft_from_text(text, *, reference=None):
    text = text.strip()
    if not text or len(text) > 12000:
        raise ValueError("Пришлите запрос длиной от 1 до 12000 символов.")
    reference = reference or datetime.now(ZoneInfo(os.getenv("MEETING_TIMEZONE", "Europe/Moscow")))
    pattern = r"(?:^|[;\n])\s*(" + "|".join(FIELDS) + r")\s*:\s*"
    matches = list(re.finditer(pattern, text, re.I))
    values, errors = {}, {}
    for index, match in enumerate(matches):
        name = FIELDS[match[1].lower()]
        end = matches[index+1].start() if index+1 < len(matches) else len(text)
        value = text[match.end():end].strip(" ;\n")
        if name in values and values[name] != value:
            errors[name] = "Указаны разные значения; выберите нужное."
        else:
            values[name] = value
    for key in errors:
        values.pop(key, None)
    leading = text[:matches[0].start()].strip(" ;\n") if matches else text.splitlines()[0]
    inline_start = None
    if not any(key in values or key in errors for key in ("start", "date", "time")):
        suffix = re.search(rf"\s+((?:в\s+)?{CLOCK}\s+{DATE_TEXT}|{DATE_TEXT}\s+(?:в\s+)?{CLOCK})(?:\s+МСК)?[.!]?$",
                           leading, re.I)
        if suffix:
            inline_start = suffix[1]
            leading = leading[:suffix.start()].rstrip(" ,—-") or leading
    payload = {"title": values.get("title", leading)[:240], "details": values.get("details", "" if inline_start else text),
               "start": None, "end": None, "duration_minutes": None,
               "calendar_hint": values.get("calendar", ""), "draft_origin": "local_event",
               "evidence_quote": text[:300], "timecode": ""}
    start = end = duration = None
    try:
        duration = duration_minutes(values["duration"]) if "duration" in values else None
    except ValueError as exc:
        errors["duration"] = str(exc)
    try:
        start_input = values.get("start") or inline_start
        if values.get("date") and values.get("time"):
            combined = explicit_time(values["date"] + " " + values["time"], reference=reference)
            if start_input and explicit_time(start_input, reference=reference) != combined:
                raise ValueError("Начало противоречит указанным дате и времени.")
            start = combined
        elif start_input:
            start = explicit_time(start_input, reference=reference)
        elif values.get("date") or values.get("time"):
            raise ValueError("Укажите и дату, и время начала.")
        if any(key in errors for key in ("start", "date", "time")):
            start = None
    except ValueError as exc:
        errors["start"] = str(exc)
    try:
        end = explicit_time(values["end"], reference=reference,
                            date_hint=start.isoformat() if start else None) if "end" in values else None
        if start and end:
            actual = _interval_minutes(start, end)
            if duration is not None and actual != duration:
                raise ValueError("Конец и длительность противоречат друг другу. Уточните длительность или конец.")
            duration = actual
        elif start and duration is not None:
            end = add_duration(start, duration)
        if any(key in errors for key in ("end", "duration")):
            end = duration = None
    except ValueError as exc:
        end = duration = None
        errors["end"] = str(exc)
    payload.update(start=start.isoformat() if start else None, end=end.isoformat() if end else None,
                   duration_minutes=duration, event_input_errors=errors)
    return {"tasks": [], "wiki_draft": {}, "calendar_events": [with_default_duration(payload)]}


def edit(payload, field, value):
    """Preview and commit use identical date/duration dependency rules."""
    result = {**payload, field: value}
    errors = dict(result.get("event_input_errors") or {})
    errors.pop(field, None)
    if field in {"start", "end", "duration_minutes"}:
        corrected = ("start", "date", "time") if field == "start" else ("end", "duration")
        for key in corrected:
            errors.pop(key, None)
        if field != "start":
            result.pop("duration_default", None)
        start = explicit_time(result["start"]) if result.get("start") else None
        if field in {"start", "duration_minutes"} and start and result.get("duration_minutes"):
            result["end"] = add_duration(start, duration_minutes(result["duration_minutes"])).isoformat()
        elif start and result.get("end"):
            result["duration_minutes"] = _interval_minutes(start, explicit_time(result["end"]))
    result["event_input_errors"] = errors
    return with_default_duration(result)


def problems(payload):
    result = []
    if not payload.get("title"):
        result.append("название")
    try:
        start = explicit_time(payload.get("start"))
    except (ValueError, TypeError):
        start = None
        result.append("дата и время начала")
    try:
        end = explicit_time(payload.get("end"))
        if start:
            _interval_minutes(start, end)
    except (ValueError, TypeError):
        result.append("длительность или дата и время конца")
    if not payload.get("calendar_url"):
        result.append("календарь с правом создания событий")
    result += list(dict.fromkeys((payload.get("event_input_errors") or {}).values()))
    return result
