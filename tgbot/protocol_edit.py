"""Edit a meeting summary or replace one fragment of a transcript."""
import io
from html import escape
from pathlib import PurePath
import re

from aiogram.types import BufferedInputFile, CopyTextButton, ForceReply, InlineKeyboardButton

import local_protocol
import material_checks as checks
import workflow_store as store

PREFIX = "protocol-edit:"
SUMMARY_MODE = "protocol-replace:"
PAGE_SIZE = 8
FRAGMENT_LIMIT = 240
MAX_BYTES = 400_000


async def open_summary(query, item):
    import material_ui as ui

    text = item["protocol_text"]
    user = query.from_user.id
    ui.reset_input(user)
    version = local_protocol.version(text)
    store.set_input_mode(user, f'{SUMMARY_MODE}{item["id"]}:{version}')
    if len(text.encode("utf-16-le")) <= 7800:
        await query.message.answer("Скопируйте текущий текст, исправьте нужное и пришлите его целиком. "
                                   "Отмена — /cancel.")
        keyboard = (ui.markup([[InlineKeyboardButton(text="Скопировать текст",
                     copy_text=CopyTextButton(text=text))]]) if len(text.encode("utf-16-le")) <= 512 else None)
        await query.message.answer(f"<pre>{escape(text)}</pre>", parse_mode="HTML", reply_markup=keyboard)
    else:
        await query.message.answer_document(BufferedInputFile(text.encode(), filename="Суммаризация.md"),
                                            caption="Откройте файл, внесите правки и пришлите его обратно.")
    await query.message.answer("Пришлите исправленный текст или файл .md / .txt.",
                               reply_markup=ForceReply(selective=True))


async def save_summary(message, user, ident, version, updated):
    if not updated or len(updated.encode("utf-8")) > MAX_BYTES:
        await message.answer("Пришлите непустой текст суммаризации размером до 400 КБ.")
        return
    result = local_protocol.save_edit(user, ident, version, updated)
    store.set_input_mode(user, None)
    if result != "saved":
        await message.answer("Текст уже изменился или недоступен. Откройте суммаризацию заново.")
        return
    import protocol_storage
    import material_ui

    synced = await protocol_storage.sync_one(ident, user)
    await message.answer("Суммаризация обновлена в Nextcloud." if synced else
                         "Суммаризация обновлена. Файл Nextcloud синхронизируется автоматически.")
    await material_ui.send_material(message, ident, user)


async def receive_document(message, bot):
    user = message.from_user.id
    if message.chat.type != "private" or message.chat.id != user:
        return False
    mode = store.get_input_mode(user) or ""
    if not mode.startswith(SUMMARY_MODE):
        return False
    document = message.document
    if PurePath(document.file_name or "").suffix.lower() not in {".md", ".txt"}:
        return False
    if not document.file_size or document.file_size > MAX_BYTES:
        await message.answer("Пришлите файл .md или .txt размером до 400 КБ.")
        return True
    try:
        destination = io.BytesIO()
        await bot.download(document, destination=destination)
        raw = destination.getvalue()
        if len(raw) > MAX_BYTES:
            raise ValueError("Document is too large")
        updated = raw.decode("utf-8-sig").strip()
    except (ValueError, OSError):
        await message.answer("Не удалось прочитать файл. Пришлите .md или .txt в кодировке UTF-8.")
        return True
    _, ident, version = mode.split(":")
    await save_summary(message, user, ident, version, updated)
    return True


