"""Telegram intake and local Russian-language meeting transcription."""

import asyncio
import gc
import hashlib
import logging
import mimetypes
import os
import re
import secrets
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
import nextcloud_objects as nc
from moderation import ModerationResult, fetch_policy, moderate_transcript, render_processed_copy, mask_obvious_secrets
from openai_pipeline import create_meeting_draft, render_draft_markdown
from review_ui import router as review_router, send_review_intro
from workflow_store import (
    initialize as initialize_review_store, save_api_approval, consume_api_approval, save_draft,
    estimate_processing_seconds, record_processing_metric,
)

router = Router(name="main")
SUPPORTED_EXTENSIONS = {
    ".aac", ".flac", ".m4a", ".m4v", ".mkv", ".mov", ".mp3", ".mp4",
    ".oga", ".ogg", ".opus", ".wav", ".webm", ".wma", ".3gp",
}
model: WhisperModel | None = None
model_lock = asyncio.Lock()
job_lock = asyncio.Lock()
reprocess_choices: dict[int, dict[str, str]] = {}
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


def safe_filename(filename: str) -> str:
    """Turn Telegram-controlled names into a bounded basename safe for /tmp and WebDAV."""
    basename = str(filename).replace("\\", "/").rsplit("/", 1)[-1]
    basename = re.sub(r"[\x00-\x1f\x7f]", "_", basename)
    basename = re.sub(r"[^\w.-]+", "_", basename, flags=re.UNICODE).strip("._")
    return (basename or "meeting-recording")[:160]


def display_filename(filename: str) -> str:
    """Keep Telegram status text readable for unusual or very long names."""
    value = re.sub(r"[\x00-\x1f\x7f]+", " ", Path(filename).name).strip()
    if len(value) > 180:
        value = value[:177] + "…"
    return value or "запись"


def write_transcript(filename: str, segments: list, language_probability: float, destination: Path) -> None:
    filename = safe_filename(filename)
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


async def download_from_nextcloud_recording(remote_name: str, destination: Path) -> None:
    base_url = os.getenv("NEXTCLOUD_BASE_URL", "").rstrip("/")
    username = os.getenv("NEXTCLOUD_USER", "").strip()
    password = os.getenv("NEXTCLOUD_PASSWORD", "")
    folder = os.getenv("NEXTCLOUD_RECORDINGS_FOLDER", "Записи встреч")
    if not base_url or not username or not password:
        raise RuntimeError("Nextcloud download is not configured")
    if Path(remote_name.replace("\\", "/")).name != remote_name:
        raise ValueError("Invalid source filename")
    url = (
        f"{base_url}/remote.php/dav/files/{quote(username, safe='')}/"
        f"{quote(folder.strip('/'), safe='/')}/{quote(remote_name, safe='')}"
    )
    timeout = aiohttp.ClientTimeout(total=1800, connect=20)
    headers = {"Authorization": aiohttp.encode_basic_auth(username, password)}
    written = 0
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url, headers=headers) as response:
            if response.status != 200:
                raise RuntimeError(f"Nextcloud source download failed with HTTP {response.status}")
            with destination.open("wb") as stream:
                async for chunk in response.content.iter_chunked(1024 * 1024):
                    written += len(chunk)
                    if written > MAX_MEDIA_BYTES:
                        raise ValueError("Stored recording exceeds the 512 MiB limit")
                    stream.write(chunk)
    if written == 0:
        raise ValueError("Stored recording is empty")


async def probe_duration(source: Path) -> float | None:
    """Read media duration locally so status messages can include a rough ETA."""
    try:
        process = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(source),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=15)
        duration = float(stdout.decode("ascii", errors="ignore").strip())
        return duration if process.returncode == 0 and duration > 0 else None
    except (OSError, ValueError, asyncio.TimeoutError):
        return None


def format_elapsed(seconds: float) -> str:
    total = max(0, round(seconds))
    minutes, secs = divmod(total, 60)
    return f"{minutes} мин {secs} с" if minutes else f"{secs} с"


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
    api_state = "ключ настроен; доступность сервиса проверяется при запросе" if api_configured else "ключ не настроен"
    access_state = "доступ разрешён" if authorized else "доступ к обработке файлов не настроен для вашего аккаунта"
    await message.answer(
        "Состояние бота\n"
        f"• Ваш Telegram ID: {message.from_user.id if message.from_user else 'не определён'}\n"
        f"• Доступ: {access_state}\n"
        "• Обработка записей и локальная проверка: настроены; доступность зависит от Nextcloud и локальных моделей\n"
        f"• Формирование черновиков: {api_state}\n"
        "• Карточки, статьи и события создаются после вашего подтверждения\n"
        "• Сохранённые предложения доступны через /drafts"
    )


