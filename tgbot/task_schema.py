"""Portable structured task roles inside one managed Deck description block."""
import base64
import hashlib
import html
import json
import re

START = "<!-- meeting-bot:task:v1:"
END = "<!-- /meeting-bot:task -->"
MAX_CONTROLLERS = 20


class TaskFormatError(ValueError):
    pass


def people(values, *, limit=MAX_CONTROLLERS):
    if not isinstance(values, list) or len(values) > limit:
        raise TaskFormatError("Выберите не больше 20 контролирующих.")
    result = {}
    for value in values:
        if not isinstance(value, dict):
            raise TaskFormatError("Не удалось прочитать аккаунт участника.")
        uid = value.get("uid")
        name = value.get("name") or value.get("displayname") or uid
        if not isinstance(uid, str) or not uid.strip() or len(uid) > 255 or any(ord(c) < 32 for c in uid):
            raise TaskFormatError("Не удалось прочитать ID участника.")
        if not isinstance(name, str) or len(name) > 500:
            raise TaskFormatError("Не удалось прочитать имя участника.")
        result[uid] = {"uid": uid, "name": name}
    return list(result.values())


def assignees(card):
    users = []
    for assignment in card.get("assignedUsers") or []:
        if not isinstance(assignment, dict):
            raise TaskFormatError("Формат назначения исполнителя не распознан.")
        if assignment.get("type", 0) in (1, "1"):
            continue  # A group identifier is never an individual assignee UID.
        if assignment.get("type", 0) not in (0, "0"):
            raise TaskFormatError("Тип назначения исполнителя не поддерживается.")
        user = assignment.get("participant") if isinstance(assignment, dict) else None
        if isinstance(user, dict):
            users.append({"uid": user.get("uid"), "name": user.get("displayname") or user.get("uid")})
        elif isinstance(assignment, dict) and assignment.get("uid"):
            users.append(assignment)
        else:
            raise TaskFormatError("Не удалось прочитать аккаунт исполнителя.")
    return people(users, limit=10_000)


def validate(meta):
    if not isinstance(meta, dict) or type(meta.get("version")) is not int or meta.get("version") != 1 or meta.get("control_rule") != "any":
        raise TaskFormatError("Формат полей карточки не поддерживается. Существующие данные сохранены.")
    allowed = {"version", "control_rule", "controllers", "project", "stage", "result", "table_hash", "assignee_text", "sources", "control"}
    if set(meta) - allowed:
        raise TaskFormatError("В карточке есть новые поля. Обновите бот перед редактированием.")
    result = dict(meta)
    result["controllers"] = people(meta.get("controllers"))
    for key in ("project", "stage", "result", "assignee_text"):
        value = meta.get(key, "")
        if not isinstance(value, str) or len(value) > 4000:
            raise TaskFormatError("Не удалось прочитать поля карточки.")
        result[key] = value
    sources = meta.get("sources", [])
    if not isinstance(sources, list) or len(sources) > 20 or any(not isinstance(s, str) or len(s) > 4000 for s in sources):
        raise TaskFormatError("Не удалось прочитать ссылки на материалы.")
    result["sources"] = sources
    if "control" in meta:
        from task_control import validate_control
        result["control"] = validate_control(meta["control"])
    return result


def parse(description):
    """Return exact text around the generated section. Never guess malformed data."""
    description = description or ""
    if "meeting-bot:task" not in description:
        return description, "", None
    if (description.count(START) != 1 or description.count(END) != 1
            or description.count("<!-- meeting-bot:task:") != 1):
        raise TaskFormatError("Блок полей карточки повреждён. Исходное описание сохранено.")
    start = description.index(START)
    close = description.find(" -->", start)
    end = description.index(END)
    if close < 0 or end < close:
        raise TaskFormatError("Блок полей карточки повреждён.")
    encoded = description[start + len(START):close]
    if len(encoded) > 40_000:
        raise TaskFormatError("Блок полей карточки слишком большой.")
    try:
        meta = validate(json.loads(base64.b64decode(encoded, altchars=b"-_", validate=True).decode("utf-8")))
    except (ValueError, UnicodeError, TypeError) as exc:
        raise TaskFormatError("Не удалось прочитать поля карточки. Исходное описание сохранено.") from exc
    table = description[close + 4:end]
    if meta.get("table_hash") != hashlib.sha256(table.encode()).hexdigest():
        raise TaskFormatError("Таблица изменена вручную. Сохраните изменения перед обновлением через бот.")
    return description[:start], description[end + len(END):], meta


