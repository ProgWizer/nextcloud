"""Telegram intake and local Russian-language meeting transcription."""

import asyncio
import gc
import logging
import math
import mimetypes
import secrets
import re
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from urllib.parse import quote

import aiohttp
from aiogram import Bot, Dispatcher, Router, F
from aiogram.filters import Command
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.exceptions import TelegramAPIError
from aiogram.types import (BotCommand, BotCommandScopeChat, Message, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
                           MenuButtonCommands, MenuButtonWebApp, WebAppInfo)
import nextcloud_objects as nc
from moderation import mask_obvious_secrets, fetch_policy, moderate_transcript, render_processed_copy, unload_moderator
from transcription import TranscriptionSettings, load_transcription_model
from asr_process import ASRProcess,transcribe_managed as transcribe_file,worker_environment
from media_limits import MediaLimits, safe_filename
from openai_pipeline import create_meeting_draft, render_draft_markdown
from material_ui import router as material_router
import object_actions
import workflow_store as store
import identity
import identity_ui
import conference_ui
import telemost_jobs
import telemost_schedule
import telemost_ui
import zoom_jobs
import zoom_ui
import project_recordings
import project_file_access
import project_wiki
from cabinet_config import cabinet_paused
from intake import register
from telegram_receipts import DurableDispatcher
from workflow_store import initialize as initialize_review_store

router = Router(name="main")
SUPPORTED_EXTENSIONS = {
    ".aac", ".flac", ".m4a", ".m4v", ".mkv", ".mov", ".mp3", ".mp4",
    ".oga", ".ogg", ".opus", ".wav", ".webm", ".wma", ".3gp",
}
model = None
model_lock = asyncio.Lock()
job_lock = asyncio.Lock()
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
    return ids | identity.managed_telegram_ids()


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


async def get_model():
    global model
    if model is None:
        async with model_lock:
            if model is None:
                model = ASRProcess()
                logging.info("ASR process configured: model=%s",model.settings.model_name)
    return model


async def unload_model() -> None:
    """Free ASR RAM before loading the local moderation model."""
    global model
    async with model_lock:
        previous = model
        model = None
        if previous is not None:
            await asyncio.to_thread(previous.close)
            del previous
            await asyncio.to_thread(gc.collect)
            logging.info("ASR model released before local moderation")


def timestamp(seconds: float) -> str:
    milliseconds = max(0, round(seconds * 1000))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds_part, milliseconds_part = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds_part:02d}.{milliseconds_part:03d}"


def safe_stem(filename: str) -> str:
    stem = Path(filename).stem
    stem = re.sub(r"[^\w.-]+", "_", stem, flags=re.UNICODE).strip("._")
    return (stem or "meeting")[:80].encode('utf-8')[:180].decode('utf-8',errors='ignore')


def display_filename(filename: str) -> str:
    """Keep Telegram status text readable for unusual or very long names."""
    value = re.sub(r"[\x00-\x1f\x7f]+", " ", Path(filename).name).strip()
    if len(value) > 180:
        value = value[:177] + "…"
    return value or "запись"


def write_transcript(filename: str, segments: list, language_probability: float | None, destination: Path) -> None:
    filename = safe_filename(filename)
    lines = [
        f"# Расшифровка: {filename}",
        "",
        f"- Дата обработки: {datetime.now(ZoneInfo('Europe/Moscow')).strftime('%Y-%m-%d %H:%M:%S %z')}",
        "- Язык распознавания: русский",
        "",
        "## Текст с таймкодами",
        "",
    ]
    content_found = False
    for segment in segments:
        text = segment.text.strip()
        if text:
            content_found = True
            if speaker := getattr(segment, 'speaker', ''):
                text = f"{speaker}: {text}"
            lines.append(f"- **{timestamp(segment.start).split('.', 1)[0]}–{timestamp(segment.end).split('.', 1)[0]}** {text}")
    if not content_found:
        lines.append("_Речь не обнаружена._")
    destination.write_text("\n".join(lines) + "\n", encoding="utf-8")


