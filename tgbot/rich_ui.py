"""Shared formatting for Telegram screens with a plain-text fallback."""

from html import escape
import re
from urllib.parse import urlsplit

from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.default import Default
from aiogram.exceptions import TelegramBadRequest, TelegramNotFound
from aiogram.methods import EditMessageCaption, EditMessageText, SendDocument, SendMessage, SendRichMessage
from aiogram.types import ForceReply, InputRichMessage, Message


def heading(text, level=2):
    return f"<h{level}>{escape(text)}</h{level}>"


def paragraph(text):
    return "<p>" + "<br>".join(escape(line) for line in text.splitlines()) + "</p>"


def table(rows, headers=()):
    def cells(values, tag):
        return "<tr>" + "".join(f"<{tag}>{escape(str(value))}</{tag}>" for value in values) + "</tr>"

    return "<table>" + (cells(headers, "th") if headers else "") + "".join(cells(row, "td") for row in rows) + "</table>"


def screen(text):
    title, _, body = text.partition("\n")
    return heading(title) + "".join(paragraph(block) for block in body.strip().split("\n\n") if block)


def detail(text):
    title, _, body = text.partition("\n")
    blocks = [heading(title)]
    fields = []

    def flush_fields():
        if fields:
            blocks.append(table(fields))
            fields.clear()

    for line in body.splitlines():
        label, sep, value = line.partition(": ")
        if sep and 0 < len(label) <= 24 and label[0].isupper() and 0 < len(value) <= 150:
            fields.append((label, value))
        else:
            flush_fields()
            if line:
                blocks.append(paragraph(line))
    flush_fields()
    return "".join(blocks)


_TIMECODE = r"\d{2,}:\d{2}:\d{2}"
_SEGMENT = re.compile(rf"^- \*\*({_TIMECODE})(?:[.,]\d+)?[–—-]({_TIMECODE})(?:[.,]\d+)?\*\*\s+(.*)$")
_INLINE = re.compile(r"\*\*([^*\n]+)\*\*|(?<!\w)_([^_\n]+)_(?!\w)")
_LINK = re.compile(r"\[((?:\\.|[^\]\\\n])+)\]\((https?://[^\s<>()]+)\)")


def reading(title, subtitle, content, *, note="", links=False):
    """Render the small Markdown subset produced by the meeting pipeline."""
    def emphasis(value):
        parts, start = [], 0
        for match in _INLINE.finditer(value):
            parts.append(escape(value[start:match.start()]))
            tag = "b" if match[1] else "i"
            parts.append(f"<{tag}>{escape(match[1] or match[2])}</{tag}>")
            start = match.end()
        return "".join(parts) + escape(value[start:])

    def inline(value):
        if not links:
            return emphasis(value)
        parts, start = [], 0
        for match in _LINK.finditer(value):
            url = match[2]
            try:
                parsed = urlsplit(url)
                valid = bool(parsed.hostname and not parsed.username and not parsed.password)
            except ValueError:
                valid = False
            if not valid:
                continue
            label = re.sub(r"\\([\\\[\]<>*_])", r"\1", match[1])
            parts.extend((emphasis(value[start:match.start()]),
                          f'<a href="{escape(url, quote=True)}">{escape(label)}</a>'))
            start = match.end()
        return "".join(parts) + emphasis(value[start:])

    blocks = ([heading(title)] if title else []) + ([paragraph(subtitle)] if subtitle else [])
    pending = []
    kind = None

    def flush():
        if kind == "timeline":
            blocks.append(table(pending, ("Таймкод", "Текст")))
        elif kind == "list":
            blocks.append("<ul>" + "".join(f"<li>{inline(value)}</li>" for value in pending) + "</ul>")
        elif kind == "quote":
            blocks.append("<blockquote>" + "<br>".join(inline(value) for value in pending) + "</blockquote>")
        elif kind == "paragraph":
            blocks.append("<p>" + "<br>".join(inline(value) for value in pending) + "</p>")
        pending.clear()

    for line in content.splitlines():
        clean = line.strip()
        match = re.fullmatch(r"(#{1,6})\s+(.+)", clean)
        if not clean or clean == "---" or match:
            flush()
            kind = None
            if match:
                blocks.append(heading(match[2], 3 if len(match[1]) < 3 else 4))
            continue
        segment = _SEGMENT.fullmatch(clean)
        if segment:
            current, value = "timeline", (f"{segment[1]}–{segment[2]}", segment[3])
        elif clean.startswith(("- Основание: ", "- Цитата: ")):
            current, value = "quote", clean[2:]
        elif clean.startswith(("- ", "* ")):
            current, value = "list", clean[2:]
        elif clean.startswith("> "):
            current, value = "quote", clean[2:]
        else:
            current, value = "paragraph", clean
        if current != kind:
            flush()
            kind = current
        pending.append(value)
    flush()
    if note:
        blocks.append(paragraph(note))
    return "".join(blocks)


