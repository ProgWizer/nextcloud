"""Telegram intake and local Russian-language meeting transcription."""

import asyncio
import gc
import hashlib
import logging
import mimetypes
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import aiohttp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.filters import Command, CommandStart
from aiogram.types import BotCommand, CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message
from faster_whisper import WhisperModel
from moderation import ModerationResult, fetch_policy, moderate_transcript, render_processed_copy, mask_obvious_secrets
from openai_pipeline import create_meeting_draft, render_draft_markdown
from review_ui import router as review_router, send_review_intro
from workflow_store import (
    initialize as initialize_review_store, save_api_approval, consume_api_approval, save_draft,
)

router = Router(name="main")
SUPPORTED_EXTENSIONS = {
    ".aac", ".flac", ".m4a", ".m4v", ".mkv", ".mov", ".mp3", ".mp4",
    ".oga", ".ogg", ".opus", ".wav", ".webm", ".wma", ".3gp",
}
model: WhisperModel | None = None
model_lock = asyncio.Lock()
job_lock = asyncio.Lock()
MAX_TEXT_REQUEST_CHARS = 4_000
MAX_MEDIA_BYTES = 512 * 1024 * 1024


def allowed_user_ids() -> set[int]:
    raw = os.getenv("ALLOWED_TELEGRAM_USER_IDS", "")
    ids: set[int] = set()
    for value in raw.split(","):
        value = value.strip()
        if value:
            try:
                ids.add(int(value))
            except ValueError:
                logging.warning("Ignoring invalid Telegram user ID in configuration")
    return ids


def is_allowed(message: Message) -> bool:
    return bool(message.from_user and message.from_user.id in allowed_user_ids())


def get_attachment(message: Message) -> tuple[str, str, int | None] | None:
    if message.document:
        item = message.document
        filename = item.file_name or "meeting-recording"
    elif message.audio:
        item = message.audio
        filename = item.file_name or "meeting-recording.mp3"
    elif message.voice:
        item = message.voice
        filename = "voice-message.ogg"
    elif message.video:
        item = message.video
        filename = item.file_name or "meeting-recording.mp4"
    elif message.video_note:
        item = message.video_note
        filename = "video-note.mp4"
    else:
        return None

    safe_name = Path(filename.replace("\\", "/")).name
    suffix = Path(safe_name).suffix.lower()
    if not suffix and message.voice:
        suffix = ".ogg"
        safe_name += suffix
    if suffix not in SUPPORTED_EXTENSIONS:
        return None
    return item.file_id, safe_name, item.file_size


async def get_model() -> WhisperModel:
    global model
    if model is None:
        async with model_lock:
            if model is None:
                model_name = os.getenv("WHISPER_MODEL", "large-v3")
                model_dir = os.getenv("WHISPER_MODEL_DIR", "/models")
                cpu_threads = int(os.getenv("WHISPER_CPU_THREADS", "4"))
                logging.info("Loading local Whisper model %s (CPU int8)", model_name)
                model = await asyncio.to_thread(
                    WhisperModel,
                    model_name,
                    device="cpu",
                    compute_type="int8",
                    download_root=model_dir,
                    cpu_threads=cpu_threads,
                    num_workers=1,
                )
                logging.info("Whisper model is ready")
    return model


async def unload_model() -> None:
    """Free Whisper's RAM before loading the local moderation model."""
    global model
    async with model_lock:
        previous = model
        model = None
        if previous is not None:
            del previous
            await asyncio.to_thread(gc.collect)
            logging.info("Whisper model released before local moderation")


def timestamp(seconds: float) -> str:
    milliseconds = max(0, round(seconds * 1000))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds_part, milliseconds_part = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds_part:02d}.{milliseconds_part:03d}"


def transcribe_file(model_instance: WhisperModel, source: Path):
    segments, info = model_instance.transcribe(
        str(source),
        language="ru",
        beam_size=int(os.getenv("WHISPER_BEAM_SIZE", "5")),
        vad_filter=True,
        condition_on_previous_text=True,
    )
    return list(segments), info