async def upload_to_nextcloud(source: Path, folder: str, *, remote_name: str | None = None,
                              timeout_seconds: int = 1800) -> None:
    credential = identity.credentials()
    base_url, username, password = credential.base, credential.uid, credential.password

    safe_user = quote(username, safe="")
    safe_folder = nc._safe_path(folder)
    filename = remote_name or source.name
    if filename in {'.', '..'} or '/' in filename or '\\' in filename:
        raise ValueError('Invalid upload filename')
    if remote_name in ("Расшифровка.md", "Проверенная расшифровка.md"):
        from transcript_archive import save_text
        return await save_text(folder, remote_name, source.read_bytes())
    safe_filename = quote(filename, safe="")
    dav_root = f"{base_url}/remote.php/dav/files/{safe_user}"
    folder_url = f"{dav_root}/{safe_folder}"
    file_url = f"{folder_url}/{safe_filename}"
    if not 1 <= timeout_seconds <= 1800:
        raise ValueError('Invalid Nextcloud upload timeout')
    timeout = aiohttp.ClientTimeout(total=timeout_seconds, connect=20)
    auth_header = aiohttp.BasicAuth(credential.login, password).encode()
    tls = identity.tls_options(personal=identity.actor_id() is not None, url=folder_url)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        current = dav_root
        for component in safe_folder.split("/"):
            current += "/" + component
            async with session.request("MKCOL", current, headers={"Authorization": auth_header},
                                       allow_redirects=False, **tls) as response:
                if response.status not in {201, 405}:
                    raise RuntimeError(f"Nextcloud folder creation failed with HTTP {response.status}")
        content_type = mimetypes.guess_type(source.name)[0] or "application/octet-stream"
        with source.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            async with session.put(
                file_url,
                data=stream,
                headers={"Authorization": auth_header, "Content-Type": content_type},
                allow_redirects=False, **tls,
            ) as response:
                if response.status not in {200, 201, 204}:
                    raise RuntimeError(f"Nextcloud file upload failed with HTTP {response.status}")
                etag = response.headers.get('ETag')
    await nc.verify_uploaded_file(folder, filename, size, etag)


async def download_from_nextcloud_recording(remote_name: str, destination: Path,
                                            *, folder: str | None = None) -> None:
    await nc.download_recording(remote_name, destination, folder=folder)


async def probe_duration(source: Path) -> float | None:
    """Read media duration locally so status messages can include a rough ETA."""
    process=None
    try:
        process = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-protocol_whitelist", "file,pipe",
            "-of", "default=noprint_wrappers=1:nokey=1", str(source),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            env=worker_environment(),
        )
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=MediaLimits.from_env().probe_seconds)
        duration = float(stdout.decode("ascii", errors="ignore").strip())
        return duration if process.returncode == 0 and math.isfinite(duration) and duration > 0 else None
    except (OSError, ValueError, asyncio.TimeoutError):
        return None
    finally:
        if process is not None and process.returncode is None:
            try:process.kill()
            except ProcessLookupError:pass
            await process.wait()


def format_elapsed(seconds: float) -> str:
    total = max(0, round(seconds))
    minutes, secs = divmod(total, 60)
    return f"{minutes} мин {secs} с" if minutes else f"{secs} с"


reprocess_choices: dict[int, dict[str,str]] = {}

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
    await media_handler(query.message,bot,owner_id=query.from_user.id,
        attachment_override=('nextcloud',safe_filename(remote_name),None),selected_mode='meeting',
        source_recording_name=remote_name)


register(router, sys.modules[__name__], recordings_only=True)


@router.callback_query(F.data.regexp(r"^o:(confirm|cancel):"))
async def recording_action(query: CallbackQuery):
    await object_actions.action_callback(query, recordings_only=True)


async def configure_chat_menu(bot, url, users, *, telegram_only=False):
    if not url and not (telegram_only or cabinet_paused()):
        return
    menu = MenuButtonWebApp(text="Кабинет", web_app=WebAppInfo(url=url)) if url else MenuButtonCommands()
    # Telegram retains both the global menu and individual overrides across
    # container restarts. Reset both when the cabinet is paused.
    targets = sorted(users) if url else [None, *sorted(users)]
    for user in targets:
        try:
            await bot.set_chat_menu_button(chat_id=user, menu_button=menu)
        except TelegramAPIError as error:
            logging.warning("Could not configure the Telegram chat menu (%s)", type(error).__name__)


