"""Russian presentation of source dates. Storage and API values remain ISO."""
from datetime import date, datetime
import os
from zoneinfo import ZoneInfo


def zone():
    return ZoneInfo(os.getenv("MEETING_TIMEZONE", "Europe/Moscow"))


def day(value):
    return date.fromisoformat(str(value)).strftime("%d.%m.%Y")


def moment(value):
    parsed = datetime.fromtimestamp(value, zone())
    label = "МСК" if zone().key == "Europe/Moscow" else parsed.strftime("%Z")
    return parsed.strftime("%d.%m.%Y %H:%M") + " " + label


def due(value):
    if not value:
        return "не указан"
    from nextcloud_objects import format_due_date
    result = format_due_date(value, timezone_name=zone().key)
    # Do not expose a malformed machine timestamp as a readable deadline.
    import re
    return "дата не распознана" if re.search(r"\d{4}-\d{2}-\d{2}T", result) else result
