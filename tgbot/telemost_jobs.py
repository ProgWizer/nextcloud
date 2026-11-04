"""Confirmed Telemost captures and atomic handoff to the existing media queue."""
import asyncio
import logging
import os
from pathlib import Path
import secrets
import shutil
import stat
import time

import conference_workflow as flow
import identity
import media_jobs
from media_limits import MediaLimits
from telemost_bridge import MAX_BYTES, MAX_SECONDS, RECORDING, directory, read_json, room_id, write_json
import workflow_store as store

KIND = "telemost_recording"
SOURCE = "telemost-recording"
PHASES = {
    "connecting": "Подключаюсь к Телемосту.",
    "waiting_admission": "Ожидаю допуска организатора.",
    "waiting_participants": "Бот в звонке. Ожидаю участника.",
    "recording": "Телемост записывает встречу.",
    "saving": "Сохраняю файл записи.",
    "ready": "Проверяю файл и ставлю его в очередь.",
    "failed": "Запись не завершена.",
}
REASONS = {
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
}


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
        """)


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
    credential = await flow.account(row["user_id"])
    if credential.base.rstrip("/") != row["server"] or credential.uid != row["actor_uid"]:
        raise ValueError("Доступ к записи не подтверждён.")
    await flow.project(row["board_id"])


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


def fail(row, reason):
    with store._connect() as db:
        db.execute("UPDATE telemost_jobs SET state='failed',failure=? WHERE id=? AND material_id IS NULL",
                   (reason, row["id"]))


def publish_request(row, run):
    run.mkdir(mode=0o2770, exist_ok=True)
    run.chmod(0o2770)
    request = run / "request.json"
    if not request.exists():
        write_json(request, {"url": "https://telemost.yandex.ru/j/" + row["room"], "created": row["created"],
                             "seconds": min(MAX_SECONDS, MediaLimits.from_env().duration_seconds),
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
        current = db.execute("SELECT state FROM telemost_jobs WHERE id=?", (row["id"],)).fetchone()
        if not current or current["state"] != "submitted":
            return None
        job, _ = media_jobs.enqueue(
            row["user_id"], submission_key="telemost:" + row["id"], chat_id=row["user_id"], file_id=SOURCE,
            file_size=size, source_name="Телемост · " + row["project"], kind="meeting",
            original_filename="telemost.webm", stamp=stamp, recording_target=stamp + "_telemost.webm", connection=db,
        )
        db.execute("UPDATE telemost_jobs SET state='done',material_id=? WHERE id=?",
                   (job["material_id"], row["id"]))
    return job


async def process(row, root, allowed):
    run = directory(root, row["id"])
    result = read_status(run)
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
                job = await process(row, root, allowed_users())
                if job:
                    await bot.send_message(row["user_id"], "Запись Телемоста принята. Результат появится в «Моих материалах».")
            except media_jobs.QueueFull:
                continue
            except ValueError as error:
                logging.warning("Telemost job rejected (%s)", type(error).__name__)
                fail(row, "access")
            except Exception as error:
                logging.warning("Telemost job deferred (%s)", type(error).__name__)
        for row in saved:
            try:
                run = directory(root, row["id"])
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