def chat_commands(*, telemost_enabled, zoom_enabled, cabinet_enabled):
    entries = [
        ("start", "Главное меню"),
        ("transcripts", "Мои расшифровки"),
        *([("meetings", "Активные записи Телемоста"), ("telemost", "Начать запись Телемоста"),
           ("schedule", "Автозапись по календарю")]
          if telemost_enabled else []),
        ("materials", "Все материалы и результаты"),
        ("reprocess", "Записи Nextcloud без расшифровки"),
        ("conference", "Комнаты и запись Nextcloud Talk"),
        *([("zoom", "Получить запись Zoom")] if zoom_enabled else []),
        ("account", "Подключить личный Nextcloud"),
        ("login", "Войти в Nextcloud"),
        ("help", "Как пользоваться ботом"),
        ("status", "Проверить доступ и настройки"),
        ("cancel", "Отменить текущий ввод"),
    ]
    return [BotCommand(command=command, description=description) for command, description in entries]


async def run() -> None:
    from service_roles import current_role, worker_enabled, require_schema
    role = current_role()
    if role not in {'telegram','summary','automatic'}:
        TranscriptionSettings.from_env()
    MediaLimits.from_env()
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        logging.error("Не задан BOT_TOKEN. Создайте tgbot/.env по образцу .env.example.")
        sys.exit(1)
    if not allowed_user_ids():
        logging.warning("ALLOWED_TELEGRAM_USER_IDS is empty; media transcription is disabled until access is configured")
    if role in {'telegram','summary','automatic'}:
        require_schema()
    else:
        initialize_review_store()
    identity.initialize_key()
    identity.verify_vault()
    import telegram_protocol_jobs
    import automatic_summary
    from service_recovery import recover_startup
    if role not in {'telegram','summary','automatic'}:
        telegram_protocol_jobs.initialize()
        automatic_summary.initialize()
        if role=='legacy':automatic_summary.recover()
    recover_startup(role, identity_recover=identity.recover,
                    material_recover=lambda: store.recover_interrupted_materials(external_actions=role=='legacy'),
                    protocol_recover=telegram_protocol_jobs.recover)
    telemost_enabled = bool(os.getenv("TELEMOST_SPOOL"))
    import bitrix_schedule
    if telemost_enabled and role not in {'telegram','summary','automatic'}:
        try:
            telemost_jobs.spool()
        except ValueError:
            telemost_enabled = False
            logging.error("Папка записи Телемоста недоступна.")
        else:
            telemost_jobs.initialize()
            telemost_schedule.initialize()
            import bitrix_schedule
            bitrix_schedule.initialize()
            if role == 'legacy':
                with store._connect() as db:
                    db.execute("UPDATE object_actions SET phase='cancelled' WHERE kind=? AND phase IN ('running','attention')",
                               (telemost_jobs.KIND,))

    zoom_enabled = bool(os.getenv("ZOOM_SPOOL"))
    if zoom_enabled and role not in {'telegram','summary','automatic'}:
        try:
            zoom_jobs.spool()
        except ValueError:
            zoom_enabled = False
            logging.error("Папка записи Zoom недоступна.")
        else:
            zoom_jobs.initialize()

    api_base = os.getenv("TELEGRAM_API_BASE", "http://telegram-bot-api:8081").rstrip("/")
    api_is_local = os.getenv('TELEGRAM_API_IS_LOCAL','true').lower() not in {'0','false','no'}
    api_server = TelegramAPIServer.from_base(api_base, is_local=api_is_local)
    session = AiohttpSession(api=api_server)
    from rich_ui import format_outgoing
    session.middleware(format_outgoing)
    bot = Bot(token=token, session=session)
    dispatcher = DurableDispatcher(allowed_user_ids, refresh_keyboards=True)
    dispatcher.include_router(identity_ui.router)
    dispatcher.include_router(conference_ui.router)
    dispatcher.include_router(telemost_ui.router)
    dispatcher.include_router(zoom_ui.router)
    dispatcher.include_router(router)
    dispatcher.include_router(material_router)
    worker_task = polling_task = identity_task = telemost_task = zoom_task = wiki_task = schedule_task = None
    catalogue_task = access_task = web_task = None
    bitrix_tasks = set()
    from service_runtime import Worker, supervise, telegram_worker, ShutdownSignals, wait_for_workers, publish_states
    worker_states = {}
    def launch(name, factory):
        if not worker_enabled(role,name):
            return None
        return asyncio.create_task(supervise(Worker(name, factory), worker_states), name='worker:' + name)
    shutdown = ShutdownSignals()
    shutdown.install()
    runtime_task = None
    try:
        worker_task = launch('media_processing', lambda: serve_media_jobs(bot))
        identity_task = launch('identity_updates', lambda: identity_ui.serve(bot, allowed_user_ids))
        access_task = launch('file_access', lambda: project_file_access.serve(allowed_user_ids))
        if os.getenv('WEB_STATE_PATH'):
            import web_workflow
            web_task = launch('web_commands', lambda: web_workflow.serve(worker='all' if role=='legacy' else 'commands'))
            if role=='summary':
                web_task = launch('summary_commands', lambda: web_workflow.serve(worker='summary'))
        bitrix_tasks.add(launch('protocol_delivery', lambda: bitrix_schedule.serve_protocols(sys.modules[__name__], bot, generation=role=='legacy')))
        if role=='automatic':
            bitrix_tasks.add(launch('automatic_protocols', lambda: automatic_summary.serve(sys.modules[__name__],bot)))
        if telemost_enabled and role not in {'telegram','summary','automatic'}:
            telemost_task = launch('telemost_results', lambda: telemost_jobs.serve(bot, allowed_user_ids))
            schedule_task = launch('telemost_calendar', lambda: telemost_schedule.serve(allowed_user_ids))
            if bitrix_schedule.enabled():
                import bitrix_self
                bitrix_self.initialize()
                bitrix_tasks.add(launch('bitrix_calendar', lambda: bitrix_schedule.serve_schedule(allowed_user_ids)))
                bitrix_tasks.add(launch('bitrix_inbox', lambda: bitrix_self.serve(allowed_user_ids)))
                bitrix_tasks.add(launch('bitrix_files', lambda: bitrix_self.serve_files(allowed_user_ids)))
        if zoom_enabled:
            zoom_task = launch('zoom_results', lambda: zoom_jobs.serve(bot, allowed_user_ids))
        if role in {'legacy','telegram'}:
            # Optional Telegram menu setup must not delay calendar/recording workers.
            try:
                async with asyncio.timeout(15):
                    await configure_chat_menu(bot, "", allowed_user_ids(), telegram_only=True)
                    commands = chat_commands(telemost_enabled=telemost_enabled, zoom_enabled=zoom_enabled,
                                             cabinet_enabled=False)
                    await bot.set_my_commands(commands)
                    from admin_login import admins
                    for user in allowed_user_ids():
                        try:
                            scope = BotCommandScopeChat(chat_id=user)
                            if user in admins():
                                await bot.set_my_commands(commands + [BotCommand(command="admin", description="Заявки на вход")],
                                                          scope=scope)
                            else:
                                await bot.delete_my_commands(scope=scope)
                        except Exception as exc:
                            logging.warning("Could not update private command menu (%s)", type(exc).__name__)
            except Exception as exc:
                logging.warning("Telegram menu setup deferred (%s)", type(exc).__name__)
        polling_task = launch('telegram_polling', telegram_worker(dispatcher, bot))
        runtime_task = launch('runtime_status', lambda: publish_states(worker_states))
        tasks = {worker_task, polling_task, identity_task, access_task} | bitrix_tasks | ({web_task} if web_task is not None else set())
        if telemost_task is not None:
            tasks.update((telemost_task, schedule_task))
        if zoom_task is not None:
            tasks.add(zoom_task)
        tasks.add(runtime_task)
        tasks.discard(None)
        await wait_for_workers(tasks, shutdown.event)
    finally:
        tasks = [task for task in (worker_task, polling_task, identity_task, telemost_task, schedule_task, zoom_task, wiki_task, catalogue_task, access_task, web_task)
                 if task is not None]
        tasks.extend(task for task in bitrix_tasks if task is not None)
        if runtime_task is not None: tasks.append(runtime_task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
        try:
            await bot.session.close()
        finally:
            shutdown.close()


async def main() -> None:
    from bot_lock import exclusive_state
    try:
        from service_roles import current_role
        with exclusive_state(store.database_path(), role=current_role()):
            await run()
    except Exception as exc:
        logging.error('Bot stopped (%s)',type(exc).__name__)
        raise SystemExit(1) from None


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    asyncio.run(main())
