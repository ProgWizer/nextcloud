"""Local activity presentation; titles and account names are never translated.

Rich parameters are preferred. Legacy cached English sentences use a bounded
grammar; unknown formats are labelled without inventing an action.
"""
import re

from display_dates import due


def display(event):
    return event.get("subject_display") or legacy(event.get("subject"))


def subject(value):
    raw = str(value.get("subject") or "")
    # An already Russian plain subject is authoritative. Some older servers
    # supply an incomplete rich template alongside it.
    if raw and not re.match(r"^(?:You have |.+? has )", raw):
        return legacy(raw)
    rich = value.get("subject_rich")
    if isinstance(rich, list) and len(rich) == 2:
        template, params = rich
    elif isinstance(rich, dict):
        template, params = rich.get("0", ""), rich.get("1", {})
    else:
        template, params = raw, {}
    if not isinstance(template, str) or not isinstance(params, dict):
        template, params = raw, {}
    # The native structured template disambiguates titles containing English
    # grammar. It is rendered only after the existing ID/permission checks.
    if params and re.match(r"^(?:You have |\{user\} has )", template):
        result = legacy(template)
        def name(match):
            key = match.group(1)
            entry = params.get(key)
            value = (entry.get("name") if isinstance(entry, dict) else entry)
            if key in {"after", "before"} and "due date" in template:
                value = due(value)
            return str(value or "не указано")
        return re.sub(r"\{(\w+)\}", name, result)
    return legacy(raw)


def legacy(raw):
    raw = str(raw or "")
    # Russian server-localized messages pass through verbatim.
    if re.match(r"^(?:Вы\b|\S+ (?:(?:создал|изменил|удалил|назначил|отметил|добавил))|\S+: (?:создание|удаление|завершение|возврат|назначение|снятие|предоставление|отзыв|переименование|восстановление|перенос|изменение)|Изменение|Запись журнала)", raw):
        return raw
    own = raw.startswith("You have ")
    text = raw[9:] if own else raw
    actor = "Вы" if own else None
    if actor is None:
        match = re.match(r"^(.+?) has (.+)$", text)
        if match:
            actor, text = match.groups()
    if actor is None:
        # Preserve other Russian subjects, but never expose unknown English UI.
        localized = re.match(r"^\S+\s+[А-Яа-яЁё]+", raw)
        return raw if raw and (localized or not re.match(r"^[A-Za-z{]", raw)) else fallback()
    rules = [
        (r"created card (.+) in list (.+) on board (.+)", "создание карточки «{}»; колонка «{}»; проект «{}»"),
        (r"deleted card (.+) in list (.+) on board (.+)", "удаление карточки «{}»; колонка «{}»; проект «{}»"),
        (r"marked (?:the )?card (.+) as done in list (.+) on board (.+)", "завершение карточки «{}»; колонка «{}»; проект «{}»"),
        (r"marked (?:the )?card (.+) as undone in list (.+) on board (.+)", "возврат карточки «{}» в работу; колонка «{}»; проект «{}»"),
        (r"assigned (.+) to card (.+) on board (.+)", "назначение исполнителя «{}»; карточка «{}»; проект «{}»"),
        (r"unassigned (.+) from card (.+) on board (.+)", "снятие назначения «{}»; карточка «{}»; проект «{}»"),
        (r"created a new board (.+)", "создание проекта «{}»"),
        (r"created a new list (.+) on board (.+)", "создание колонки «{}»; проект «{}»"),
        (r"shared the board (.+) with (.+)", "предоставление доступа к проекту «{}» пользователю «{}»"),
        (r"removed (.+) from the board (.+)", "отзыв доступа у «{}»; проект «{}»"),
        (r"renamed (?:the )?board (.+) to (.+)", "переименование проекта «{}» в «{}»"),
        (r"renamed (?:the )?card (.+) to (.+)", "переименование карточки «{}» в «{}»"),
        (r"renamed list (.+) to (.+) on board (.+)", "переименование колонки «{}» в «{}»; проект «{}»"),
        (r"deleted list (.+) on board (.+)", "удаление колонки «{}»; проект «{}»"),
        (r"deleted the board (.+)", "удаление проекта «{}»"),
        (r"restored the board (.+)", "восстановление проекта «{}»"),
        (r"archived the board (.+)", "перенос проекта «{}» в архив"),
        (r"unarchived the board (.+)", "восстановление проекта «{}» из архива"),
        (r"(?:added a description to |updated the description of (?:the )?)card (.+) in list (.+) on board (.+)", "изменение описания карточки «{}»; колонка «{}»; проект «{}»"),
        (r"archived card (.+) in list (.+) on board (.+)", "перенос карточки «{}» в архив; колонка «{}»; проект «{}»"),
        (r"unarchived card (.+) in list (.+) on board (.+)", "восстановление карточки «{}» из архива; колонка «{}»; проект «{}»"),
        (r"removed the due date of card (.+)", "снятие срока карточки «{}»"),
        (r"set the due date of card (.+) to (.+)", "назначение срока карточки «{}»: {}"),
    ]
    for pattern, translated in rules:
        match = re.fullmatch(pattern, text, flags=re.DOTALL)
        if match:
            fields = list(match.groups())
            if "due date" in text and len(fields) == 2 and not fields[1].startswith("{"):
                fields[1] = due(fields[1])
            return f"{actor}: " + translated.format(*fields)
    return fallback()


def fallback():
    return "Запись журнала Nextcloud. Подробности доступны по ссылке на источник."