@router.message(Command("task"))
async def task_request_handler(message: Message) -> None:
    """Check a written request and offer a task draft without pretending it is audio."""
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
    progress = await message.answer("Поручение принято. Проверяю данные перед созданием карточки…")
    try:
        if job_lock.locked():
            await progress.edit_text("Поручение принято в очередь.")
        async with job_lock:
            policy = await fetch_policy()
            internal_text = f"# Текстовое поручение\n\n- **Текстовая заявка** {text}\n"
            result = await moderate_transcript(internal_text, policy)
            checked_text = render_processed_copy(internal_text, result, "Текстовое поручение")
            checked_text, guard_hits = mask_obvious_secrets(checked_text)
            if guard_hits:
                result = ModerationResult(
                    status="review", findings=result.findings,
                    policy_hash=result.policy_hash, confidence=result.confidence,
                )
            if result.status != "passed":
                await progress.edit_text(
                    "Поручение требует проверки: в тексте найдены данные, которые нельзя использовать для автоматического черновика. "
                    "Отредактируйте поручение и отправьте команду /task ещё раз."
                )
                return
            source_name = "Текстовая задача " + datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")
            markup = _gpt_approval_keyboard(
                message.from_user.id, checked_text, source_name, mode="task"
            ) if message.from_user else None
            if markup:
                await progress.edit_text(
                    "Поручение готово. Нажмите кнопку, чтобы сформировать карточку для проверки.",
                    reply_markup=markup,
                )
            else:
                await progress.edit_text("Поручение проверено, но создание черновика сейчас недоступно.")
    except Exception:
        logging.exception("Text task request failed")
        await progress.edit_text("Не удалось подготовить черновик задачи. Попробуйте позже.")


def _help_text(message: Message) -> str:
    user_id = message.from_user.id if message.from_user else "не определён"
    access_note = (
        "Доступ к обработке для вашего аккаунта разрешён."
        if is_allowed(message)
        else "Пока ваш аккаунт не добавлен в список доступа. Передайте администратору свой ID ниже."
    )
    draft_note = (
        "Формирование черновиков включено; доступность API проверяется при запросе."
        if os.getenv("OPENAI_API_KEY", "").strip()
        else "Формирование черновиков сейчас не настроено."
    )
    return (
        "Привет! Я превращаю записи встреч в понятные рабочие материалы.\n\n"
        "Как пользоваться\n"
        "1. Отправьте аудио, видео, голосовое или видеосообщение.\n"
        "2. Я подготовлю расшифровку с таймкодами и проверенную версию.\n"
        "3. После вашего подтверждения появятся черновики задач, статьи и встреч.\n"
        "4. Проверьте их через /drafts, выберите место назначения и создайте нужные материалы в Nextcloud.\n\n"
        "Для одной задачи используйте /task и напишите поручение обычным текстом. В этом режиме расшифровка и файлы протокола не создаются.\n\n"
        "Команды\n"
        "/start — показать эту инструкцию\n"
        "/help — показать инструкцию ещё раз\n"
        "/status — проверить доступ и текущую конфигурацию\n\n"
        "/drafts — открыть сохранённые предложения\n"
        "/task текст — предложить карточку из письменного поручения\n"
        "/tasks — открыть доску и просмотреть/изменить её карточки\n"
        "/reprocess — выбрать оригинал в Nextcloud и повторить расшифровку\n"
        "/cancel — отменить ввод правки\n\n"
        f"Состояние для вас: {access_note}\n"
        f"Ваш Telegram ID: {user_id}\n"
        f"Состояние: {draft_note}"
    )