def safe_stem(filename: str) -> str:
    stem = Path(filename).stem
    stem = re.sub(r"[^\w.-]+", "_", stem, flags=re.UNICODE).strip("._")
    return (stem or "meeting")[:80]


def write_transcript(filename: str, segments: list, language_probability: float, destination: Path) -> None:
    lines = [
        f"# Расшифровка: {filename}",
        "",
        f"- Дата обработки: {datetime.now(timezone.utc).astimezone().strftime('%Y-%m-%d %H:%M:%S %z')}",
        "- Язык распознавания: русский (задан принудительно)",
        f"- Уверенность определения языка: {language_probability:.0%}",
        f"- Модель: `faster-whisper {os.getenv('WHISPER_MODEL', 'large-v3')}`, CPU `int8`",
        "",
        "## Текст с таймкодами",
        "",
    ]
    content_found = False
    for segment in segments:
        text = segment.text.strip()
        if text:
            content_found = True
            lines.append(f"- **{timestamp(segment.start)}–{timestamp(segment.end)}** {text}")
    if not content_found:
        lines.append("_Речь не обнаружена._")
    destination.write_text("\n".join(lines) + "\n", encoding="utf-8")


async def upload_to_nextcloud(source: Path, folder: str, *, remote_name: str | None = None) -> None:
    base_url = os.getenv("NEXTCLOUD_BASE_URL", "").rstrip("/")
    username = os.getenv("NEXTCLOUD_USER", "").strip()
    password = os.getenv("NEXTCLOUD_PASSWORD", "")
    if not base_url or not username or not password:
        raise RuntimeError("Nextcloud upload is not configured")

    safe_user = quote(username, safe="")
    safe_folder = quote(folder.strip("/"), safe="/")
    safe_filename = quote(remote_name or source.name, safe="")
    folder_url = f"{base_url}/remote.php/dav/files/{safe_user}/{safe_folder}"
    file_url = f"{folder_url}/{safe_filename}"
    timeout = aiohttp.ClientTimeout(total=1800, connect=20)
    auth_header = aiohttp.encode_basic_auth(username, password)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.request("MKCOL", folder_url, headers={"Authorization": auth_header}) as response:
            if response.status not in {201, 405}:
                raise RuntimeError(f"Nextcloud folder creation failed with HTTP {response.status}")
        content_type = mimetypes.guess_type(source.name)[0] or "application/octet-stream"
        with source.open("rb") as stream:
            async with session.put(
                file_url,
                data=stream,
                headers={"Authorization": auth_header, "Content-Type": content_type},
            ) as response:
                if response.status not in {200, 201, 204}:
                    raise RuntimeError(f"Nextcloud file upload failed with HTTP {response.status}")


@router.message(CommandStart())
async def start_handler(message: Message) -> None:
    await message.answer(_help_text(message))


@router.message(Command("help"))
async def help_handler(message: Message) -> None:
    await message.answer(_help_text(message))


@router.message(Command("status"))
async def status_handler(message: Message) -> None:
    authorized = is_allowed(message)
    api_configured = bool(os.getenv("OPENAI_API_KEY", "").strip())
    api_state = "ключ задан; доступность API проверяется при вызове" if api_configured else "ключ ещё не добавлен"
    access_state = "доступ разрешён" if authorized else "доступ к обработке файлов не настроен для вашего аккаунта"
    await message.answer(
        "Состояние бота\n"
        f"• Ваш Telegram ID: {message.from_user.id if message.from_user else 'не определён'}\n"
        f"• Доступ: {access_state}\n"
        "• Транскрибация Whisper и локальная проверка Qwen: включены\n"
        f"• Черновики через OpenAI: {api_state}\n"
        "• Создание карточек Deck, статей Wiki и событий Calendar: только после проверки и отдельного подтверждения каждого пункта\n"
        "• Черновики после GPT: сохраняются для проверки через /drafts; создание каждого объекта требует отдельного подтверждения\n\n"
        "Это показывает конфигурацию бота, но не выполняет тестовый запрос к OpenAI."
    )


