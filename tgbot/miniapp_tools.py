"""Render selected existing bot workflows in the private cabinet."""

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
import re
import secrets
import time
from urllib.parse import urlsplit

from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendDocument, SendMessage
from aiogram.types import BufferedInputFile, InlineKeyboardMarkup, Message, Update

import identity


# Each action is issued by the existing handler and can only be used from the
# page that showed it. New chat callbacks require an explicit review here.
TOOLS = {
    "tasks": "Задачи по доскам", "mytasks": "Мне выполнить", "control": "Мне проверить",
    "task": "Создать черновик задачи", "event": "Создать черновик встречи",
    "drafts": "Черновики", "materials": "Мои материалы", "agenda": "Повестка", "free": "Свободное время",
    "wiki": "Вопрос по Wiki", "history": "История проектов", "project": "Состояние проекта",
    "report": "Отчёт проектного офиса", "employee": "Отчёт по сотруднику",
    "conference": "Комнаты Talk", "reprocess": "Записи Nextcloud без расшифровки", "zoom": "Записи Zoom",
    "meetings": "Записи Телемоста",
}
CALLBACKS = {
    "p": {"list", "card", "projects", "board", "periods", "period", "statuses", "status", "role", "act", "range"},
    "d": {"back", "bp", "p", "b", "l", "c", "e", "cancel"},
    "r": {"list", "item", "body", "links", "boards", "board", "stack", "choices", "users", "user",
          "collectives", "collective", "calendars", "calendar", "publish", "reject",
          "edit", "dates", "date", "field", "save", "cancel", "cancelinput", "newboard", "newstack",
          "newcollective", "createwiki", "createdest", "usercustom"},
    "cal": {"show", "today", "free", "sources", "toggle", "all", "result", "settings", "input"},
    "h": {"list", "days", "boards", "wikis", "scope", "card"},
    "w": {"scopes", "scope"},
    "ps": {"boards", "board", "source", "refresh", "check", "wikis", "stacks", "stage", "preview"},
    "rep": {"office", "people", "person", "days", "scope", "boards", "directions", "direction", "list", "export",
            "dirboards", "dirboard", "dirclear"},
    "cf": {"rooms", "room", "boards", "project", "preview", "status", "runs", "stop", "files", "file"},
    "aw": {"list", "boards", "project", "status", "stop"},
    "o": {"confirm", "cancel"},
    "zr": {"status", "cancel"},
    "tc": {"draft", "deck", "save", "cancel", "set", "page"},
    "m": {"history", "open", "raw", "view", "sources", "received", "retry"},
    "v": {"clean", "view", "run", "history", "saved", "reuse", "cancel", "edit"},
    "tm": {"list", "recent", "assign", "set_project", "inbox", "status", "stop"},
    "a": {"start", "check", "confirm", "disconnect", "revoke", "unlink", "release", "status", "account"},
}
TTL = 600
ARG_TOOLS = {"agenda", "free", "history", "report", "employee", "wiki", "zoom"}
TEXT_DRAFTS = {"task", "event"}
running_in_cabinet = ContextVar("running_in_cabinet", default=False)
cabinet_submission = ContextVar("cabinet_submission", default=None)
cabinet_input = ContextVar("cabinet_input", default=None)


def supports_callback(data):
    prefix, _, tail = (data or "").partition(":")
    if prefix == "repair":
        return bool(re.fullmatch(r"[A-Za-z0-9_-]{7}", tail))
    return tail.split(":", 1)[0] in CALLBACKS.get(prefix, ())


def private_link(url, server):
    try:
        link, origin = urlsplit(url), urlsplit(server)
        return (link.scheme in {"https", "http"} and not link.username and not link.password
                and bool(link.netloc) and (link.scheme, link.netloc) == (origin.scheme, origin.netloc))
    except ValueError:
        return False


class CabinetSession(BaseSession):
    def __init__(self, user, server, account=False):
        super().__init__()
        self.user = user
        self.server = server
        self.account = account
        self.messages = []
        self.actions = {}
        self.document = None
        self.input_key = None
        self.input_limit = 12_000

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        raise RuntimeError("Cabinet downloads must come from local handlers")
        yield  # BaseSession requires an async iterator.

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, AnswerCallbackQuery):
            if method.text:
                self.messages.append({"text": method.text, "buttons": []})
            return True
        if not isinstance(method, (SendMessage, EditMessageText, SendDocument)) or method.chat_id != self.user:
            raise RuntimeError("This bot operation is unavailable in the cabinet")
        if isinstance(method, SendDocument):
            document = method.document
            if not isinstance(document, BufferedInputFile) or len(document.data) > 45 * 1024 * 1024:
                raise RuntimeError("Cabinet downloads must be generated locally")
            self.document = document
            return self.message(bot, method.caption or "")
        keyboard = []
        if isinstance(method.reply_markup, InlineKeyboardMarkup):
            for row in method.reply_markup.inline_keyboard:
                buttons = []
                for button in row:
                    if (supports_callback(button.callback_data)
                            and button.callback_data.startswith("a:") == self.account):
                        key = secrets.token_hex(16)
                        self.actions[key] = button.callback_data
                        buttons.append({"label": button.text, "key": key,
                                        "file": button.callback_data.startswith("rep:export:")})
                    elif button.url and private_link(button.url, self.server):
                        buttons.append({"label": button.text, "url": button.url})
                if buttons:
                    keyboard.append(buttons)
        self.messages.append({"text": method.text, "buttons": keyboard})
        return self.message(bot, method.text)

    def message(self, bot, text, from_bot=True):
        return Message.model_validate({
            "message_id": secrets.randbelow(2**31 - 1) + 1,
            "date": datetime.now(timezone.utc),
            "chat": {"id": self.user, "type": "private"},
            "from": {"id": bot.id if from_bot else self.user, "is_bot": from_bot, "first_name": "Кабинет"},
            "text": text,
        }, context={"bot": bot})