def _supported(message):
    return (isinstance(message, Message) and message.chat.type == "private"
            and message.bot is not None and isinstance(message.bot.session, AiohttpSession))


async def send(message, text, keyboard=None, *, html=None):
    if _supported(message):
        try:
            return await message.bot.send_rich_message(
                chat_id=message.chat.id,
                message_thread_id=message.message_thread_id if message.is_topic_message else None,
                rich_message=InputRichMessage(html=html or screen(text)), reply_markup=keyboard)
        except (TelegramBadRequest, TelegramNotFound):
            pass
    return await message.answer(text, reply_markup=keyboard, parse_mode=None)


async def edit(message, keyboard, html):
    if not _supported(message):
        return False
    try:
        await message.edit_text(rich_message=InputRichMessage(html=html), reply_markup=keyboard, parse_mode=None)
        return True
    except TelegramBadRequest as exc:
        return "message is not modified" in str(exc).casefold()
    except TelegramNotFound:
        return False


def _uses_plain_mode(bot, mode, entities):
    if isinstance(mode, Default):
        mode = getattr(bot.default, mode.name, None)
    return not mode and not entities


def _native_html(text):
    first, newline, body = text.partition("\n")
    lead = escape(first)
    if 0 < len(first) <= 80:
        lead = f"<b>{lead}</b>"
    return lead + newline + escape(body)


def _automatic_layout(text):
    first, newline, _ = text.partition("\n")
    if newline and 0 < len(first) <= 80:
        return detail(text)
    if len(text) <= 80 and not newline:
        return f"<p><b>{escape(text)}</b></p>"
    return paragraph(text)


async def format_outgoing(make_request, bot, method):
    """Apply presentation to plain bot messages at the Telegram boundary."""
    chat_id = getattr(method, "chat_id", None)
    if type(chat_id) is not int or chat_id <= 0:
        return await make_request(bot, method)
    caption_method = isinstance(method, (SendDocument, EditMessageCaption))
    if not (caption_method or isinstance(method, (SendMessage, EditMessageText))):
        return await make_request(bot, method)
    field = "caption" if caption_method else "text"
    text = getattr(method, field)
    entities = getattr(method, "caption_entities" if caption_method else "entities", None)
    if not text or not text.strip() or not _uses_plain_mode(bot, method.parse_mode, entities):
        return await make_request(bot, method)

    native = method.model_copy(update={field: _native_html(text), "parse_mode": "HTML"})
    # ForceReply and legacy reply parameters depend on native message fields.
    native_only = (caption_method or isinstance(method.reply_markup, ForceReply)
                   or any(getattr(method, name, None) is not None and not isinstance(getattr(method, name, None), Default)
                          for name in ("link_preview_options", "disable_web_page_preview", "reply_to_message_id",
                                       "allow_sending_without_reply", "receiver_user_id", "callback_query_id")))
    if not native_only:
        rich = InputRichMessage(html=_automatic_layout(text))
        if isinstance(method, SendMessage):
            shared = set(SendRichMessage.model_fields).intersection(type(method).model_fields)
            formatted = SendRichMessage(**{name: getattr(method, name) for name in shared}, rich_message=rich)
        else:
            formatted = method.model_copy(update={"text": None, "parse_mode": None, "rich_message": rich})
        try:
            return await make_request(bot, formatted)
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).casefold():
                raise
        except TelegramNotFound:
            pass
    try:
        return await make_request(bot, native)
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).casefold():
            raise
        return await make_request(bot, method)
