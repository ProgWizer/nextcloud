"""Shared formatting for Telegram screens with a plain-text fallback."""

from html import escape

from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramBadRequest, TelegramNotFound
from aiogram.types import InputRichMessage, Message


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
