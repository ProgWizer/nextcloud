"""Confirmed Telemost captures and atomic handoff to the existing media queue."""
import asyncio
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import time

import conference_workflow as flow
import identity
import media_jobs
import nextcloud_objects as nc
from media_limits import MediaLimits
from telemost_bridge import MAX_BYTES, MAX_SECONDS, RECORDING, directory, read_json, room_id, write_json
import workflow_store as store

KIND = "telemost_recording"
SOURCE = "telemost-recording"
PHASES = {
    "connecting": "Подключаюсь к Телемосту.",
    "waiting_admission": "Ожидаю допуска организатора.",
    "waiting_participants": "Бот в звонке. Ожидаю участника.",
    "recording": "Бот подключился. Запись идёт.",
    "saving": "Запись остановлена. Сохраняю файл.",
    "ready": "Проверяю файл и ставлю его в очередь.",
    "failed": "Запись не завершена.",
    "reconnecting": "Связь прервалась. Ожидаю восстановления; записанная часть сохраняется.",
}
REASONS = {
    "call_closed": "Телемост завершил участие бота в звонке. Полнота записи не подтверждена.",
    "removed": "Бота удалили из встречи. Сохранена запись до удаления; автоматического повторного входа нет.",
    "admission_timeout": "Телемост не подтвердил вход за две минуты.",
    "empty_meeting": "В звонке не появился другой участник.",
    "record_unavailable": "Телемост не предложил запись на компьютер.",
    "record_unconfirmed": "Телемост не подтвердил начало записи.",
    "file_unavailable": "Телемост не выдал файл записи.",
    "recording_size": "Запись превысила допустимый размер.",
    "no_audio": "В файле Телемоста нет звуковой дорожки.",
    "cancelled": "Запись отменена до начала.",
    "interrupted": "Работа Chrome прервалась.",
    "expired": "Запись не успела запуститься.",
    "access": "Доступ к проекту не подтверждён.",
    "browser": "Не удалось завершить запись в Chrome.",
    "local_audio_unavailable": "Не удалось сохранить локальный звук встречи.",
    "local_screen_unavailable": "Не удалось сохранить изображение и звук встречи.",
    "connection_lost": "Связь с Телемостом прервалась. Сохранена доступная часть.",
    "duration_limit": "Достигнут лимит длительности. Сохранена доступная часть.",
    "native_stopped": "Телемост завершил запись. Проверьте, записана ли встреча целиком.",
    "connection_gap": "Во время звонка пропадала связь; часть речи могла не записаться.",
}


# The first receipt determines where a shared run was started. Later links
# to the same run do not change its notification destination.
CABINET_ORIGIN = """COALESCE((SELECT receipt_key FROM telemost_inputs i
    WHERE i.run_id=t.id ORDER BY i.rowid LIMIT 1), '') LIKE 'miniapp:%'"""
SELF_ORIGIN = CABINET_ORIGIN.replace("'miniapp:%'", "'bitrix:self:%'")
WEB_ORIGIN = CABINET_ORIGIN.replace("'miniapp:%'", "'web:%'")
SILENT_ORIGIN = f"(({CABINET_ORIGIN}) OR ({SELF_ORIGIN}) OR ({WEB_ORIGIN}))"


def private_chat_recording(material_id):
    with store._connect() as db:
        return bool(db.execute(f"SELECT 1 FROM telemost_jobs t WHERE material_id=? AND {SELF_ORIGIN}",
                               (material_id,)).fetchone())