@router.message(Command("task"))
async def task_request_handler(message: Message) -> None:
    """A written task request follows the same local check and approval path as audio."""
    if not is_allowed(message):
        await message.answer("Доступ пока не настроен. Отправьте /start администратору.")
        return
    text = re.sub(r"\s+", " ", (message.text or "").partition(" ")[2]).strip()
    if not text:
        await message.answer("Напишите после команды поручение. Пример: /task Подготовить смету, исполнитель Иван, доска Входящие ИИ.")
        return
    if len(text) > MAX_TEXT_REQUEST_CHARS:
        await message.answer("Текст слишком длинный. Для встречи отправьте запись; краткий запрос /task ограничен 4000 символами.")
        return
    progress = await message.answer("Запрос принят. Проверяю его локально по политике Nextcloud…")
    try:
        if job_lock.locked():
            await progress.edit_text("Запрос принят в очередь. Обрабатываю записи и заявки по одной.")
        async with job_lock:
            with tempfile.TemporaryDirectory(prefix="task-", dir="/tmp") as temp_dir:
                directory = Path(temp_dir)
                source_name = "Текстовая_заявка_" + datetime.now().astimezone().strftime("%Y-%m-%d_%H-%M-%S") + ".md"
                transcript = directory / source_name
                transcript.write_text(
                    f"# Текстовый запрос: {source_name}\n\n## Текст с таймкодами\n\n"
                    f"- **00:00:00.000–00:00:00.000** {text}\n",
                    encoding="utf-8",
                )
                await finish_transcript(message, progress, directory, transcript, source_name, mode="task")
    except Exception:
        logging.exception("Text task request failed")
        await progress.edit_text("Не удалось обработать запрос. Подробности записаны в журнал без текста заявки.")


def _help_text(message: Message) -> str:
    user_id = message.from_user.id if message.from_user else "не определён"
    access_note = (
        "Доступ к обработке для вашего аккаунта разрешён."
        if is_allowed(message)
        else "Пока ваш аккаунт не добавлен в список доступа. Передайте администратору свой ID ниже."
    )
    api_note = (
        "После проверки появится отдельная кнопка согласия на отправку обработанной копии в OpenAI."
        if os.getenv("OPENAI_API_KEY", "").strip()
        else "Ключ OpenAI ещё не настроен, поэтому кнопки отправки в GPT не будет."
    )
    return (
        "Привет! Я бот для обработки записей встреч.\n\n"
        "Как пользоваться\n"
        "1. Отправьте аудио/видео, голосовое или видеосообщение. Поддерживаются M4A, MP3, WAV, OGG, MP4, MOV, MKV и WEBM.\n"
        "   Или напишите /task и текст поручения для отдельной карточки.\n"
        "2. Whisper локально распознает русскую речь и добавит таймкоды. Исходный протокол придёт сюда и сохранится в Nextcloud.\n"
        "3. Локальная Qwen сверит отдельную копию с политикой проверки из Nextcloud. Найденное будет замаскировано; при сомнении дальнейшая обработка блокируется. Исходник не меняется.\n"
        "4. Только если проверка пройдена, можно отдельно согласиться на отправку обработанной копии в OpenAI для подготовки черновика итогов встречи.\n\n"
        "Важно о приватности: исходная расшифровка отправляется в Telegram. OpenAI — внешний облачный сервис; его кнопка появляется только после локальной проверки и требует отдельного нажатия. Локальная проверка не гарантирует обнаружение всех чувствительных данных.\n\n"
        "После GPT откройте /drafts, проверьте каждый пункт, выберите доску/раздел/календарь и нажмите «Создать в Nextcloud». Бот не создаёт их без отдельного подтверждения.\n\n"
        "Команды\n"
        "/start — показать эту инструкцию\n"
        "/help — показать инструкцию ещё раз\n"
        "/status — проверить доступ и текущую конфигурацию\n\n"
        "/drafts — открыть сохранённые предложения GPT\n"
        "/task текст — предложить карточку из письменного поручения\n"
        "/cancel — отменить ввод правки\n\n"
        f"Состояние для вас: {access_note}\n"
        f"Ваш Telegram ID: {user_id}\n"
        f"OpenAI: {api_note}"
    )


