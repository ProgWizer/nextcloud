"""Owner-scoped Telegram cabinet. The HTTP listener sits behind an HTTPS proxy."""

import asyncio
from datetime import date, datetime, time as midnight, timedelta
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import tempfile
import time
from urllib.parse import parse_qsl, quote, unquote, urlsplit

from aiohttp import web

import display_dates
import identity
import local_protocol
import material_ui as ui
import media_jobs
import miniapp_uploads as uploads
from media_limits import MediaLimits, safe_filename
import telemost_jobs
from telemost_bridge import directory, room_id
import workflow_store as store
from miniapp_tools import CabinetTools


ASSETS = Path(__file__).with_name("miniapp")
ACTIVE_STATES = {
    "received", "queued", "connecting", "recording", "saving_recording",
    "transcribing", "checking", "saving", "review_queued", "rechecking",
}
MATERIAL_ID = re.compile(r"[A-Za-z0-9_-]{12}")
REQUEST_ID = re.compile(r"[0-9a-f]{32}")
AUTH_MAX_AGE = 4 * 3600
PROTOCOL_EDIT_BYTES = 8 * local_protocol.MAX_TEXT


def verify_init_data(value, token, now=None):
    """Use Telegram's signed ID only after checking freshness and the HMAC."""
    try:
        if not value or len(value) > 8192:
            return None
        pairs = parse_qsl(value, keep_blank_values=True, strict_parsing=True, max_num_fields=24)
        fields = dict(pairs)
        if len(pairs) != len(fields):
            return None
        signature = fields.pop("hash")
        if not re.fullmatch(r"[a-f0-9]{64}", signature):
            return None
        check = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
        key = hmac.digest(b"WebAppData", token.encode(), "sha256")
        expected = hmac.new(key, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            return None
        age = (time.time() if now is None else now) - int(fields["auth_date"])
        user = json.loads(fields["user"])["id"]
        if -30 <= age <= AUTH_MAX_AGE and type(user) is int and 0 < user < 2**52:
            return user
    except (ValueError, TypeError, KeyError, OverflowError):
        pass
    return None


def fail(status, message):
    return web.json_response({"error": message}, status=status)


def metadata(row):
    stamp = row["stamp"]
    moment = datetime.fromtimestamp(stamp, display_dates.zone())
    source = row["file_id"] or ""
    if row["call_start"]:
        date_label = "Начало встречи"
    elif source == telemost_jobs.SOURCE or row["telemost_id"]:
        date_label = "Запрошена запись"
    elif source.startswith(uploads.PREFIX) or row["submission_key"].startswith("telegram:"):
        date_label = "Загружено"
    else:
        date_label = "Добавлено"
    status = row["status"]
    return {
        "id": row["id"], "title": row["source_name"], "date": moment.date().isoformat(),
        "time": moment.strftime("%H:%M"), "date_label": date_label,
        "status": "Готово" if status == "passed" else
                  "Нужна проверка" if status in {"review", "flagged"} else
                  ui.STATUS_LABELS.get(status, "Сохранено"),
        "state": "active" if status in ACTIVE_STATES else
                 "ready" if status == "passed" else "attention",
        "partial": bool(row["capture_partial"]), "duration": row["duration"],
        "has_protocol": bool(row["has_protocol"]),
    }


def recording_rows(user, where, params, *, detail=False, limit=26):
    with store._connect() as db:
        db.create_function("fold", 1, str.casefold, deterministic=True)
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        has_talk = {"conference_sessions", "conference_imports"} <= tables
        talk = """LEFT JOIN conference_imports i ON i.material_id=m.id
                  LEFT JOIN conference_sessions s ON s.id=i.session_id AND s.user_id=m.user_id
                  AND s.server=i.server AND s.actor_uid=i.actor_uid""" if has_talk else ""
        call_start = "NULLIF(s.call_start,0)" if has_talk else "NULL"
        has_telemost = "telemost_jobs" in tables
        telemost = ("LEFT JOIN telemost_jobs t ON t.material_id=m.id AND t.user_id=m.user_id"
                    if has_telemost else "")
        telemost_id = "t.id" if has_telemost else "NULL"
        extra = (",m.kind,m.checked_text,m.protocol_text,m.generation_state,m.failure_stage,m.policy_hash,m.generation_nonce,"
                 "length(m.raw_text) AS has_raw_text,m.recording_name"
                 if detail else "")
        return db.execute(f"""WITH owned AS (
            SELECT m.id,m.rowid AS sequence,m.source_name,m.status,m.duration,m.capture_partial,
                   m.status='passed' AND length(m.protocol_text)>0 AS has_protocol,
                   j.file_id,COALESCE(j.submission_key,'') AS submission_key,
                   {telemost_id} AS telemost_id,{call_start} AS call_start,
                   COALESCE({call_start},m.created_at) AS stamp {extra}
            FROM materials m LEFT JOIN media_jobs j ON j.material_id=m.id AND j.user_id=m.user_id
            {talk} {telemost} WHERE m.user_id=? AND m.kind='meeting')
            SELECT * FROM owned WHERE {where} ORDER BY stamp DESC,sequence DESC LIMIT ?""",
            (user, *params, limit)).fetchall()


def day_start(day):
    return int(datetime.combine(day, midnight.min, display_dates.zone()).timestamp())


def active_recordings(user, enabled):
    if not enabled:
        return []
    binding = identity.binding(user)
    with store._connect() as db:
        rows = db.execute("""SELECT id,project,room,created,material_id FROM telemost_jobs
            WHERE user_id=? AND server=? AND actor_uid=? AND state IN ('queued','submitted')
            ORDER BY created DESC,rowid DESC""", (user, binding["server"].rstrip("/"), binding["uid"])).fetchall()
    spool = telemost_jobs.spool()
    result = []
    for row in rows:
        path = directory(spool, row["id"])
        phase = telemost_jobs.read_status(path).get("phase")
        stopping = (path / "stop.json").is_file()
        result.append({
            "id": row["id"], "title": "Телемост · " + (row["project"] if row["project"] != "Входящие" else row["room"][-4:]),
            "time": display_dates.moment(row["created"]), "material": row["material_id"],
            "status": "Останавливаю запись" if stopping and phase not in {"ready", "failed"} else
                      telemost_jobs.PHASES.get(phase, "Ожидает подключения"),
            "can_stop": not stopping and phase not in {"ready", "failed"},
        })
    return result


def create_app(token, allowed_users, bot_username, extensions, telemost_enabled, dispatcher=None, zoom_enabled=False):
    max_bytes = int(os.getenv("MAX_MEDIA_BYTES", str(500 * 1024 * 1024)))
    chat_url = f"https://t.me/{bot_username}"
    in_flight = {}
    downloads = set()
    cabinet_tools = CabinetTools(token, dispatcher, telemost_enabled, zoom_enabled) if dispatcher else None

    def session_response(linked):
        return web.json_response({
            "linked": linked, "chat_url": chat_url, "time_zone": display_dates.zone().key,
            "max_bytes": max_bytes, "extensions": sorted(extensions), "telemost": telemost_enabled,
            "office": cabinet_tools is not None, "zoom": zoom_enabled,
        })

    @web.middleware
    async def protect(request, handler):
        try:
            if not request.path.startswith("/miniapp/api/"):
                response = await handler(request)
            else:
                authorization = request.headers.get("Authorization", "")
                user = verify_init_data(authorization.removeprefix("tma "), token) if authorization.startswith("tma ") else None
                if user is None:
                    response = fail(401, "Откройте кабинет заново из чата с ботом.")
                elif user not in allowed_users():
                    response = fail(403, "Попросите администратора дать вам доступ к боту.")
                else:
                    with identity.acting_as(user):
                        if request.path == "/miniapp/api/account" and cabinet_tools is not None:
                            response = await handler(request)
                        else:
                            binding = identity.binding(user)
                            try:
                                await identity.validate_current()
                                linked = bool(binding and identity.binding(user) == binding)
                            except Exception as error:
                                logging.info("Mini App account unavailable (%s)", type(error).__name__)
                                linked = False
                            if not linked:
                                if request.path == "/miniapp/api/session" and request.method in {"GET", "HEAD"}:
                                    response = session_response(False)
                                else:
                                    response = fail(403, "Подключите или проверьте личный Nextcloud.")
                            else:
                                response = await handler(request)
        except web.HTTPException as error:
            response = fail(error.status, "Запрос не удалось выполнить.")
        except (ConnectionResetError, asyncio.TimeoutError):
            response = fail(408, "Соединение прервалось. Повторите действие.")
        except Exception as error:
            logging.warning("Mini App request failed (%s)", type(error).__name__)
            response = fail(503, "Сервис временно недоступен. Попробуйте ещё раз.")
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'self' https://telegram.org; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'none'; "
            "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org"
        )
        return response

    async def asset(request):
        return web.FileResponse(ASSETS / (request.match_info.get("name") or "index.html"))

    async def session(request):
        return session_response(True)

    async def office(request):
        try:
            body = bytearray()
            async for chunk in request.content.iter_chunked(4096):
                body.extend(chunk)
                if len(body) > PROTOCOL_EDIT_BYTES:
                    return fail(413, "В запросе слишком много текста.")
            data = json.loads(body.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError
            for value in data.values():
                if isinstance(value, str):
                    value.encode("utf-8")
        except (UnicodeError, ValueError, RecursionError):
            return fail(400, "Не удалось прочитать запрос.")
        try:
            result = await cabinet_tools.run(identity.actor_id(), data,
                                             account=request.path == "/miniapp/api/account")
        except ValueError as error:
            return fail(409, str(error))
        if result.document:
            return web.Response(body=result.document.data, content_type="application/octet-stream",
                                headers={"Content-Disposition": "attachment",
                                         "X-Cabinet-Filename": quote(result.document.filename, safe="")})
        return web.json_response({"messages": result.messages, "input_key": result.input_key,
                                  "input_limit": result.input_limit})

    async def archive(request):
        query = request.query
        text = query.get("q", "").strip()[:120].casefold()
        conditions = ["instr(fold(source_name),?) > 0" if text else "1"]
        values = [text] if text else []
        cursor = query.get("cursor", "")
        if cursor:
            if not re.fullmatch(r"\d{1,12}\.\d{1,18}", cursor):
                return fail(400, "Обновите список расшифровок.")
            stamp, sequence = (int(value) for value in cursor.split("."))
            conditions.append("(stamp,sequence) < (?,?)")
            values.extend((stamp, sequence))
        try:
            for name, operator in (("from", ">="), ("to", "<")):
                if query.get(name):
                    day = date.fromisoformat(query[name])
                    if name == "to":
                        day += timedelta(days=1)
                    conditions.append(f"stamp {operator} ?")
                    values.append(day_start(day))
        except (ValueError, OverflowError, OSError):
            return fail(400, "Проверьте даты периода.")
        rows = recording_rows(identity.actor_id(), " AND ".join(conditions), values)
        next_page = f"{rows[24]['stamp']}.{rows[24]['sequence']}" if len(rows) > 25 else None
        return web.json_response({"items": [metadata(row) for row in rows[:25]], "next": next_page})

    async def meeting_report(request):
        today = datetime.now(display_dates.zone()).date()
        try:
            first = date.fromisoformat(request.query.get("from", (today - timedelta(days=6)).isoformat()))
            last = date.fromisoformat(request.query.get("to", today.isoformat()))
            if not 0 <= (last - first).days < 92:
                raise ValueError()
            bounds = day_start(first), day_start(last + timedelta(days=1))
        except (ValueError, OverflowError, OSError):
            return fail(400, "Выберите период не больше 92 дней. Начало должно быть раньше окончания или совпадать с ним.")
        rows = recording_rows(identity.actor_id(), "stamp>=? AND stamp<?", bounds, limit=1001)
        if len(rows) > 1000:
            return fail(400, "За этот период больше 1000 встреч. Сократите период отчёта.")
        items = [metadata(row) for row in rows]
        return web.json_response({"from": first.isoformat(), "to": last.isoformat(), "items": items})

    async def detail(request):
        ident = request.match_info["id"]
        rows = recording_rows(identity.actor_id(), "id=?", (ident,), detail=True, limit=1)
        if not rows:
            return fail(404, "Эта встреча недоступна.")
        row = dict(rows[0])
        result = metadata(row)
        text = row["checked_text"] if row["status"] == "passed" else ""
        marker = "## Текст с таймкодами"
        result["text"] = text.split(marker, 1)[-1].strip() if marker in text else text
        result["protocol"] = row["protocol_text"] if row["status"] == "passed" else ""
        result["protocol_version"] = (local_protocol.version(result["protocol"])
                                      if result["protocol"] and row["kind"] == "meeting"
                                      and row["generation_state"] != "generating" else None)
        result["protocol_state"] = local_protocol.state(row)
        result["original_text"] = bool(row["has_raw_text"])
        result["original_recording"] = bool(row["recording_name"] or uploads.original(ident, identity.actor_id()))
        result["chat_url"] = chat_url + "?start=cabinet-record_" + ident
        return web.json_response(result)

    async def source_file(request):
        import nextcloud_objects

        user = identity.actor_id()
        ident, kind = request.match_info["id"], request.match_info["kind"]
        item = store.get_material(ident, user)
        if not item or item["kind"] != "meeting":
            return fail(404, "Эта встреча недоступна.")
        if kind == "text":
            if not item["raw_text"]:
                return fail(404, "Исходная расшифровка недоступна.")
            filename = safe_filename(Path(item["source_name"]).stem + "_исходная_расшифровка.txt")
            return web.Response(body=item["raw_text"].encode("utf-8"), content_type="text/plain",
                                headers={"X-Cabinet-Filename": quote(filename, safe=""), "Content-Disposition": "attachment"})
        if user in downloads or len(downloads) >= 2:
            return fail(409, "Дождитесь окончания текущего скачивания.")
        recording = item["recording_name"]
        uploaded = uploads.original(ident, user) if not recording else None
        if not recording and not uploaded:
            return fail(404, "Исходная запись недоступна в кабинете.")
        downloads.add(user)
        binding = identity.binding(user)
        try:
            with tempfile.TemporaryDirectory(prefix="cabinet-recording-") as temporary:
                destination = Path(temporary) / "recording"
                if recording:
                    await nextcloud_objects.download_recording(recording, destination)
                else:
                    await asyncio.to_thread(uploads.copy, uploaded, destination)
                filename = safe_filename(recording or uploaded["original_filename"])
                await identity.validate_current()
                if binding != identity.binding(user):
                    return fail(403, "Личный аккаунт изменился. Откройте встречу заново.")
                # FileResponse streams after the handler returns. Keep the private
                # temporary file open until this response has finished instead.
                response = web.StreamResponse(headers={
                    "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                    "Content-Type": "application/octet-stream", "Content-Disposition": "attachment",
                    "X-Cabinet-Filename": quote(filename, safe=""), "Content-Length": str(destination.stat().st_size),
                })
                await response.prepare(request)
                with destination.open("rb") as stream:
                    while chunk := await asyncio.to_thread(stream.read, 1024 * 1024):
                        await response.write(chunk)
                await response.write_eof()
                return response
        finally:
            downloads.discard(user)

    async def prepare_protocol(request):
        state = local_protocol.enqueue(identity.actor_id(), request.match_info["id"])
        if state in {"queued", "running", "done"}:
            return web.json_response({"state": state}, status=200 if state == "done" else 202)
        if state == "missing":
            return fail(404, "Эта встреча недоступна.")
        if state == "busy":
            return fail(409, "Дождитесь готовности предыдущего протокола.")
        if state == "too-long":
            return fail(409, "Расшифровка слишком длинная для локального протокола.")
        return fail(409, "Локальный протокол сейчас недоступен для этой встречи.")

    async def edit_protocol(request):
        try:
            body = bytearray()
            async for chunk in request.content.iter_chunked(8192):
                body.extend(chunk)
                if len(body) > PROTOCOL_EDIT_BYTES:
                    return fail(413, "Протокол слишком длинный.")
            data = json.loads(body.decode("utf-8"))
            version, text = data.get("version"), data.get("text")
            if (not isinstance(version, str) or not re.fullmatch(r"[0-9a-f]{64}", version)
                    or not isinstance(text, str) or not text.strip() or "\0" in text):
                return fail(400, "Введите текст протокола.")
            if len(text) > local_protocol.MAX_TEXT:
                return fail(413, "В протоколе может быть до 100 000 символов.")
            text.encode("utf-8")
        except (AttributeError, UnicodeError, ValueError, RecursionError):
            return fail(400, "Не удалось прочитать текст протокола.")
        state = local_protocol.save_edit(identity.actor_id(), request.match_info["id"], version, text)
        if state == "missing":
            return fail(404, "Эта встреча недоступна.")
        if state == "conflict":
            return fail(409, "Протокол уже изменился. Ваш текст сохранён в поле. Скопируйте правки, чтобы сверить их с текущей версией.")
        if state == "unavailable":
            return fail(409, "Этот протокол сейчас недоступен для редактирования.")
        import protocol_storage
        cloud_saved = await protocol_storage.sync_one(request.match_info["id"], identity.actor_id())
        return web.json_response({"text": text, "version": local_protocol.version(text), "cloud_saved": cloud_saved})

    async def active(request):
        user = identity.actor_id()
        captures = active_recordings(user, telemost_enabled)
        captured_ids = {row["material"] for row in captures}
        placeholders = ",".join("?" for _ in ACTIVE_STATES)
        processing = recording_rows(user, f"status IN ({placeholders})", tuple(ACTIVE_STATES))
        return web.json_response({"items": captures, "processing": [
            metadata(row) for row in processing if row["id"] not in captured_ids]})

    async def start(request):
        if not telemost_enabled:
            return fail(503, "Запись по ссылке сейчас недоступна.")
        user = identity.actor_id()
        try:
            if not request.content_length or request.content_length > 4096:
                raise ValueError()
            value = await request.json()
            url = value["url"].strip()
            key = value["key"]
            if not REQUEST_ID.fullmatch(key):
                raise ValueError()
        except (ValueError, TypeError, KeyError, AttributeError):
            return fail(400, "Повторите запуск записи.")
        try:
            parsed = urlsplit(url)
            if parsed.scheme != "https" or parsed.netloc != "telemost.yandex.ru":
                raise ValueError("Вставьте ссылку на встречу в Телемосте.")
            invite = f"https://telemost.yandex.ru{parsed.path}"
            room = room_id(invite)
            row, _ = await telemost_jobs.auto_start(user, invite, f"miniapp:{user}:{key}:{room}")
        except ValueError as error:
            return fail(409, str(error))
        return web.json_response({"id": row["id"], "material": row["material_id"]})

    async def stop(request):
        if not telemost_enabled:
            return fail(503, "Управление записями сейчас недоступно.")
        try:
            row = await telemost_jobs.get_run(identity.actor_id(), request.match_info["id"])
            stopped = telemost_jobs.request_stop(row)
        except ValueError:
            return fail(404, "Эта запись недоступна.")
        return web.json_response({"stopping": stopped})

    async def upload(request):
        user = identity.actor_id()
        ident = request.headers.get("Idempotency-Key", "")
        filename = unquote(request.headers.get("X-Recording-Name", "")).replace("\\", "/").rsplit("/", 1)[-1]
        size = request.content_length
        kind = request.headers.get("X-Recording-Kind", "meeting")
        if kind not in {"meeting", "voice_card"}:
            return fail(400, "Выберите, что сделать из записи.")
        if (not REQUEST_ID.fullmatch(ident) or len(filename) > 255 or
                any(ord(char) < 32 or ord(char) == 127 for char in filename)):
            return fail(400, "Проверьте имя файла и повторите загрузку.")
        if Path(filename).suffix.lower() not in extensions:
            return fail(400, "Выберите аудио- или видеофайл поддерживаемого формата.")
        if not size or size > max_bytes:
            return fail(413, f"Выберите файл размером до {max_bytes // 1024**2} МБ.")
        key = f"miniapp:{user}:{ident}"
        previous = media_jobs.by_submission_key(user, key)
        if previous:
            material = store.get_material(previous["material_id"], user)
            if not material or material["kind"] != kind:
                return fail(409, "Выберите файл заново, чтобы изменить вид обработки.")
            return web.json_response({"material": previous["material_id"]})
        if user in in_flight or len(in_flight) >= 2:
            return fail(409, "Уже идёт загрузка. Повторите через минуту.")
        folder = uploads.root()
        path = folder / secrets.token_hex(16)
        partial = path.with_suffix(".part")
        try:
            if shutil.disk_usage(folder).free - sum(in_flight.values()) - size < MediaLimits.from_env().reserve_bytes:
                return fail(507, "На сервере пока мало места. Повторите позже.")
            in_flight[user] = size
            before = identity.binding(user)
            total = 0
            with partial.open("xb") as output:
                async with asyncio.timeout(1800):
                    async for chunk in request.content.iter_chunked(256 * 1024):
                        total += len(chunk)
                        if total > size:
                            return fail(413, "Размер файла изменился. Выберите его заново.")
                        output.write(chunk)
                output.flush()
                os.fsync(output.fileno())
            if total != size:
                return fail(400, "Файл загрузился не полностью. Повторите отправку.")
            if identity.binding(user) != before:
                return fail(403, "Подключение изменилось. Откройте кабинет заново.")
            partial.replace(path)
            if hasattr(os, "O_DIRECTORY"):
                descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            try:
                job, created = uploads.enqueue(user, key, filename, size, path, kind=kind)
            except media_jobs.QueueFull:
                return fail(409, "Ваша очередь заполнена. Дождитесь обработки записей.")
            return web.json_response({"material": job["material_id"]}, status=201 if created else 200)
        finally:
            in_flight.pop(user, None)
            partial.unlink(missing_ok=True)
            if path.is_file():
                saved = media_jobs.by_submission_key(user, key)
                if not saved or saved["file_id"] != uploads.PREFIX + path.name:
                    path.unlink(missing_ok=True)

    app = web.Application(middlewares=[protect], client_max_size=max(max_bytes, 4096))
    app.add_routes([
        web.get("/miniapp/", asset),
        web.get(r"/miniapp/{name:app\.js|app\.css}", asset),
        web.get("/miniapp/api/session", session),
        web.get("/miniapp/api/archive", archive),
        web.get("/miniapp/api/meeting-report", meeting_report),
        web.get("/miniapp/api/record/{id:" + MATERIAL_ID.pattern + "}", detail),
        web.post("/miniapp/api/record/{id:" + MATERIAL_ID.pattern + "}/protocol", prepare_protocol),
        web.put("/miniapp/api/record/{id:" + MATERIAL_ID.pattern + "}/protocol", edit_protocol),
        web.get("/miniapp/api/record/{id:" + MATERIAL_ID.pattern + "}/files/{kind:text|recording}", source_file,
                allow_head=False),
        web.get("/miniapp/api/active", active),
        web.post("/miniapp/api/start", start),
        web.post("/miniapp/api/stop/{id:[a-f0-9]{32}}", stop),
        web.post("/miniapp/api/upload", upload),
    ])
    if cabinet_tools:
        app.router.add_post("/miniapp/api/office", office)
        app.router.add_post("/miniapp/api/account", office)
    return app


async def listen(token, allowed_users, bot_username, extensions, telemost_enabled, dispatcher=None, zoom_enabled=False):
    uploads.prune()
    app = create_app(token, allowed_users, bot_username, extensions, telemost_enabled, dispatcher, zoom_enabled)
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=10)
    try:
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", 8091).start()
    except BaseException:
        await runner.cleanup()
        raise
    return runner