def _gpt_approval_keyboard(user_id: int, processed_text: str, source_name: str,
                           mode: str = "meeting",
                           source_recording_name: str | None = None) -> InlineKeyboardMarkup | None:
    if (
        not os.getenv("OPENAI_API_KEY", "").strip()
        or len(processed_text) > int(os.getenv("OPENAI_MAX_INPUT_CHARS", "100000"))
    ):
        return None
    token = save_api_approval(
        user_id, source_name, processed_text, mode,
        source_recording_name=source_recording_name,
    )
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text=("Сформировать черновик задачи" if mode == "task" else "Подготовить материалы встречи"),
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
        await query.answer("Текст слишком большой для создания черновика.", show_alert=True)
        return

    await query.answer("Подтверждено. Готовлю черновик.")
    if not query.message:
        return
    progress_text = "Готовлю черновик задачи…" if pending["mode"] == "task" else "Готовлю предложения для проверки…"
    progress = await query.message.answer(progress_text)
    try:
        draft, usage = await create_meeting_draft(approved_text, pending["mode"])
        draft_id = save_draft(
            query.from_user.id, source_name, approved_text, draft,
            source_recording_name=pending.get("source_recording_name"),
        )
        if pending["mode"] == "meeting":
            markdown = render_draft_markdown(draft, usage)
            with tempfile.TemporaryDirectory(prefix="gpt-draft-", dir="/tmp") as temp_dir:
                stamp = time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime())
                document = Path(temp_dir) / f"{stamp}_Материалы-встречи.md"
                document.write_text(markdown, encoding="utf-8")
                try:
                    await upload_to_nextcloud(
                        document,
                        os.getenv("NEXTCLOUD_PROCESSED_FOLDER", "Выгрузка встреч"),
                    )
                    saved_notice = "Материалы встречи сохранены."
                except Exception:
                    logging.exception("Meeting draft was saved in review database, but file upload failed")
                    saved_notice = "Файл материалов не сохранился, предложения доступны через /drafts."
                await query.message.answer_document(
                    FSInputFile(document),
                    caption=saved_notice + " Проверьте предложения перед созданием.",
                )
        await send_review_intro(query.message, draft_id, query.from_user.id, pending["mode"])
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
            f"Черновик готов: предложения доступны через /drafts. "
            f"Обработка: {usage.get('total_tokens', 0)} токенов, около ${approximate_usd:.6f}."
        )
    except Exception:
        logging.exception("User-approved OpenAI draft request failed")
        await progress.edit_text("Не получилось подготовить черновик. Попробуйте ещё раз позже.")


async def finish_transcript(message: Message, status: Message, directory: Path,
                            transcript: Path, filename: str, mode: str = "meeting", *,
                            source_recording_name: str | None = None,
                            stamp: str | None = None) -> None:
    shown_filename = display_filename(filename)
    filename = safe_filename(filename)
    raw_text = transcript.read_text(encoding="utf-8")
    stamp = stamp or datetime.now().astimezone().strftime("%Y-%m-%d_%H-%M-%S")
    raw_cloud_copy = directory / f"{stamp}_{transcript.name}"
    raw_cloud_copy.write_text(raw_text, encoding="utf-8")
    processed = directory / f"{safe_stem(filename)}.checked.md"

    raw_folder = os.getenv("NEXTCLOUD_RAW_FOLDER", "Транскрибация встреч")
    try:
        await upload_to_nextcloud(raw_cloud_copy, raw_folder)
        raw_saved = True
    except Exception:
        logging.exception("Raw transcript is ready, but Nextcloud upload failed")
        raw_saved = False

    await status.edit_text(f"Расшифровка «{shown_filename}» готова. Проверяю содержимое…")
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
            f"Расшифровка «{shown_filename}» с таймкодами. "
            + ("Сохранена." if raw_saved else "Не удалось сохранить расшифровку.")
        ),
    )
    result_label = {
        "passed": "Проверка завершена",
        "flagged": "Чувствительные фрагменты скрыты",
        "review": "Требуется ручная проверка",
    }[result.status]
    approval_markup = None
    if result.status == "passed" and message.from_user:
        approval_markup = _gpt_approval_keyboard(
            message.from_user.id, processed_text, raw_cloud_copy.name, mode,
            source_recording_name=source_recording_name,
        )
    if result.status != "passed":
        api_notice = " Создание автоматического черновика приостановлено."
    elif not os.getenv("OPENAI_API_KEY", "").strip():
        api_notice = " Создание черновика сейчас недоступно."
    elif not approval_markup:
        api_notice = " Запись слишком большая для следующего этапа."
    else:
        api_notice = " Нажмите кнопку, чтобы подготовить рабочие материалы."

    await message.answer_document(
        FSInputFile(processed),
        caption=(
            f"Запись «{shown_filename}»: {result_label.lower()}. "
            + ("Копия сохранена." if processed_saved else "Не удалось сохранить копию.")
            + api_notice
        ),
        reply_markup=approval_markup,
    )
    await status.edit_text(
        f"Обработка записи «{shown_filename}» завершена: {result_label.lower()}. "
        "Материалы создаются только после вашего подтверждения."
    )