def _gpt_approval_keyboard(user_id: int, processed_text: str, source_name: str,
                           mode: str = "meeting") -> InlineKeyboardMarkup | None:
    if (
        not os.getenv("OPENAI_API_KEY", "").strip()
        or len(processed_text) > int(os.getenv("OPENAI_MAX_INPUT_CHARS", "100000"))
    ):
        return None
    token = save_api_approval(user_id, source_name, processed_text, mode)
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="Отправить проверенную копию в OpenAI API",
            callback_data=f"gpt:{token}",
        )
    ]])


@router.callback_query(F.data.startswith("gpt:"))
async def approve_gpt_handler(query: CallbackQuery) -> None:
    if not query.from_user or query.from_user.id not in allowed_user_ids():
        await query.answer("Нет доступа.", show_alert=True)
        return
    token = query.data.split(":", 1)[1]
    pending = consume_api_approval(token, query.from_user.id)
    if not pending:
        await query.answer("Подтверждение истекло или уже использовано. Отправьте запись или /task снова.", show_alert=True)
        return
    approved_text = pending["approved_text"]
    source_name = pending["source_name"]
    if len(approved_text) > int(os.getenv("OPENAI_MAX_INPUT_CHARS", "100000")):
        await query.answer("Текст превышает ограничение запроса к GPT.", show_alert=True)
        return

    await query.answer("Подтверждено. Отправляю локально проверенную копию в GPT.")
    if not query.message:
        return
    progress = await query.message.answer("Готовлю черновик GPT-6 Luna. Новые данные в Deck/Calendar/Wiki не создаются.")
    try:
        draft, usage = await create_meeting_draft(approved_text, pending["mode"])
        markdown = render_draft_markdown(draft, usage)
        draft_id = save_draft(query.from_user.id, source_name, approved_text, draft)
        with tempfile.TemporaryDirectory(prefix="gpt-draft-", dir="/tmp") as temp_dir:
            stamp = time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime())
            document = Path(temp_dir) / f"{stamp}_GPT-черновик.md"
            document.write_text(markdown, encoding="utf-8")
            try:
                await upload_to_nextcloud(
                    document,
                    os.getenv("NEXTCLOUD_PROCESSED_FOLDER", "Выгрузка встреч"),
                )
                saved_notice = "Черновик GPT сохранён в Nextcloud."
            except Exception:
                logging.exception("GPT draft was saved in review database, but Nextcloud file upload failed")
                saved_notice = "Не удалось сохранить файл черновика в Nextcloud; предложения остались в /drafts."
            await query.message.answer_document(
                FSInputFile(document),
                caption=saved_notice + " Проверьте цитаты и уточнения; объекты ещё не созданы.",
            )
        await send_review_intro(query.message, draft_id, query.from_user.id)
        input_tokens = usage.get("input_tokens", 0)
        output_tokens = usage.get("output_tokens", 0)
        approximate_usd = input_tokens * 0.10 / 1_000_000 + output_tokens * 0.50 / 1_000_000
        logging.info(
            "OpenAI draft completed: model=%s input_tokens=%d output_tokens=%d approximate_usd=%.6f",
            usage.get("model", "unknown"),
            input_tokens,
            output_tokens,
            approximate_usd,
        )
        await progress.edit_text(
            f"Черновик готов. Использовано {usage.get('total_tokens', 0)} токенов; "
            f"ориентировочная стоимость ${approximate_usd:.6f}. Предложения ждут проверки через /drafts."
        )
    except Exception:
        logging.exception("User-approved OpenAI draft request failed")
        await progress.edit_text("Не получилось получить черновик GPT. Текст встречи в журнал не записан; попробуйте отправить файл ещё раз.")