def initialize():
    with store._connect() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS telemost_jobs(
                id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, server TEXT NOT NULL,
                actor_uid TEXT NOT NULL, board_id INTEGER NOT NULL, project TEXT NOT NULL,
                room TEXT NOT NULL, state TEXT NOT NULL, created INTEGER NOT NULL,
                material_id TEXT UNIQUE REFERENCES materials(id), failure TEXT,
                cleaned INTEGER NOT NULL DEFAULT 0
            );
            CREATE UNIQUE INDEX IF NOT EXISTS telemost_one_room ON telemost_jobs(room)
                WHERE state IN ('queued', 'submitted');
            CREATE TABLE IF NOT EXISTS telemost_inputs(
                receipt_key TEXT PRIMARY KEY,user_id INTEGER NOT NULL,
                run_id TEXT NOT NULL REFERENCES telemost_jobs(id)
            );
        """)
        columns = {row[1] for row in db.execute("PRAGMA table_info(telemost_jobs)")}
        for name, definition in (("auto", "INTEGER NOT NULL DEFAULT 0"), ("partial", "INTEGER NOT NULL DEFAULT 0"),
                                 ("capture_reason", "TEXT"), ("status_message_id", "INTEGER"), ("last_notice", "TEXT")):
            if name not in columns:
                db.execute("ALTER TABLE telemost_jobs ADD COLUMN " + name + " " + definition)


def worker_capacity():
    path = spool() / "worker-status.json"
    try:
        status = read_json(path)
        value = status["capacity"]
        if type(value) is not int or not 1 <= value <= 12 or time.time() - status["updated_at"] > 15:
            raise ValueError()
        return value
    except (OSError, KeyError, ValueError):
        raise ValueError("Сервис записи временно недоступен. Повторите отправку ссылки через минуту.") from None


PROJECT_SETTINGS = "Транскрибатор_настройки/Справочники"
PROJECT_DICTIONARY = "Проекты.md"


def parse_project_aliases(text):
    aliases = {}
    for entry in re.findall(r"(?m)^[ \t]*[-*+][ \t]+([^\n]+)", text):
        fields = [value.strip() for value in re.split(r"[→=]", entry, maxsplit=1)]
        if len(fields) != 2 or not all(fields):
            raise ValueError("Invalid meeting project dictionary entry")
        key, value = fields
        if key in aliases and aliases[key] != value:
            raise ValueError("Conflicting meeting project dictionary entries")
        aliases[key] = value
    return aliases


async def project_aliases():
    from urllib.parse import quote

    try:
        async with asyncio.timeout(4):
            with identity.service_scope():
                service = identity.credentials()
                path = f"/remote.php/dav/files/{quote(service.uid, safe='')}/{nc._safe_path(PROJECT_SETTINGS, PROJECT_DICTIONARY)}"
                status, raw = await nc._request("GET", path, expected=(200, 404), response_limit=65536)
        return parse_project_aliases(raw.decode("utf-8-sig")) if status == 200 else {}
    except (OSError, ValueError, TimeoutError, nc.NextcloudError, identity.IdentityError):
        logging.warning("Meeting project dictionary could not be read")
        return {}


def route_project(boards, title, hint, aliases):
    def normalize(text):
        return " ".join(re.findall(r"[^\W_]+", text.casefold().replace("ё", "е")))

    def exact(label):
        return [board for board in boards if normalize(str(board.get("title") or "")) == label and label]

    prefix, sep, subject = title.partition(" — ")
    strict = exact(normalize(prefix)) if sep and subject.strip() else []
    if hint:
        selected = exact(normalize(hint))
        if len(selected) != 1 or strict and strict != selected:
            return None, title
        return selected[0], subject.strip() if strict else title
    if strict:
        return (strict[0], subject.strip()) if len(strict) == 1 else (None, title)
    normalized = normalize(title)
    matches = {normalize(project) for phrase, project in aliases.items()
               if (word := normalize(phrase)) and
               (word == normalized or " " in word and f" {word} " in f" {normalized} ")}
    if matches:
        selected = exact(next(iter(matches))) if len(matches) == 1 else []
    else:
        selected = exact(normalized)
    return (selected[0] if len(selected) == 1 else None), title


async def project_from_title(title, hint=""):
    import project_folders
    try:
        folders=await asyncio.wait_for(project_folders.catalogue(),timeout=8)
    except (TimeoutError,nc.NextcloudError):
        return None,title
    return route_project(folders,title,hint,await project_aliases())


def _save_agenda(material, text):
    text = text.strip()[:12000]
    if text:
        with store._connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS meeting_agendas(material_id TEXT PRIMARY KEY, text TEXT NOT NULL, checked_text TEXT, content_hash TEXT)")
            db.execute("INSERT OR IGNORE INTO meeting_agendas(material_id,text) VALUES(?,?)",(material,text))


async def auto_start(user, url, receipt_key=None, *, title="", bitrix_meeting=None):
    root = spool()
    room = room_id(url)
    credential = await flow.account(user)
    title = " ".join(title.split())[:160]
    if not title:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        title = 'Встреча — '+datetime.now(ZoneInfo('Europe/Moscow')).strftime('%d.%m.%Y')
    project_hint = (bitrix_meeting or {}).get("project", "")
    board, title = await project_from_title(title, project_hint)
    board_id = 0  # Folder IDs are not Deck board IDs.
    project = str(board["title"]) if board else "Встречи"
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if receipt_key:
            existing = db.execute("""SELECT j.* FROM telemost_inputs i JOIN telemost_jobs j ON j.id=i.run_id
                WHERE i.receipt_key=? AND i.user_id=? AND j.user_id=? AND j.server=? AND j.actor_uid=?""",
                (receipt_key,user,user,credential.base.rstrip("/"),credential.uid)).fetchone()
            if existing:
                return dict(existing), False
        row = db.execute("SELECT * FROM telemost_jobs WHERE room=? AND state IN ('queued','submitted')", (room,)).fetchone()
        if row:
            if bitrix_meeting and bitrix_meeting.get("self_chat"):
                raise ValueError("Эта комната уже записывается.")
            if (row["user_id"],row["server"],row["actor_uid"]) != (user,credential.base.rstrip("/"),credential.uid):
                raise ValueError("Для этой встречи запись уже запущена другим пользователем.")
            if receipt_key:
                db.execute("INSERT INTO telemost_inputs VALUES(?,?,?)", (receipt_key,user,row["id"]))
            return dict(row), False
        slots = worker_capacity()
        if db.execute("SELECT count(*) FROM telemost_jobs WHERE state IN ('queued','submitted')").fetchone()[0] >= slots:
            raise ValueError("Все записывающие боты заняты. Откройте «Активные встречи» и остановите ненужную запись.")
        ident, material, now = secrets.token_hex(16), store._id(), int(time.time())
        db.execute("""INSERT INTO materials(id,user_id,source_name,kind,status,created_at,updated_at)
                      VALUES(?,?,?,'meeting','connecting',?,?)""", (material,user,"Телемост · " + (title or project),now,now))
        db.execute("""INSERT INTO telemost_jobs(id,user_id,server,actor_uid,board_id,project,room,state,created,material_id,auto)
                      VALUES(?,?,?,?,?,?,?,'queued',?,?,1)""",
                   (ident,user,credential.base.rstrip("/"),credential.uid,board_id,project,room,now,material))
        row = dict(db.execute("SELECT * FROM telemost_jobs WHERE id=?", (ident,)).fetchone())
        if receipt_key:
            db.execute("INSERT INTO telemost_inputs VALUES(?,?,?)", (receipt_key,user,ident))
        if bitrix_meeting:
            backup = bitrix_meeting.get("backup")
            db.execute("""INSERT INTO bitrix_recording_events
                (material_id,event_id,occurrence,project_hint,backup_room,attendees_json,creator_id,notify_state)
                VALUES(?,?,?,?,?,?,?,?)""",
                       (material, bitrix_meeting["event_id"], str(bitrix_meeting["occurrence"]),
                        project_hint, room_id(backup) if backup else "", json.dumps(bitrix_meeting.get("attendees", [])),
                        bitrix_meeting.get("creator_id", ""),
                        "pending"))
            import calendar_roster
            calendar_roster.enqueue(db,material,bitrix_meeting)
    if bitrix_meeting:
        calendar_roster.flush()
    if bitrix_meeting and bitrix_meeting.get('agenda'):
        # Keep calendar metadata independent of the optional template feature.
        _save_agenda(material, bitrix_meeting['agenda'])
    publish_request(row, directory(root, ident))
    return row, True


def meeting_display(material_id, user):
    if not material_id:
        return None
    with store._connect() as db:
        row = db.execute("""SELECT m.source_name,
            CASE WHEN EXISTS (SELECT 1 FROM telemost_inputs i JOIN telemost_jobs j ON j.id=i.run_id
                    WHERE j.material_id=m.id AND i.receipt_key LIKE 'bitrix:%')
                THEN 'Битрикс24'
                WHEN EXISTS (SELECT 1 FROM telemost_inputs i JOIN telemost_jobs j ON j.id=i.run_id
                    WHERE j.material_id=m.id AND i.receipt_key LIKE 'calendar:%')
                THEN 'Nextcloud Calendar'
                ELSE 'Telegram' END AS origin
            FROM materials m WHERE m.id=? AND m.user_id=?
            AND EXISTS (SELECT 1 FROM telemost_jobs j WHERE j.material_id=m.id)""",
                         (material_id, user)).fetchone()
    if row:
        name = row["source_name"].removeprefix("Телемост · ").strip()
        return ("Телемост" if name in {"", "Входящие", "Телемост"} else name), row["origin"]


async def own_runs(user, active_only=False):
    credential = await flow.account(user)
    with store._connect() as db:
        return [dict(row) for row in db.execute("""SELECT * FROM telemost_jobs
            WHERE user_id=? AND server=? AND actor_uid=? """ +
            (" AND state IN ('queued','submitted')" if active_only else "") + " ORDER BY created DESC LIMIT 100",
            (user,credential.base.rstrip("/"),credential.uid))]


async def assign_project(user, run_id, board_id):
    import project_folders, meeting_storage
    row=await get_run(user,run_id)
    project=await project_folders.choose(board_id)
    if row['state'] in {'queued','submitted'}:
        raise ValueError('Выберите проект после завершения записи.')
    if row.get('material_id'):
        await meeting_storage.move_recording_to_project(row['material_id'],user,project['id'])
    with store._connect() as db:
        db.execute('UPDATE telemost_jobs SET board_id=0,project=?,last_notice=NULL WHERE id=?',(project['title'],run_id))
    return project


def spool():
    value = os.getenv("TELEMOST_SPOOL")
    if not value or not Path(value).is_dir():
        raise ValueError("Модуль записи Телемоста не подключён.")
    return Path(value)


def resource(room):
    return {"type": KIND, "room": room}


async def stage(user, url, board_id):
    spool()
    room = room_id(url)
    credential = await flow.account(user)
    board = await flow.project(board_id)
    value = {"room": room, "board": board, "server": credential.base.rstrip("/"), "uid": credential.uid}
    token = store.stage_object_action(user, KIND, resource(room), value)
    if not token:
        raise ValueError("Эта встреча уже ожидает подтверждения.")
    return token, board


async def confirm(user, claimed, token):
    spool()
    value = claimed["value"]
    room_id("https://telemost.yandex.ru/j/" + value["room"])
    credential = await flow.account(user)
    board = await flow.project(value["board"]["id"])
    if (claimed["resource"] != resource(value["room"]) or board != value["board"]
            or value["server"] != credential.base.rstrip("/") or value["uid"] != credential.uid):
        raise ValueError("Проект или аккаунт изменился. Откройте новый предпросмотр.")
    run = secrets.token_hex(16)
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM object_actions WHERE token=? AND user_id=? AND kind=? AND phase='running'",
                          (token, user, KIND)).fetchone():
            raise ValueError("Подтверждение истекло.")
        if db.execute("SELECT 1 FROM telemost_jobs WHERE room=? AND state IN ('queued','submitted')",
                      (value["room"],)).fetchone():
            raise ValueError("Бот уже обрабатывает эту встречу.")
        db.execute("""INSERT INTO telemost_jobs
            (id,user_id,server,actor_uid,board_id,project,room,state,created) VALUES(?,?,?,?,?,?,?,'queued',?)""",
                   (run, user, value["server"], value["uid"], board["id"], board["title"],
                    value["room"], int(time.time())))
        db.execute("UPDATE object_actions SET phase='done' WHERE token=?", (token,))
    return run


async def check_access(row):
    row = dict(row)
    credential = await flow.account(row["user_id"])
    if credential.base.rstrip("/") != row["server"] or credential.uid != row["actor_uid"]:
        raise ValueError("Доступ к записи не подтверждён.")
    if row["board_id"]:
        try:
            await flow.project(row["board_id"])
        except (ValueError, nc.NextcloudError):
            if not row.get("auto"):
                raise
            with store._connect() as db:
                db.execute("UPDATE telemost_jobs SET board_id=0,project='Входящие' WHERE id=? AND board_id=?",
                           (row["id"], row["board_id"]))


async def get_run(user, run_id):
    with store._connect() as db:
        row = db.execute("SELECT * FROM telemost_jobs WHERE id=? AND user_id=?", (run_id, user)).fetchone()
    if row is None:
        raise ValueError("Запись Телемоста недоступна.")
    await check_access(row)
    return dict(row)


def read_status(run):
    path = run / "status.json"
    return read_json(path) if path.is_file() else {}


def request_stop(row):
    """Request a stop after the caller has verified the owned run with get_run."""
    path = directory(spool(), row["id"])
    if row["state"] not in {"queued", "submitted"} or read_status(path).get("phase") in {"ready", "failed"}:
        return False
    path.mkdir(mode=0o2770, exist_ok=True)
    path.chmod(0o2770)
    write_json(path / "stop.json", {})
    return True


def fail(row, reason):
    with store._connect() as db:
        db.execute("UPDATE telemost_jobs SET state='failed',failure=? WHERE id=? AND state IN ('queued','submitted')",
                   (reason, row["id"]))
        if row.get("auto") and row["material_id"]:
            db.execute("UPDATE materials SET status='failed',failure_stage='capture' WHERE id=? AND user_id=? AND status IN ('connecting','recording')",
                       (row["material_id"],row["user_id"]))


def queue_backup(row, run, result):
    reason = result.get("reason")
    if (result.get("phase") != "failed" or reason not in
            {"admission_timeout", "guest_form", "device_state", "browser", "interrupted"}
            or not row["material_id"] or (run / "admitted").exists() or (run / "stop.json").exists()):
        return False
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='bitrix_recording_events'").fetchone():
            return False
        entry = db.execute("""SELECT e.backup_room FROM bitrix_recording_events e
            JOIN telemost_jobs j ON j.material_id=e.material_id WHERE j.id=? AND j.state='submitted'
            AND e.backup_room!='' AND e.backup_room!=j.room""", (row["id"],)).fetchone()
        if not entry:
            return False
        room = entry["backup_room"]
        if db.execute("SELECT 1 FROM telemost_jobs WHERE room=? AND state IN ('queued','submitted')",
                      (room,)).fetchone():
            return False
        ident = secrets.token_hex(16)
        db.execute("UPDATE telemost_jobs SET state='failed',failure=?,material_id=NULL WHERE id=?",
                   (reason,row["id"]))
        db.execute("""INSERT INTO telemost_jobs(id,user_id,server,actor_uid,board_id,project,room,state,created,material_id,auto)
            VALUES(?,?,?,?,?,?,?,'queued',?,?,1)""",
            (ident,row["user_id"],row["server"],row["actor_uid"],row["board_id"],row["project"],
             room,int(time.time()),row["material_id"]))
        db.execute("UPDATE telemost_inputs SET run_id=? WHERE run_id=?", (ident,row["id"]))
    return True


def is_backup(row):
    if not row["material_id"]:
        return False
    with store._connect() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='bitrix_recording_events'").fetchone():
            return False
        return bool(db.execute("SELECT 1 FROM bitrix_recording_events WHERE material_id=? AND backup_room=?",
                               (row["material_id"],row["room"])).fetchone())


def publish_request(row, run):
    import app_settings
    recording_settings=app_settings.read()['recording']
    run.mkdir(mode=0o2770, exist_ok=True)
    run.chmod(0o2770)
    request = run / "request.json"
    if not request.exists():
        write_json(request, {"url": "https://telemost.yandex.ru/j/" + row["room"], "created": row["created"],
                             "seconds": min(MAX_SECONDS, recording_settings['max_seconds']),
                             "presence_settings":{k:recording_settings[k] for k in ('wait_for_people_seconds','leave_empty_seconds')},
                             "max_bytes": min(MAX_BYTES, int(os.getenv("MAX_MEDIA_BYTES", str(MAX_BYTES))))})
    with store._connect() as db:
        db.execute("UPDATE telemost_jobs SET state='submitted' WHERE id=? AND state='queued'", (row["id"],))


def recording_size(run):
    info = (run / RECORDING).lstat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= min(
            MAX_BYTES, int(os.getenv("MAX_MEDIA_BYTES", str(MAX_BYTES)))):
        raise ValueError("Недопустимый файл записи.")
    return info.st_size


def enqueue_recording(row, run, result):
    size = recording_size(run)
    if type(result.get("size")) is not int or result["size"] != size:
        raise ValueError("Файл изменился.")
    stamp = time.strftime("%Y-%m-%d_%H-%M-%S") + "_" + row["id"][:12]
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute(f"""SELECT state, {SILENT_ORIGIN} AS cabinet
                                 FROM telemost_jobs t WHERE id=?""", (row["id"],)).fetchone()
        if not current or current["state"] != "submitted":
            return None
        name = "Телемост · " + row["project"]
        if row.get("auto"):
            saved = db.execute("SELECT source_name FROM materials WHERE id=?", (row["material_id"],)).fetchone()
            if saved and saved["source_name"]:
                name = saved["source_name"]
            try:
                metadata = read_json(run / "meeting.json")
            except (OSError, ValueError):
                metadata = {}
            title = metadata.get("title")
            if name == "Телемост · Входящие" and isinstance(title, str) and title.strip():
                name = "Телемост · " + " ".join(title.split())[:160]
        job, _ = media_jobs.enqueue(
            row["user_id"], submission_key="telemost:" + row["id"],
            chat_id=0 if current["cabinet"] or row.get("auto") else row["user_id"], file_id=SOURCE,
            file_size=size, source_name=name, kind="meeting",
            original_filename="telemost.webm", stamp=stamp, recording_target=stamp + "_telemost.webm", connection=db,
            material_id=row["material_id"] if row.get("auto") else None,
            received_at=row["created"],
            clear_input=not current["cabinet"],
        )
        db.execute("UPDATE telemost_jobs SET state='done',material_id=?,partial=?,capture_reason=? WHERE id=?",
                   (job["material_id"],int(bool(result.get("partial"))),result.get("reason"),row["id"]))
        db.execute("UPDATE materials SET source_name=?,capture_partial=?,capture_reason=? WHERE id=? AND user_id=?",
                   (name,int(bool(result.get("partial"))),result.get("reason"),job["material_id"],row["user_id"]))
    return job


async def process(row, root, allowed):
    run = directory(root, row["id"])
    result = read_status(run)
    import call_presence
    call_presence.record(row.get('material_id'),result)
    if row["user_id"] not in allowed:
        if run.is_dir():
            write_json(run / "stop.json", {})
        if not (run / "started").exists() or result.get("phase") in {"ready", "failed"}:
            fail(row, "access")
        return
    if time.time() - row["created"] > MAX_SECONDS + 420:
        if run.is_dir():
            write_json(run / "stop.json", {})
        fail(row, "expired")
        return
    with identity.acting_as(row["user_id"]):
        if row["state"] == "queued":
            await check_access(row)
            publish_request(row, run)
        elif result.get("phase") == "failed":
            fail(row, result.get("reason", "browser"))
        elif result.get("phase") == "ready":
            await check_access(row)
            return enqueue_recording(row, run, result)
        elif result.get("phase") == "recording" and row.get("auto"):
            with store._connect() as db:
                db.execute("UPDATE materials SET status='recording' WHERE id=? AND status='connecting'", (row["material_id"],))
        elif not result and time.time() - row["created"] > 300:
            write_json(run / "stop.json", {})
            fail(row, "expired")
    return None


async def serve(bot, allowed_users):
    root = spool()
    while True:
        with store._connect() as db:
            rows = [dict(row) for row in db.execute(
                "SELECT * FROM telemost_jobs WHERE state IN ('queued','submitted') ORDER BY created")]
            saved = list(db.execute("""SELECT t.id FROM telemost_jobs t JOIN materials m ON m.id=t.material_id
                JOIN media_jobs j ON j.material_id=m.id WHERE j.state='done' AND m.recording_name!=''
                AND t.cleaned=0"""))
        for row in rows:
            try:
                run = directory(root, row["id"])
                result = read_status(run)
                if row["user_id"] in allowed_users() and result.get("phase") == "failed":
                    with identity.acting_as(row["user_id"]):
                        await check_access(row)
                        switched = queue_backup(row, run, result)
                    if switched:
                        reason = REASONS.get(result.get("reason"), "Подключение не подтвердилось.")
                        if not row.get("auto") and not private_chat_recording(row["material_id"]):
                            await bot.send_message(row["user_id"],
                                f"Не удалось начать запись по первой ссылке. {reason}\nПробую вторую ссылку из описания встречи.")
                        continue
                job = await process(row, root, allowed_users())
                if job:
                    if not row.get("auto"):
                        await bot.send_message(row["user_id"], "Запись Телемоста принята. Готовый текст появится в «Моих расшифровках».")
            except media_jobs.QueueFull:
                continue
            except ValueError as error:
                logging.warning("Telemost job rejected (%s)", type(error).__name__)
                fail(row, "access")
            except Exception as error:
                logging.warning("Telemost job deferred (%s)", type(error).__name__)
        from telemost_ui import update_cards
        await update_cards(bot, allowed_users())
        for row in saved:
            try:
                run = directory(root, row["id"])
                (run / "speaker-events.jsonl").unlink(missing_ok=True)
                (run / RECORDING).unlink(missing_ok=True)
                (run / "request.json").unlink(missing_ok=True)
                with store._connect() as db:
                    db.execute("UPDATE telemost_jobs SET cleaned=1 WHERE id=?", (row["id"],))
            except OSError as error:
                logging.warning("Telemost spool cleanup deferred (%s)", type(error).__name__)
        await asyncio.sleep(3)


async def source(job):
    with store._connect() as db:
        row = db.execute("SELECT * FROM telemost_jobs WHERE material_id=? AND user_id=? AND state='done'",
                         (job["material_id"], job["user_id"])).fetchone()
    if row is None:
        raise ValueError("Запись Телемоста недоступна.")
    await check_access(row)
    return directory(spool(), row["id"])


def copy_recording(run, target, expected):
    if recording_size(run) != expected:
        raise ValueError("Запись Телемоста изменилась.")
    fd = os.open(run / RECORDING, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as source, target.open("xb") as destination:
        remaining = expected
        while remaining:
            block = source.read(min(1024 * 1024, remaining))
            if not block:
                raise ValueError("Запись Телемоста повреждена.")
            destination.write(block)
            remaining -= len(block)
        if source.read(1):
            raise ValueError("Запись Телемоста изменилась.")
