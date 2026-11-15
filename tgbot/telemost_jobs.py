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
    "recording": "Записываю звук встречи локально.",
    "saving": "Сохраняю файл записи.",
    "ready": "Проверяю файл и ставлю его в очередь.",
    "failed": "Запись не завершена.",
    "reconnecting": "Связь прервалась. Ожидаю восстановления; записанная часть сохраняется.",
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


async def auto_start(user, url, receipt_key=None):
    root = spool()
    room = room_id(url)
    credential = await flow.account(user)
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
                      VALUES(?,?,?,'meeting','connecting',?,?)""", (material,user,"Телемост · Входящие",now,now))
        db.execute("""INSERT INTO telemost_jobs(id,user_id,server,actor_uid,board_id,project,room,state,created,material_id,auto)
                      VALUES(?,?,?,?,0,'Входящие',?,'queued',?,?,1)""",
                   (ident,user,credential.base.rstrip("/"),credential.uid,room,now,material))
        row = dict(db.execute("SELECT * FROM telemost_jobs WHERE id=?", (ident,)).fetchone())
        if receipt_key:
            db.execute("INSERT INTO telemost_inputs VALUES(?,?,?)", (receipt_key,user,ident))
    publish_request(row, directory(root, ident))
    return row, True


async def own_runs(user, active_only=False):
    credential = await flow.account(user)
    with store._connect() as db:
        return [dict(row) for row in db.execute("""SELECT * FROM telemost_jobs
            WHERE user_id=? AND server=? AND actor_uid=? """ +
            (" AND state IN ('queued','submitted')" if active_only else "") + " ORDER BY created DESC LIMIT 100",
            (user,credential.base.rstrip("/"),credential.uid))]


async def assign_project(user, run_id, board_id):
    row = await get_run(user,run_id)
    board = await flow.project(board_id)
    if row["state"] in {"queued","submitted"}:
        raise ValueError("Проект можно выбрать после завершения записи.")
    with store._connect() as db:
        db.execute("UPDATE telemost_jobs SET board_id=?,project=?,last_notice=NULL WHERE id=? AND user_id=?",
                   (board["id"],board["title"],run_id,user))
        if row["material_id"]:
            db.execute("UPDATE materials SET source_name=? WHERE id=? AND user_id=?",
                       ("Телемост · "+board["title"],row["material_id"],user))
    if row['material_id']:
        try:
            import meeting_storage
            import bookstack_staging
            with identity.acting_as(user):
                job = media_jobs.get(row['material_id'], user)
                if job and job['state'] == 'done':
                    await meeting_storage.finalize_project(row['material_id'], user)
                bookstack_staging.stage(row['material_id'], identity.credentials().base, int(board['id']))
        except Exception as exc:
            logging.warning('Late project storage update deferred (%s)', type(exc).__name__)
    return board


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
    if row["board_id"] and not row.get("auto"):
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
        current = db.execute(f"""SELECT state, {CABINET_ORIGIN} AS cabinet
                                 FROM telemost_jobs t WHERE id=?""", (row["id"],)).fetchone()
        if not current or current["state"] != "submitted":
            return None
        job, _ = media_jobs.enqueue(
            row["user_id"], submission_key="telemost:" + row["id"],
            chat_id=0 if current["cabinet"] else row["user_id"], file_id=SOURCE,
            file_size=size, source_name="Телемост · " + row["project"], kind="meeting",
            original_filename="telemost.webm", stamp=stamp, recording_target=stamp + "_telemost.webm", connection=db,
            material_id=row["material_id"] if row.get("auto") else None,
            received_at=row["created"],
            clear_input=not current["cabinet"],
        )
        db.execute("UPDATE telemost_jobs SET state='done',material_id=?,partial=?,capture_reason=? WHERE id=?",
                   (job["material_id"],int(bool(result.get("partial"))),result.get("reason"),row["id"]))
        db.execute("UPDATE materials SET capture_partial=?,capture_reason=? WHERE id=? AND user_id=?",
                   (int(bool(result.get("partial"))),result.get("reason"),job["material_id"],row["user_id"]))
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