async def finish_transcript(message: Message, status: Message, directory: Path,
                            transcript: Path, filename: str, mode: str = "meeting") -> None:
    raw_text = transcript.read_text(encoding="utf-8")
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d_%H-%M-%S")
    raw_cloud_copy = directory / f"{stamp}_{transcript.name}"
    raw_cloud_copy.write_text(raw_text, encoding="utf-8")
    processed = directory / f"{safe_stem(filename)}.checked.md"

    # Raw transcript is intentionally delivered as requested. Telegram is
    # a cloud service, so this is an explicit privacy boundary.
    raw_folder = os.getenv("NEXTCLOUD_RAW_FOLDER", "Транскрибация встреч")
    try:
        await upload_to_nextcloud(raw_cloud_copy, raw_folder)
        raw_saved = True
    except Exception:
        logging.exception("Raw transcript is ready, but Nextcloud upload failed")
        raw_saved = False

    await status.edit_text("Транскрипция готова. Проверяю её локально по политике Nextcloud…")
    try:
        policy = await fetch_policy()
        result = await moderate_transcript(raw_text, policy)
    except Exception:
        logging.exception("Local moderation failed; keeping the result blocked for external processing")
        result = ModerationResult(
            status="review",
            findings=(),
            policy_hash=hashlib.sha256(b"policy unavailable").hexdigest()[:12],
        )

    try:
        processed_text = render_processed_copy(raw_text, result, filename)
    except Exception:
        logging.exception("Could not verify a redaction; downgrading checked copy to manual review")
        result = ModerationResult(
            status="review",
            findings=(),
            policy_hash=result.policy_hash,
        )
        processed_text = render_processed_copy(raw_text, result, filename)
    _, guard_hits = mask_obvious_secrets(processed_text)
    if guard_hits:
        result = ModerationResult(
            status="review", findings=result.findings,
            policy_hash=result.policy_hash, confidence=result.confidence,
        )
        processed_text, _ = mask_obvious_secrets(render_processed_copy(raw_text, result, filename))
    processed.write_text(processed_text, encoding="utf-8")
    processed_cloud_copy = directory / f"{stamp}_{processed.name}"
    processed_cloud_copy.write_bytes(processed.read_bytes())
    processed_folder = os.getenv("NEXTCLOUD_PROCESSED_FOLDER", "Выгрузка встреч")
    try:
        await upload_to_nextcloud(processed_cloud_copy, processed_folder)
        processed_saved = True
    except Exception:
        logging.exception("Checked transcript could not be uploaded to Nextcloud")
        processed_saved = False

    await message.answer_document(
        FSInputFile(transcript),
        caption=(
            ("Исходный текст запроса." if mode == "task" else "Исходная расшифровка Whisper с таймкодами.") + " Исходник не изменялся. "
            "Важно: отправка в этот Telegram-чат означает хранение файла на стороне Telegram. "
            + ("Сохранена в Nextcloud." if raw_saved else "Не удалось сохранить исходник в Nextcloud.")
        ),
    )
    result_label = {
        "passed": "Проверка пройдена локально",
        "flagged": "Найдены и замаскированы фрагменты",
        "review": "Нужно проверить вручную; дальнейшая автоматическая обработка заблокирована",
    }[result.status]
    approval_markup = None
    if result.status == "passed" and message.from_user:
        approval_markup = _gpt_approval_keyboard(message.from_user.id, processed_text, raw_cloud_copy.name, mode)
    if result.status != "passed":
        api_notice = " Внешняя GPT-обработка заблокирована результатом локальной проверки."
    elif not os.getenv("OPENAI_API_KEY", "").strip():
        api_notice = " Для GPT сначала нужно добавить API-ключ в серверный файл .env."
    elif not approval_markup:
        api_notice = " Текст превышает установленный предел размера запроса GPT."
    else:
        api_notice = (
            " Кнопка отправит эту копию во внешний облачный сервис OpenAI. Локальная проверка не гарантирует, "
            "что нашла всё; store=false отключает сохранение ответа как API-объекта, но не исключает "
            "стандартное хранение части данных в журналах безопасности до 30 дней."
        )

    await message.answer_document(
        FSInputFile(processed),
        caption=(
            f"{result_label}. Это отдельная копия; исходная расшифровка не менялась. "
            + ("Сохранена в Nextcloud." if processed_saved else "Не удалось сохранить копию в Nextcloud.")
            + api_notice
        ),
        reply_markup=approval_markup,
    )
    await status.edit_text(
        "Этапы завершены: исходная расшифровка сохранена отдельно; локальный результат — "
        f"«{result_label}». GPT доступна только после отдельного подтверждения; автоматического создания карточек нет."
    )