def metadata(controllers=(), *, project="", stage="", result="", assignee_text="", sources=()):
    return validate({"version": 1, "control_rule": "any", "controllers": list(controllers),
                     "project": project, "stage": stage, "result": result, "assignee_text": assignee_text, "sources": list(sources)})


def _cell(value):
    text = html.escape(str(value or "—"), quote=False)
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\r", "").replace("\n", "<br>")


def _source_lines(sources, *, canonical=True):
    from nextcloud_objects import canonical_file_link
    rendered = []
    for line in sources:
        match = re.fullmatch(r"(Оригинальная запись|Расшифровка): (https?://[^\s<>()\[\]]+)", line)
        if match:
            url = canonical_file_link(match[2]) if canonical else match[2]
            line = f"[{match[1]}]({url})"
        rendered.append(line)
    return "\n\n".join(rendered) + "\n\n" if rendered else ""


def table(card, meta, *, assigned=None):
    assigned = assignees(card) if assigned is None else people(assigned)
    names = lambda values: ", ".join(p["name"] for p in values) or "Не назначены"
    status = ("Выполнено" if card.get("done") else "В архиве" if card.get("archived")
              else meta.get("stage") or "Не указан")
    if meta.get("control"):
        from task_control import describe
        status = describe(card, meta)
    columns = ["Задача", "Проект", "Исполнитель", "Контролирующие", "Срок", "Статус", "Результат"]
    assignee = names(assigned) if assigned else (meta.get("assignee_text") or "Не назначен")
    if not assigned and meta.get("assignee_text"):
        assignee += " · аккаунт не выбран"
    elif not assigned and card.get("assignedUsers"):
        assignee = "Групповое назначение — см. Deck"
    from display_dates import due
    values = [card.get("title"), meta.get("project"), assignee,
              names(meta["controllers"]), due(card.get("duedate")), status, meta.get("result")]
    return ("\n\n| " + " | ".join(columns) + " |\n| " + " | ".join(["---"] * len(columns))
            + " |\n| " + " | ".join(_cell(v) for v in values)
            + " |\n\nДля подтверждения результата достаточно одного контролирующего.\n\n"
            + _source_lines(meta["sources"]))


def _block(visible, meta):
    meta = {**meta, "table_hash": hashlib.sha256(visible.encode()).hexdigest()}
    encoded = base64.urlsafe_b64encode(json.dumps(meta, ensure_ascii=False, sort_keys=True).encode()).decode()
    if len(encoded) > 40_000:
        raise TaskFormatError("Поля и ссылки карточки слишком длинные. Сократите их перед сохранением.")
    return START + encoded + " -->" + visible + END


def render(description, card, meta, *, assigned=None):
    prefix, suffix, _ = parse(description)
    meta = validate(meta)
    if not suffix and "meeting-bot:task" not in (description or ""):
        prefix += "\n\n" if prefix else ""
    return prefix + _block(table(card, meta, assigned=assigned), meta) + suffix


def refresh_source_labels(description):
    """Update the rendered source links without changing the stored source identities."""
    prefix, suffix, meta = parse(description)
    if not meta or not meta["sources"]:
        return description
    updated = _source_lines(meta["sources"])
    start = description.index(" -->", len(prefix)) + len(" -->")
    visible = description[start:description.index(END, start)]
    if not visible.endswith(updated):
        old_formats = (_source_lines(meta["sources"], canonical=False), "\n\n".join(meta["sources"]) + "\n\n")
        for old in old_formats:
            if visible.endswith(old):
                return prefix + _block(visible[:-len(old)] + updated, meta) + suffix
    return description


def replace_body(current, new_body):
    """Editing prose must not erase roles, sources in the managed block or its format."""
    _, _, meta = parse(current)
    if meta is None:
        return new_body
    prefix, suffix, supplied = parse(new_body)
    if supplied is not None:
        if supplied != meta:
            raise TaskFormatError("Для смены контролирующих используйте выбор участников.")
        return new_body
    begin, end = current.index(START), current.index(END) + len(END)
    return new_body + ("\n\n" if new_body else "") + current[begin:end]
