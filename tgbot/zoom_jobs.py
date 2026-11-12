"""Authorize Zoom captures and hand completed recordings to the media queue."""

import asyncio
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import stat
import time
from urllib.parse import urlsplit

import conference_workflow as flow
import identity
import media_jobs
from media_limits import MediaLimits, positive
from telemost_bridge import directory, read_json, write_json
import workflow_store as store
from zoom_rtms import RATE, StreamError
from zoom_worker import MAX_FRAMES, MAX_SECONDS, MEETING_ID, RECORDING, WAIT_SECONDS, ZOOM_ID

KIND = "zoom_recording"
SOURCE = "zoom-rtms"
ERRORS = {
    "access": "Личный аккаунт или доступ к проекту не подтверждён.",
    "expired": "Zoom не прислал подтверждение запуска потока. Проверьте разрешение организатора.",
    "cancelled": "Запрос записи отменён.",
    "revoked": "Zoom отозвал доступ к записи.",
    "no_audio": "Zoom не передал звук.",
    "limit": "Запись превысила допустимый объём или длительность.",
    "interrupted": "Поток Zoom прервался. Запись не передана в обработку.",
    "connection": "Не удалось завершить получение звука Zoom.",
    "handshake": "Zoom отклонил подключение к RTMS. Проверьте настройки приложения.",
    "audio_scope": "Приложение Zoom не получило доступ к аудио.",
    "audio_format": "Zoom вернул неподдерживаемый формат аудио.",
}


def spool():
    value = os.getenv("ZOOM_SPOOL")
    if not value or not Path(value).is_dir():
        raise ValueError("Интеграция Zoom ещё не подключена.")
    return Path(value)


def meeting_id(link):
    if len(link) <= 2048 and not any(ord(ch) <= 32 or ch == "\\" for ch in link):
        try:
            url = urlsplit(link)
            match = re.fullmatch(r"/j/([0-9]{9,11})/?", url.path)
            if (match and url.scheme == "https" and url.hostname
                    and (url.hostname == "zoom.us" or url.hostname.endswith(".zoom.us"))
                    and url.username is None and url.password is None and url.port in (None, 443)
                    and not url.fragment):
                return match.group(1)
        except ValueError:
            pass
    raise ValueError("Нужна ссылка на встречу Zoom вида https://zoom.us/j/…")


def operator(user):
    try:
        values = json.loads(os.getenv("ZOOM_OPERATORS", "{}"))
    except ValueError as exc:
        raise ValueError("Список пользователей Zoom настроен неверно.") from exc
    if isinstance(values, dict):
        value = values.get(str(user))
        if isinstance(value, str) and ZOOM_ID.fullmatch(value) and list(values.values()).count(value) == 1:
            return value
    raise ValueError("Администратор ещё не связал ваш Telegram с пользователем Zoom.")