@router.message(F.document | F.audio | F.voice | F.video | F.video_note)
async def media_handler(message: Message, bot: Bot) -> None:
    if not is_allowed(message):
        await message.answer("Доступ пока не настроен. Отправьте /start и передайте свой Telegram ID администратору.")
        return

    attachment = get_attachment(message)
    if not attachment:
        await message.answer("Не распознал формат. Отправьте аудио/видео: M4A, MP3, WAV, OGG, MP4, MOV, MKV или WEBM.")
        return

    file_id, filename, file_size = attachment
    if file_size and file_size > MAX_MEDIA_BYTES:
        await message.answer("Файл превышает предел 512 МБ для этого сервера. Разделите запись на части.")
        return
    status = await message.answer("Файл принят. Готовлю локальную русскую транскрибацию…")
    try:
        if job_lock.locked():
            await status.edit_text("Файл принят в очередь. Обрабатываю записи по одной.")
        async with job_lock:
            with tempfile.TemporaryDirectory(prefix="meeting-", dir="/tmp") as temp_dir:
                directory = Path(temp_dir)
                source = directory / filename
                telegram_file = await bot.get_file(file_id)
                if not telegram_file.file_path:
                    raise RuntimeError("Telegram did not return a downloadable file path")
                await bot.download_file(telegram_file.file_path, destination=source)
                if source.stat().st_size > MAX_MEDIA_BYTES:
                    raise ValueError("Downloaded recording exceeds the 512 MiB limit")

                await status.edit_text("Запись получена. Сохраняю оригинал в Nextcloud…")
                stamp = datetime.now().astimezone().strftime("%Y-%m-%d_%H-%M-%S")
                try:
                    await upload_to_nextcloud(source, os.getenv("NEXTCLOUD_RECORDINGS_FOLDER", "Записи встреч"),
                                              remote_name=f"{stamp}_{filename}")
                    source_saved = True
                except Exception:
                    logging.exception("Original recording could not be uploaded to Nextcloud")
                    source_saved = False

                whisper = await get_model()
                await status.edit_text("Распознаю русскую речь. Это может занять время для длинной записи…")
                segments, info = await asyncio.to_thread(transcribe_file, whisper, source)
                del whisper
                await unload_model()

                transcript = directory / f"{safe_stem(filename)}.md"
                write_transcript(filename, segments, info.language_probability, transcript)
                await finish_transcript(message, status, directory, transcript, filename)
                if not source_saved:
                    await message.answer("Внимание: исходная запись не сохранилась в Nextcloud. Расшифровка обработана отдельно.")
    except Exception:
        logging.exception("Audio/video transcription failed")
        await status.edit_text("Не удалось обработать запись. Ошибка записана в журнал без сохранения содержимого аудио.")


async def main() -> None:
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        logging.error("Не задан BOT_TOKEN. Создайте tgbot/.env по образцу .env.example.")
        sys.exit(1)
    if not allowed_user_ids():
        logging.warning("ALLOWED_TELEGRAM_USER_IDS is empty; media transcription is disabled until access is configured")
    initialize_review_store()

    api_base = os.getenv("TELEGRAM_API_BASE", "http://telegram-bot-api:8081").rstrip("/")
    api_server = TelegramAPIServer.from_base(api_base, is_local=True)
    session = AiohttpSession(api=api_server)
    bot = Bot(token=token, session=session)
    dispatcher = Dispatcher()
    dispatcher.include_router(router)
    dispatcher.include_router(review_router)
    try:
        await bot.set_my_commands(
            [
                BotCommand(command="start", description="Начать и узнать, как пользоваться"),
                BotCommand(command="help", description="Показать инструкцию"),
                BotCommand(command="status", description="Проверить доступ и настройки"),
                BotCommand(command="drafts", description="Мои предложения на проверку"),
                BotCommand(command="task", description="Предложить карточку из текста"),
                BotCommand(command="cancel", description="Отменить редактирование"),
            ]
        )
        await dispatcher.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    asyncio.run(main())