def fragments(text):
    for paragraph in re.finditer(r"[^\n]+(?:\n(?!\n)[^\n]+)*", text):
        start, end = paragraph.span()
        while end - start > FRAGMENT_LIMIT:
            split = text.rfind(" ", start + FRAGMENT_LIMIT // 2, start + FRAGMENT_LIMIT + 1)
            split = split if split != -1 else start + FRAGMENT_LIMIT
            yield start, split
            start = split + int(text[split] == " ")
        if start < end:
            yield start, end


def editable_text(item, transcript):
    if transcript:
        return checks.body_of_copy(item["checked_text"]) if checks.eligible(item) else ""
    return item["protocol_text"]


def picker(item, page, *, transcript=False):
    import material_ui as ui

    text = editable_text(item, transcript)
    ranges = list(fragments(text))
    version = local_protocol.version(text)[:12]
    ident = item["id"]
    edit = 'edit-transcript' if transcript else 'edit-summary'
    part = 'transcript-part' if transcript else 'summary-part'
    page = max(0, min(page, (len(ranges) - 1) // PAGE_SIZE))
    rows = []
    for number, (start, end) in enumerate(ranges[page * PAGE_SIZE:(page + 1) * PAGE_SIZE], page * PAGE_SIZE):
        title = " ".join(text[start:end].strip("# ").split())
        rows.append([ui.button(f"{number + 1}. {title}", f"m:{part}:{ident}:{number}:{version}")])
    nav = []
    if page:
        nav.append(ui.button("Назад", f"m:{edit}:{ident}:{page - 1}"))
    if (page + 1) * PAGE_SIZE < len(ranges):
        nav.append(ui.button("Далее", f"m:{edit}:{ident}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([ui.button("Другие действия", f"m:details:{ident}")])
    return ui.markup(rows)


async def choose(query, item, index, expected_version, *, transcript=False):
    import material_ui as ui

    text = editable_text(item, transcript)
    version = local_protocol.version(text)
    ranges = list(fragments(text))
    if not version.startswith(expected_version) or len(expected_version) != 12 or not 0 <= index < len(ranges):
        await ui.present(query, "Версия изменилась. Выберите фрагмент заново.", picker(item, 0, transcript=transcript))
        return
    user = query.from_user.id
    ui.reset_input(user)
    mode = f'{PREFIX}{item["id"]}:{version}:{index}'
    store.set_input_mode(user, mode + (":transcript" if transcript else ""))
    start, end = ranges[index]
    original = text[start:end]
    edit = 'edit-transcript' if transcript else 'edit-summary'
    keyboard = ui.markup([
        [InlineKeyboardButton(text="Скопировать фрагмент", copy_text=CopyTextButton(text=original))],
        [ui.button("Выбрать другой фрагмент", f'm:{edit}:{item["id"]}:{index // PAGE_SIZE}')],
    ])
    await query.message.answer("Скопируйте этот фрагмент, измените его и отправьте сюда. "
                               "Остальной текст сохранится. Отмена — /cancel.\n\n" + original,
                               reply_markup=keyboard, parse_mode=None)


async def receive(message, text):
    user = message.from_user.id
    if message.chat.type != "private" or message.chat.id != user:
        return False
    mode = store.get_input_mode(user) or ""
    if mode.startswith(SUMMARY_MODE):
        _, ident, version = mode.split(":")
        await save_summary(message, user, ident, version, text.strip())
        return True
    if not mode.startswith(PREFIX):
        return False
    parts = mode.split(":")
    if len(parts) not in {4, 5}:
        store.set_input_mode(user, None)
        await message.answer("Откройте суммаризацию заново и выберите фрагмент для правки.")
        return True
    _, ident, version, index = parts[:4]
    transcript = len(parts) == 5 and parts[4] == "transcript"
    item = store.get_material(ident, user)
    original = editable_text(item, transcript) if item else ""
    if not original or local_protocol.version(original) != version:
        store.set_input_mode(user, None)
        await message.answer("Текст изменился. Откройте суммаризацию и выберите фрагмент заново.")
        return True
    start, end = list(fragments(original))[int(index)]
    replacement = text.strip()
    if not replacement:
        await message.answer("Пришлите новый текст выбранного фрагмента или отмените правку через /cancel.")
        return True
    updated = original[:start] + replacement + original[end:]
    if transcript:
        if len(updated) > checks.MAX_TEXT:
            await message.answer("Обновлённая расшифровка слишком длинная. Сократите фрагмент.")
            return True
        job = checks.prepare(ident, user, updated, base_version=store.material_version(item))
        if not job or not checks.enqueue(job["id"], user, message.chat.id):
            store.set_input_mode(user, None)
            await message.answer("Версия изменилась. Откройте расшифровку и повторите правку.")
            return True
        store.set_input_mode(user, None)
        await message.answer("Фрагмент заменён. Проверяю исправленный текст на сервере. "
                             "После проверки можно создать суммаризацию.")
        return True
    if len(updated.encode("utf-8")) > MAX_BYTES:
        await message.answer("Обновлённый протокол слишком длинный. Сократите фрагмент.")
        return True
    result = local_protocol.save_edit(user, ident, version, updated)
    store.set_input_mode(user, None)
    if result != "saved":
        await message.answer("Версия изменилась или недоступна. Откройте суммаризацию заново.")
        return True
    import protocol_storage
    import material_ui

    synced = await protocol_storage.sync_one(ident, user)
    await message.answer("Фрагмент обновлён и сохранён в Nextcloud." if synced else
                         "Фрагмент обновлён. Файл Nextcloud синхронизируется автоматически.")
    await material_ui.send_material(message, ident, user)
    return True
