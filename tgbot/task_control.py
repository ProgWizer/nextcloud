"""Explicit submission and one-controller acceptance of a specific task version."""
import hashlib
import json
import re
from datetime import datetime, timezone

from nextcloud_objects import deck_due_date
import task_schema

LABELS = {
    "work": "К выполнению", "review": "Ожидает проверки", "accepted": "Принято контролирующим",
    "rejected": "Возвращено на доработку", "completed": "Завершено без контроля",
    "done": "Выполнено в Deck", "changed": "Изменено после передачи — сдайте повторно",
    "archived": "В архиве", "unknown": "Поля контроля требуют проверки",
}


def validate_control(value):
    if value is None:
        return None
    fields = {"state", "revision", "content_hash", "submitted_by", "submitted_at",
              "decided_by", "decided_at", "comment"}
    if not isinstance(value, dict) or set(value) != fields:
        raise task_schema.TaskFormatError("Формат контроля не поддерживается. Данные карточки сохранены.")
    if value["state"] not in {"review", "accepted", "rejected", "completed"}:
        raise task_schema.TaskFormatError("Неизвестное состояние контроля.")
    if type(value["revision"]) is not int or value["revision"] < 1:
        raise task_schema.TaskFormatError("Не удалось прочитать версию контроля.")
    if not isinstance(value["content_hash"], str) or not re.fullmatch("[0-9a-f]{64}", value["content_hash"]):
        raise task_schema.TaskFormatError("Не удалось проверить версию результата.")
    for field in ("submitted_by", "decided_by", "comment"):
        limit = 2000 if field == "comment" else 255
        if not isinstance(value[field], str) or len(value[field]) > limit:
            raise task_schema.TaskFormatError("Не удалось прочитать результат контроля.")
    if not value["submitted_by"]:
        raise task_schema.TaskFormatError("Не указан автор передачи результата.")
    for field in ("submitted_at", "decided_at"):
        raw = value[field]
        if field == "decided_at" and value["state"] == "review" and raw == "":
            continue
        try:
            stamp = datetime.fromisoformat(raw)
            if stamp.tzinfo is None:
                raise ValueError()
        except (ValueError, TypeError):
            raise task_schema.TaskFormatError("Не удалось прочитать дату контроля.") from None
    if value["state"] != "review" and not value["decided_by"]:
        raise task_schema.TaskFormatError("Не указан автор решения.")
    return dict(value)


def content_hash(card, meta, *, legacy=False):
    """Ignore generated table/timestamps, retain the task and all semantic roles."""
    prefix, suffix, _ = task_schema.parse(card.get("description"))
    due = card.get("duedate")
    if not legacy:
        try:
            due = deck_due_date(due)
        except (TypeError, ValueError):
            pass
    value = {
        "id": card.get("id"), "title": card.get("title"), "text": prefix.strip() + "\n" + suffix.strip(),
        "due": due, "stack": card.get("stackId"), "result": meta.get("result", ""),
        "assignees": sorted(p["uid"] for p in task_schema.assignees(card)),
        "controllers": sorted(p["uid"] for p in meta["controllers"]),
        "sources": meta.get("sources", []),
    }
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def rebase_legacy_content_hash(card, meta):
    """Upgrade a matching old hash before an edit can reformat the Deck date."""
    control = meta.get("control")
    if control and control["content_hash"] == content_hash(card, meta, legacy=True):
        meta["control"] = {**control, "content_hash": content_hash(card, meta)}


def state(card, meta=None):
    if card.get("archived"):
        return "archived"
    if meta is None:
        _, _, meta = task_schema.parse(card.get("description"))
    control = (meta or {}).get("control")
    if not control:
        return "done" if card.get("done") else "work"
    if (control["content_hash"] != content_hash(card, meta)
            and control["content_hash"] != content_hash(card, meta, legacy=True)):
        return "changed"
    if control["state"] in {"accepted", "completed"}:
        return control["state"] if card.get("done") else "changed"
    if card.get("done"):
        return "done"
    return control["state"]


def actions(card, uid, meta=None):
    if meta is None:
        _, _, meta = task_schema.parse(card.get("description"))
    meta = meta or task_schema.metadata()
    current = state(card, meta)
    if current == "archived" or card.get("deletedAt"):
        return []
    executor = uid in {p["uid"] for p in task_schema.assignees(card)}
    controller = uid in {p["uid"] for p in meta["controllers"]}
    result = []
    if executor and current in {"work", "rejected", "changed"}:
        result.append("submit" if meta["controllers"] else "complete")
    if controller and current == "review":
        result += ["approve", "reject"]
    return result


def transition(card, uid, action, *, comment="", now=None):
    _, _, meta = task_schema.parse(card.get("description"))
    meta = meta or task_schema.metadata()
    if action not in actions(card, uid, meta):
        raise ValueError("Роль или состояние задачи изменились. Откройте её заново.")
    now = now or datetime.now(timezone.utc).isoformat(timespec="seconds")
    old = meta.get("control") or {}
    if action in {"submit", "complete"}:
        if not meta.get("result", "").strip():
            raise ValueError("Сначала заполните поле «Результат» в карточке.")
        control = {"state": "review" if action == "submit" else "completed",
                   "revision": int(old.get("revision", 0)) + 1,
                   "content_hash": content_hash(card, meta), "submitted_by": uid,
                   "submitted_at": now, "decided_by": "" if action == "submit" else uid,
                   "decided_at": "" if action == "submit" else now, "comment": ""}
    else:
        comment = str(comment).strip()
        if action == "reject" and not 1 <= len(comment) <= 2000:
            raise ValueError("Укажите причину возврата: от 1 до 2000 символов.")
        control = {**old, "state": "accepted" if action == "approve" else "rejected",
                   "decided_by": uid, "decided_at": now, "comment": comment}
    meta["control"] = validate_control(control)
    return meta, {"done": now if action in {"approve", "complete"} else None}


def describe(card, meta=None):
    from display_dates import instant
    if meta is None:
        _, _, meta = task_schema.parse(card.get("description"))
    current = state(card, meta)
    control = (meta or {}).get("control") or {}
    lines = [LABELS[current]]
    if control.get("submitted_by"):
        lines.append(f'Передал: {control["submitted_by"]} · {instant(control["submitted_at"])}')
    if control.get("decided_by"):
        lines.append(f'Решение: {control["decided_by"]} · {instant(control["decided_at"])}')
    if control.get("comment"):
        lines.append("Комментарий: " + control["comment"])
    return "\n".join(lines)
