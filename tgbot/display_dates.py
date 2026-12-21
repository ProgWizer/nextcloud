"""Russian presentation of source dates. Storage and API values remain ISO."""
from datetime import date, datetime
import os
import re
from zoneinfo import ZoneInfo


def zone():
    return ZoneInfo(os.getenv("MEETING_TIMEZONE", "Europe/Moscow"))


def day(value):
    return date.fromisoformat(str(value)).strftime("%d.%m.%Y")


def moment(value):
    parsed = datetime.fromtimestamp(value, zone())
    label = "МСК" if zone().key == "Europe/Moscow" else parsed.strftime("%Z")
    return parsed.strftime("%d.%m.%Y %H:%M") + " " + label


def instant(value):
    """Show an aware source timestamp without changing its stored value."""
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError()
        return moment(parsed.timestamp())
    except (ValueError, TypeError, OverflowError, OSError):
        return "время не распознано"


def transcript_dates(text):
    return re.sub(r"(?m)^(- Дата обработки: )"
                  r"(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})? *(?:Z|[+-]\d{2}:?\d{2}))$",
                  lambda match: match[1] + instant(match[2]), text)


def due(value):
    if not value:
        return "не указан"
    from nextcloud_objects import format_due_date
    result = format_due_date(value, timezone_name=zone().key)
    # Do not expose a malformed machine timestamp as a readable deadline.
    import re
    return "дата не распознана" if re.search(r"\d{4}-\d{2}-\d{2}T", result) else result