@router.message(F.document | F.audio | F.voice | F.video | F.video_note)
async def media_handler(message: Message, bot: Bot) -> None:
    if not is_allowed(message):
        await message.answer("Доступ пока не настроен. Отправьте /start и передайте свой Telegram ID администратору.")
        return

    attachment = get_attachment(message)
    if not attachment:
        formats = ", ".join(extension[1:].upper() for extension in sorted(SUPPORTED_EXTENSIONS))
        await message.answer(f"Не распознал формат. Поддерживаются аудио и видео: {formats}.")
        return

    file_id, filename, file_size = attachment
    if file_size and file_size > MAX_MEDIA_BYTES:
        await message.answer("Файл больше 512 МиБ. Разделите запись на части.")
        return
    shown_filename = display_filename(filename)
    status = await message.answer(f"Файл «{shown_filename}» принят. Готовлю расшифровку…")
    source_saved = False
    try:
        if job_lock.locked():
            await status.edit_text(f"Файл «{shown_filename}» принят в очередь. Обрабатываю записи по одной.")
        async with job_lock:
            processing_started = time.monotonic()
            with tempfile.TemporaryDirectory(prefix="meeting-", dir="/tmp") as temp_dir:
                directory = Path(temp_dir)
                stored_filename = safe_filename(filename)
                source = directory / stored_filename
                telegram_file = await bot.get_file(file_id)
                if not telegram_file.file_path:
                    raise RuntimeError("Telegram did not return a downloadable file path")
                await bot.download_file(telegram_file.file_path, destination=source)
                if source.stat().st_size > MAX_MEDIA_BYTES:
                    raise ValueError("Downloaded recording exceeds the 512 MiB limit")
                media_seconds = await probe_duration(source)
                estimate = estimate_processing_seconds(media_seconds or 0)

                estimate_note = f" Ориентир по прошлым записям — около {format_elapsed(estimate)}." if estimate else " Пока собираю статистику для оценки времени."
                await status.edit_text(
                    f"Запись «{shown_filename}» получена"
                    + (f" ({format_elapsed(media_seconds)})." if media_seconds else ".")
                    + f" Сохраняю оригинал в Nextcloud.{estimate_note}"
                )
                stamp = datetime.now().astimezone().strftime("%Y-%m-%d_%H-%M-%S") + "_" + secrets.token_hex(3)
                source_recording_name = f"{stamp}_{stored_filename}"
                try:
                    await upload_to_nextcloud(source, os.getenv("NEXTCLOUD_RECORDINGS_FOLDER", "Записи встреч"),
                                              remote_name=source_recording_name)
                    source_saved = True
                except Exception:
                    logging.exception("Original recording could not be uploaded to Nextcloud")
                    source_saved = False

                whisper = await get_model()
                await status.edit_text(
                    f"Распознаю русскую речь в записи «{shown_filename}»"
                    + (f" (длительность {format_elapsed(media_seconds)})." if media_seconds else ".")
                    + (f" Ориентир по прошлым записям: около {format_elapsed(estimate)}."
                       if estimate else " Пока собираю статистику для оценки времени.")
                )
                segments, info = await asyncio.to_thread(transcribe_file, whisper, source)
                del whisper
                await unload_model()

                transcript = directory / f"{safe_stem(stored_filename)}.md"
                write_transcript(stored_filename, segments, info.language_probability, transcript)
                await finish_transcript(
                    message, status, directory, transcript, filename,
                    source_recording_name=source_recording_name, stamp=stamp,
                )
                if media_seconds:
                    elapsed = time.monotonic() - processing_started
                    record_processing_metric(media_seconds, elapsed)
                    logging.info("Recording processed: duration_seconds=%.1f wall_seconds=%.1f",
                                 media_seconds, elapsed)
                if not source_saved:
                    await message.answer("Внимание: исходная запись не сохранилась в Nextcloud. Расшифровка обработана отдельно.")
    except Exception:
        logging.exception("Audio/video transcription failed")
        await status.edit_text(
            f"Не удалось обработать запись «{shown_filename}». "
            + ("Оригинал сохранён в Nextcloud. После устранения причины выберите его через /reprocess."
               if source_saved else "Проверьте формат файла и отправьте запись ещё раз.")
        )