def initialize():
    with store._connect() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS zoom_jobs (
                id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, server TEXT NOT NULL,
                actor_uid TEXT NOT NULL, board_id INTEGER NOT NULL, project TEXT NOT NULL,
                meeting TEXT NOT NULL, operator TEXT NOT NULL, created_ms INTEGER NOT NULL,
                state TEXT NOT NULL, failure TEXT, sha256 TEXT,
                material_id TEXT UNIQUE REFERENCES materials(id), cleaned INTEGER NOT NULL DEFAULT 0
            );
            CREATE UNIQUE INDEX IF NOT EXISTS zoom_one_meeting ON zoom_jobs(meeting) WHERE state='waiting';
        """)
        if "cabinet" not in {row[1] for row in db.execute("PRAGMA table_info(zoom_jobs)")}:
            db.execute("ALTER TABLE zoom_jobs ADD COLUMN cabinet INTEGER NOT NULL DEFAULT 0")
        db.execute("UPDATE object_actions SET phase='cancelled' WHERE kind=? AND phase IN ('running','attention')",
                   (KIND,))


def resource(meeting):
    return {"type": KIND, "meeting": meeting}


async def stage(user, meeting, board_id):
    spool()
    zoom_user = operator(user)
    if not MEETING_ID.fullmatch(meeting):
        raise ValueError("Недопустимый номер встречи Zoom.")
    account = await flow.account(user)
    board = await flow.project(board_id)
    value = {"meeting": meeting, "operator": zoom_user, "board": board,
             "server": account.base.rstrip("/"), "uid": account.uid}
    token = store.stage_object_action(user, KIND, resource(meeting), value)
    if not token:
        raise ValueError("Эта встреча уже ожидает подтверждения.")
    return token, board


async def confirm(user, claimed, token, *, cabinet=False):
    spool()
    value = claimed["value"]
    account = await flow.account(user)
    board = await flow.project(value["board"]["id"])
    if (claimed["resource"] != resource(value["meeting"]) or not MEETING_ID.fullmatch(value["meeting"])
            or value["operator"] != operator(user) or value["board"] != board
            or value["server"] != account.base.rstrip("/") or value["uid"] != account.uid):
        raise ValueError("Аккаунт или проект изменился. Откройте новый предпросмотр.")
    run_id = secrets.token_hex(16)
    now = int(time.time() * 1000)
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("""SELECT 1 FROM object_actions
            WHERE token=? AND user_id=? AND kind=? AND phase='running'""", (token, user, KIND)).fetchone():
            raise ValueError("Подтверждение истекло.")
        if db.execute("SELECT 1 FROM zoom_jobs WHERE meeting=? AND state='waiting'", (value["meeting"],)).fetchone():
            raise ValueError("Бот уже ожидает или получает запись этой встречи.")
        db.execute("""INSERT INTO zoom_jobs
            (id,user_id,server,actor_uid,board_id,project,meeting,operator,created_ms,state,cabinet)
            VALUES(?,?,?,?,?,?,?,?,?,'waiting',?)""",
                   (run_id, user, value["server"], value["uid"], board["id"], board["title"],
                    value["meeting"], value["operator"], now, int(cabinet)))
        db.execute("UPDATE object_actions SET phase='done' WHERE token=?", (token,))
    try:
        publish_request(directory(spool(), run_id), value["meeting"], value["operator"], now)
    except (OSError, ValueError) as exc:
        logging.warning("Zoom request will be retried (%s)", type(exc).__name__)
    return run_id


async def check_access(row):
    account = await flow.account(row["user_id"])
    if (account.base.rstrip("/") != row["server"] or account.uid != row["actor_uid"]
            or operator(row["user_id"]) != row["operator"]):
        raise ValueError(ERRORS["access"])
    await flow.project(row["board_id"])


def read_status(run):
    path = run / "status.json"
    return read_json(path) if path.is_file() else {}


def max_bytes():
    return min(44 + MAX_FRAMES * 2, positive("MAX_MEDIA_BYTES", 500 * 1024 * 1024))


def publish_request(run, meeting, zoom_user, created_ms):
    frames = min(MAX_FRAMES, MediaLimits.from_env().duration_seconds * RATE, (max_bytes() - 44) // 2)
    if frames <= 0:
        raise ValueError(ERRORS["limit"])
    run.mkdir(mode=0o2770, exist_ok=True)
    run.chmod(0o2770)
    write_json(run / "request.json", {"meeting": meeting, "operator": zoom_user, "created_ms": created_ms,
               "expires_ms": created_ms + WAIT_SECONDS * 1000, "max_frames": frames})


def enqueue(row, run, result):
    try:
        info = (run / RECORDING).lstat()
    except FileNotFoundError as exc:
        raise StreamError("audio_format") from exc
    checksum = result.get("sha256")
    if (not stat.S_ISREG(info.st_mode) or not 44 < info.st_size <= max_bytes()
            or info.st_size != result.get("size") or not isinstance(checksum, str)
            or not re.fullmatch(r"[0-9a-f]{64}", checksum)):
        raise StreamError("audio_format")
    stamp = time.strftime("%Y-%m-%d_%H-%M-%S") + "_" + row["id"][:12]
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT state FROM zoom_jobs WHERE id=?", (row["id"],)).fetchone()
        if not current or current["state"] != "waiting" or (run / "cancel.json").exists():
            return None
        job, _ = media_jobs.enqueue(
            row["user_id"], submission_key="zoom:" + row["id"],
            chat_id=0 if row["cabinet"] else row["user_id"], file_id=SOURCE,
            file_size=info.st_size, source_name="Zoom · " + row["project"], kind="meeting",
            original_filename="zoom.wav", stamp=stamp, recording_target=stamp + "_zoom.wav", connection=db,
            clear_input=not row["cabinet"],
        )
        db.execute("UPDATE zoom_jobs SET state='done',sha256=?,material_id=? WHERE id=?",
                   (checksum, job["material_id"], row["id"]))
        return job


def fail(row, run, reason):
    if run.is_dir():
        write_json(run / "cancel.json", {})
    with store._connect() as db:
        db.execute("UPDATE zoom_jobs SET state='failed',failure=? WHERE id=? AND state='waiting'", (reason, row["id"]))


async def process(row, root, allowed):
    run = directory(root, row["id"])
    status = read_status(run)
    age = time.time() - row["created_ms"] / 1000
    if row["user_id"] not in allowed:
        fail(row, run, "access")
    elif status.get("phase") == "failed":
        fail(row, run, status.get("reason") or "connection")
    elif status.get("phase") == "ready":
        with identity.acting_as(row["user_id"]):
            await check_access(row)
            try:
                return enqueue(row, run, status)
            except StreamError as exc:
                fail(row, run, str(exc))
    elif age > WAIT_SECONDS + MAX_SECONDS + 60 or not status and age > WAIT_SECONDS:
        fail(row, run, "expired")
    elif not (run / "request.json").exists():
        with identity.acting_as(row["user_id"]):
            await check_access(row)
        with store._connect() as db:
            current = db.execute("SELECT state FROM zoom_jobs WHERE id=?", (row["id"],)).fetchone()
            if current is not None and current["state"] == "waiting":
                publish_request(run, row["meeting"], row["operator"], row["created_ms"])
    return None


async def serve(bot, allowed_users):
    root = spool()
    while True:
        with store._connect() as db:
            rows = [dict(row) for row in db.execute("SELECT * FROM zoom_jobs WHERE state='waiting' ORDER BY created_ms")]
            finished = [dict(row) for row in db.execute("""SELECT z.id,z.state FROM zoom_jobs z
                LEFT JOIN media_jobs j ON j.material_id=z.material_id
                WHERE z.cleaned=0 AND (z.state='failed' OR j.state='done')""")]
        for row in rows:
            try:
                job = await process(row, root, allowed_users())
                if job and job["chat_id"]:
                    await bot.send_message(row["user_id"], "Запись Zoom принята. Результат появится в «Моих материалах».")
            except media_jobs.QueueFull:
                continue
            except (ValueError, identity.IdentityError):
                try:
                    fail(row, directory(root, row["id"]), "access")
                except (OSError, ValueError) as exc:
                    logging.warning("Zoom cancellation deferred (%s)", type(exc).__name__)
            except Exception as exc:
                logging.warning("Zoom job deferred (%s)", type(exc).__name__)
        for row in finished:
            try:
                run = directory(root, row["id"])
                if read_status(run).get("phase") in {"connecting", "recording"}:
                    continue
                (run / RECORDING).unlink(missing_ok=True)
                (run / "request.json").unlink(missing_ok=True)
                with store._connect() as db:
                    db.execute("UPDATE zoom_jobs SET cleaned=1 WHERE id=?", (row["id"],))
            except (OSError, ValueError) as exc:
                logging.warning("Zoom cleanup deferred (%s)", type(exc).__name__)
        await asyncio.sleep(2)


async def own_run(user, run_id):
    run = directory(spool(), run_id)
    with store._connect() as db:
        row = db.execute("SELECT * FROM zoom_jobs WHERE user_id=? AND id=?", (user, run_id)).fetchone()
    if row is None:
        raise ValueError("Запись Zoom недоступна.")
    await check_access(row)
    return dict(row), run


async def recent(user):
    actor = await flow.account(user)
    with store._connect() as db:
        return db.execute("""SELECT id,project,created_ms FROM zoom_jobs
            WHERE user_id=? AND server=? AND actor_uid=? AND operator=?
            ORDER BY created_ms DESC LIMIT 10""",
            (user, actor.base.rstrip("/"), actor.uid, operator(user))).fetchall()


async def source(job):
    with store._connect() as db:
        row = db.execute("SELECT * FROM zoom_jobs WHERE material_id=? AND user_id=? AND state='done'",
                         (job["material_id"], job["user_id"])).fetchone()
    if row is None:
        raise ValueError("Запись Zoom недоступна.")
    await check_access(row)
    return directory(spool(), row["id"]), row["sha256"]


def copy_recording(source, target, expected):
    run, checksum = source
    fd = os.open(run / RECORDING, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    digest = hashlib.sha256()
    with os.fdopen(fd, "rb") as reader, target.open("xb") as output:
        info = os.fstat(reader.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size != expected:
            raise ValueError("Файл записи Zoom изменился.")
        for block in iter(lambda: reader.read(1024 * 1024), b""):
            expected -= len(block)
            if expected < 0:
                raise ValueError("Файл записи Zoom изменился.")
            output.write(block)
            digest.update(block)
        if expected or digest.hexdigest() != checksum:
            raise ValueError("Файл записи Zoom изменился.")