@dataclass
class Page:
    binding: dict | None
    chat_revision: int
    expires: float
    actions: dict
    report: dict | None
    input_state: dict
    input_key: str | None


class CabinetTools:
    def __init__(self, token, dispatcher, telemost_enabled, zoom_enabled):
        self.token = token
        self.dispatcher = dispatcher
        self.telemost_enabled = telemost_enabled
        self.zoom_enabled = zoom_enabled
        self.pages = {}

    async def run(self, user, data, *, account=False):
        import calendar_ui
        import material_check_ui
        import personal_task_ui
        import project_reports
        import report_ui
        import review_ui

        binding = identity.binding(user)
        if not binding and not account:
            raise ValueError("Подключите личный Nextcloud.")
        session = CabinetSession(user, identity.server_url() if account else binding["server"], account)
        bot = Bot(self.token, session=session)
        page_key = (user, account)
        async with self.dispatcher.owner_locks.setdefault(user, asyncio.Lock()):
            if binding != identity.binding(user):
                raise ValueError("Личный аккаунт изменился. Откройте раздел заново.")
            for owner, page in tuple(self.pages.items()):
                if page.expires <= time.monotonic():
                    self.pages.pop(owner, None)
            current = self.pages.get(page_key)
            revision = self.dispatcher.owner_revisions.get(user, 0)
            if current and (current.binding != binding or current.chat_revision != revision):
                current = None
            submission = None
            input_state = {}
            input_text = None
            if set(data) in ({"tool", "args"}, {"tool", "args", "submission"}):
                command, args = data["tool"], data["args"]
                options = {"account"} if account else TOOLS
                if not isinstance(command, str) or command not in options or not isinstance(args, str) or "\0" in args:
                    raise ValueError("Выберите раздел кабинета.")
                if command == "zoom" and not self.zoom_enabled:
                    raise ValueError("Запись Zoom сейчас недоступна.")
                if command == "meetings" and not self.telemost_enabled:
                    raise ValueError("Запись Телемоста сейчас недоступна.")
                if command in TEXT_DRAFTS:
                    key = data.get("submission")
                    if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{32}", key) or not 0 < len(args.strip()) <= 12_000:
                        raise ValueError("Введите текст черновика длиной до 12 000 символов.")
                    submission = f"cabinet:{command}:{key}"
                elif "submission" in data or len(args) > 2000 or args and command not in ARG_TOOLS:
                    raise ValueError("Выберите раздел кабинета.")
                message = session.message(bot, ("/" + command + " " + args).rstrip(), from_bot=False)
                update = {"message": message}
            elif set(data) == {"key"} and isinstance(data["key"], str) and re.fullmatch(r"[0-9a-f]{32}", data["key"]):
                callback = current.actions.get(data["key"]) if current else None
                if not callback:
                    raise ValueError("Страница устарела. Откройте раздел заново.")
                if callback.startswith("rep:export:") and current.report:
                    await report_ui.export(session.message(bot, ""), current.report, callback.split(":")[2])
                    return session
                if callback.startswith(("r:save:", "r:cancel:", "r:cancelinput:", "r:createdest:", "r:createwiki:", "d:cancel:")):
                    input_state = current.input_state
                update = {"callback_query": {
                    "id": secrets.token_hex(12), "from": session.message(bot, "", from_bot=False).from_user,
                    "message": session.message(bot, ""), "chat_instance": "cabinet", "data": callback,
                }}
            elif (set(data) == {"key", "text"} and current and current.input_key
                    and data["key"] == current.input_key and isinstance(data["text"], str)
                    and 0 < len(data["text"].strip()) <= (100_000 if "review" in current.input_state else 12_000)
                    and "\0" not in data["text"]
                    and not data["text"].lstrip().startswith("/")):
                input_state = current.input_state
                input_text = data["text"]
            else:
                raise ValueError("Выберите действие кабинета.")
            self.pages.pop(page_key, None)
            # Local updates must never enter Telegram's durable receipt/replay path.
            marker = running_in_cabinet.set(True)
            submission_marker = cabinet_submission.set(submission)
            input_marker = cabinet_input.set(input_state if not account else None)
            try:
                if input_text is not None:
                    message = session.message(bot, input_text, from_bot=False)
                    if "personal" in input_state:
                        await personal_task_ui.consume_text(message)
                    elif "calendar" in input_state:
                        await calendar_ui.consume_text(message)
                    elif "review" in input_state:
                        await material_check_ui.receive_text(message, "cabinet:review:" + current.input_key)
                    elif input_state.get("mode") == "direction":
                        await report_ui.consume_text(message)
                    else:
                        await review_ui.edited_text_handler(message)
                else:
                    event = Update.model_validate({"update_id": 0, **update}, context={"bot": bot})
                    await Dispatcher.feed_update(self.dispatcher, bot, event)
            finally:
                cabinet_input.reset(input_marker)
                cabinet_submission.reset(submission_marker)
                running_in_cabinet.reset(marker)
            report = project_reports.view() if any(
                action.startswith("rep:export:") for action in session.actions.values()) else None
            saved_binding = identity.binding(user) if account else binding
            edit = input_state.get("edit")
            session.input_key = (secrets.token_hex(16) if {"deck", "personal", "calendar", "mode", "review"} & input_state.keys()
                                 or (edit and not edit.get("confirmation_token")) else None)
            session.input_limit = 100_000 if "review" in input_state else 12_000
            self.pages[page_key] = Page(saved_binding, revision, time.monotonic() + TTL,
                                        session.actions, report, input_state, session.input_key)
        return session