@router.message(Command("reprocess"))
async def reprocess_command(message: Message) -> None:
    if not is_allowed(message):
        await message.answer("Эта команда доступна только разрешённым пользователям.")
        return
    try:
        files = await nc.list_untranscribed_recordings()
    except Exception:
        logging.exception("Could not list recordings available for reprocessing")
        await message.answer("Не удалось проверить записи в Nextcloud. Попробуйте позже.")
        return
    if not files:
        await message.answer("Не нашёл сохранённых записей без расшифровки.")
        return
    choices: dict[str, str] = {}
    rows = []
    for item in files:
        token = secrets.token_urlsafe(5)
        choices[token] = item["name"]
        size_mb = item["size"] / (1024 * 1024)
        label = f"{display_filename(item['name'])} · {size_mb:.1f} МБ"
        rows.append([InlineKeyboardButton(text=label[:64], callback_data=f"repair:{token}")])
    reprocess_choices[message.from_user.id] = choices
    await message.answer(
        "Нашёл сохранённые оригиналы без расшифровки. Выберите запись для повторной обработки:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.callback_query(F.data.startswith("repair:"))
async def reprocess_callback(query: CallbackQuery, bot: Bot) -> None:
    if not query.from_user or query.from_user.id not in allowed_user_ids():
        await query.answer("Нет доступа.", show_alert=True)
        return
    token = query.data.split(":", 1)[1]
    remote_name = reprocess_choices.get(query.from_user.id, {}).pop(token, None)
    if not remote_name or not query.message:
        await query.answer("Список устарел. Выполните /reprocess ещё раз.", show_alert=True)
        return
    if job_lock.locked():
        await query.answer("Сейчас обрабатывается другая запись. Попробуйте позже.", show_alert=True)
        return
    await query.answer("Повторную обработку начинаю.")
    shown_filename = display_filename(remote_name)
    status = await query.message.answer(f"Повторно обрабатываю «{shown_filename}»…")
    try:
        async with job_lock:
            processing_started = time.monotonic()
            with tempfile.TemporaryDirectory(prefix="meeting-retry-", dir="/tmp") as temp_dir:
                directory = Path(temp_dir)
                stored_filename = safe_filename(remote_name)
                source = directory / stored_filename
                await download_from_nextcloud_recording(remote_name, source)
                media_seconds = await probe_duration(source)
                estimate = estimate_processing_seconds(media_seconds or 0)
                note = f" Ориентир: около {format_elapsed(estimate)}." if estimate else " Оценка уточнится после обработки."
                await status.edit_text(f"Распознаю «{shown_filename}» локально.{note}")
                whisper = await get_model()
                segments, info = await asyncio.to_thread(transcribe_file, whisper, source)
                del whisper
                await unload_model()
                original_filename = re.sub(
                    r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(?:_[0-9a-fA-F]{6})?_", "", remote_name
                )
                transcript = directory / f"{safe_stem(original_filename)}.md"
                write_transcript(original_filename, segments, info.language_probability, transcript)
                stamp = datetime.now().astimezone().strftime("%Y-%m-%d_%H-%M-%S") + "_" + secrets.token_hex(3)
                await finish_transcript(
                    query.message, status, directory, transcript, original_filename,
                    source_recording_name=remote_name, stamp=stamp,
                )
                if media_seconds:
                    record_processing_metric(media_seconds, time.monotonic() - processing_started)
    except Exception:
        logging.exception("Reprocessing a stored recording failed")
        await status.edit_text(
            f"Не удалось повторно обработать «{shown_filename}». Оригинал в Nextcloud сохранён; попробуйте позже."
        )


async def main() -> None:
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        logging.error("Не задан BOT_TOKEN. Создайте tgbot/.env по образцу .env.example.")
        sys.exit(1)
    if not allowed_user_ids():
        logging.warning("ALLOWED_TELEGRAM_USER_IDS is empty; media transcription is disabled until access is configured")
    initialize_review_store()

    api_base = os.getenv("TELEGRAM_API_BASE", "http://telegram-bot-api:8081").rstrip("/")
    api_is_local = (
        os.getenv("TELEGRAM_API_IS_LOCAL", "true").strip().lower()
        not in {"0", "false", "no"}
    )
    api_server = TelegramAPIServer.from_base(api_base, is_local=api_is_local)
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
                BotCommand(command="tasks", description="Просмотр и правка карточек Deck"),
                BotCommand(command="reprocess", description="Повторить расшифровку записи Nextcloud"),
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
