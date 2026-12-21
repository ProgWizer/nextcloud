"""Verified Telegram/Nextcloud identities and an encrypted app-password vault."""
import asyncio
import json
import os
import secrets
import sqlite3
import ssl
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlparse

import aiohttp
from cryptography.fernet import Fernet, InvalidToken

import workflow_store as store

_actor = ContextVar("nextcloud_actor", default=None)
_technical = ContextVar("nextcloud_technical", default=False)
_active_actors = {}


class IdentityError(RuntimeError):
    pass


@dataclass(frozen=True)
class Credentials:
    base: str
    uid: str
    login: str
    password: str = field(repr=False)


def initialize():
    with store._connect() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS identities (
                telegram_id INTEGER PRIMARY KEY,server TEXT NOT NULL,uid TEXT NOT NULL,
                display_name TEXT NOT NULL,secret TEXT,revision INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL,updated_at INTEGER NOT NULL,UNIQUE(server,uid)
            );
            CREATE TABLE IF NOT EXISTS identity_flows (
                id TEXT PRIMARY KEY,telegram_id INTEGER NOT NULL,chat_id INTEGER NOT NULL,
                server TEXT NOT NULL,poll_endpoint TEXT NOT NULL,poll_secret TEXT,
                login_url TEXT NOT NULL,credential_secret TEXT,uid TEXT,display_name TEXT,
                state TEXT NOT NULL DEFAULT 'pending',created_at INTEGER NOT NULL,
                next_poll INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS telegram_managed_access (telegram_id INTEGER PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS identity_revisions (
                telegram_id INTEGER PRIMARY KEY,revision INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS identity_archives (
                id INTEGER PRIMARY KEY AUTOINCREMENT,server TEXT NOT NULL,uid TEXT NOT NULL,
                released_at INTEGER NOT NULL,UNIQUE(server,uid)
            );
        """)
        db.execute("BEGIN IMMEDIATE")
        migrate_shared_bindings(db)


def migrate_shared_bindings(db):
    if any(row[1] == "shared" for row in db.execute("PRAGMA table_info(identities)")):
        return
    db.execute("""CREATE TABLE identities_new (
        telegram_id INTEGER PRIMARY KEY, server TEXT NOT NULL, uid TEXT NOT NULL,
        display_name TEXT NOT NULL, secret TEXT, revision INTEGER NOT NULL DEFAULT 1,
        status TEXT NOT NULL, updated_at INTEGER NOT NULL,
        shared INTEGER NOT NULL DEFAULT 0 CHECK(shared IN (0,1)))""")
    db.execute("""INSERT INTO identities_new
        (telegram_id,server,uid,display_name,secret,revision,status,updated_at)
        SELECT telegram_id,server,uid,display_name,secret,revision,status,updated_at FROM identities""")
    db.execute("DROP TABLE identities")
    db.execute("ALTER TABLE identities_new RENAME TO identities")
    db.execute("CREATE UNIQUE INDEX identities_personal_uid ON identities(server,uid) WHERE shared=0")


def archive_uid(uid, user, shared):
    return f"{uid}\0{user}" if shared else uid


def _key_path():
    return Path(os.getenv("IDENTITY_KEY_FILE", "/identity-secrets/vault.key"))


def initialize_key():
    path = _key_path()
    if not path.exists():
        with store._connect() as db:
            encrypted = db.execute("SELECT 1 FROM identities WHERE secret IS NOT NULL LIMIT 1").fetchone()
            pending = db.execute("SELECT 1 FROM identity_flows WHERE poll_secret IS NOT NULL OR credential_secret IS NOT NULL LIMIT 1").fetchone()
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='nextcloud_login_keys'").fetchone():
                encrypted = encrypted or db.execute("SELECT 1 FROM nextcloud_login_keys LIMIT 1").fetchone()
        if encrypted or pending:
            raise IdentityError("Отсутствует ключ сохранённых подключений. Восстановите ключ из резервной копии.")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "wb") as stream:
                stream.write(Fernet.generate_key())
                stream.flush()
                os.fsync(stream.fileno())
    _box()


def _box():
    path = _key_path()
    try:
        if os.name != "nt" and path.stat().st_mode & 0o077:
            raise IdentityError("Ключ подключений должен быть доступен только владельцу файла.")
        return Fernet(path.read_bytes().strip())
    except (OSError, ValueError) as exc:
        raise IdentityError("Не удалось открыть ключ подключений.") from exc


def seal(user, purpose, value):
    return _box().encrypt(json.dumps({"user": user, "purpose": purpose, "value": value}, ensure_ascii=False).encode()).decode()


def unseal(user, purpose, secret):
    try:
        value = json.loads(_box().decrypt(secret.encode()))
    except (InvalidToken, ValueError, TypeError, AttributeError) as exc:
        raise IdentityError("Сохранённое подключение не удалось проверить.") from exc
    if value.get("user") != user or value.get("purpose") != purpose:
        raise IdentityError("Подключение принадлежит другому пользователю.")
    return value["value"]


def verify_vault():
    """Check restored encrypted state without network calls or printing secrets."""
    _box()
    count = 0
    with store._connect() as db:
        for row in db.execute("SELECT telegram_id,secret FROM identities WHERE secret IS NOT NULL"):
            unseal(row["telegram_id"], "binding", row["secret"])
            count += 1
        for row in db.execute("SELECT * FROM identity_flows"):
            for column, purpose in (("poll_secret", "poll"), ("credential_secret", "credentials")):
                if row[column]:
                    unseal(row["telegram_id"], row["id"] + ":" + purpose, row[column])
                    count += 1
    return count


def server_url():
    value = os.getenv("NEXTCLOUD_PUBLIC_URL", "").rstrip("/")
    parsed = urlparse(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise IdentityError("Для личного подключения настройте защищённый адрес Nextcloud.")
    if ".." in parsed.path.split("/") or "\\" in value:
        raise IdentityError("Некорректный адрес Nextcloud.")
    return value


def checked_url(value, server, *, root=False):
    parsed, expected = urlparse(value), urlparse(server)
    if (parsed.scheme != "https" or parsed.netloc != expected.netloc or parsed.username or parsed.password
            or parsed.fragment or "\\" in value or ".." in parsed.path.split("/")
            or not (parsed.path == expected.path or parsed.path.startswith(expected.path.rstrip("/") + "/"))):
        raise IdentityError("Nextcloud вернул адрес другой системы. Подключение остановлено.")
    if root and value.rstrip("/") != server:
        raise IdentityError("Адрес подключаемой системы изменился.")
    return value


def _uses_private_personal_endpoint(url):
    if not url or os.getenv("NEXTCLOUD_PERSONAL_PRIVATE_TLS") != "1":
        return False
    base = os.getenv("NEXTCLOUD_BASE_URL", "").rstrip("/")
    try:
        if base != server_url() or not ip_address(urlparse(base).hostname).is_private:
            return False
        checked_url(url, base)
    except (IdentityError, ValueError):
        return False
    return True


def tls_options(*, personal=False, url=None):
    ca = os.getenv("NEXTCLOUD_CA_FILE", "").strip()
    hostname = os.getenv("NEXTCLOUD_TLS_SERVER_NAME", "").strip()
    if personal and not (ca and hostname and _uses_private_personal_endpoint(url)):
        # Verify the requested HTTPS origin independently of technical TLS.
        if not ca:
            return {"ssl": True}
        context = ssl.create_default_context()
        context.load_verify_locations(cafile=ca)
        return {"ssl": context}
    options = {"ssl": ssl.create_default_context(cafile=ca) if ca else True}
    if hostname:
        options["server_hostname"] = hostname
    return options


@contextmanager
def acting_as(user):
    user = int(user)
    task = _current_task()
    tasks = _active_actors.setdefault(user, {})
    tasks[task] = tasks.get(task, 0) + 1
    token = _actor.set(user)
    try:
        yield
    finally:
        _actor.reset(token)
        tasks[task] -= 1
        if not tasks[task]:
            del tasks[task]
        if not tasks:
            del _active_actors[user]


def _current_task():
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


def assert_idle(user):
    if any(task is not _current_task() for task in _active_actors.get(user, {})):
        raise IdentityError("Дождитесь завершения текущей обработки и повторите отвязку.")


def next_revision(db, user, current=0):
    saved = db.execute("SELECT revision FROM identity_revisions WHERE telegram_id=?", (user,)).fetchone()
    revision = max(current, saved[0] if saved else 0) + 1
    db.execute("INSERT INTO identity_revisions VALUES(?,?) ON CONFLICT(telegram_id) DO UPDATE SET revision=excluded.revision",
               (user, revision))
    return revision


@contextmanager
def service_scope():
    actor_token, token = _actor.set(None), _technical.set(True)
    try:
        yield
    finally:
        _technical.reset(token)
        _actor.reset(actor_token)


def actor_id():
    return _actor.get()


def managed_telegram_ids():
    with store._connect() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='telegram_managed_access'").fetchone():
            return set()
        return {row[0] for row in db.execute("""SELECT a.telegram_id FROM telegram_managed_access a
            JOIN identities i USING(telegram_id) WHERE i.status='active'""")}


def binding(user):
    with store._connect() as db:
        row = db.execute("SELECT telegram_id,server,uid,display_name,status,revision FROM identities WHERE telegram_id=?", (user,)).fetchone()
    return dict(row) if row else None


def managed_binding(user, revision):
    with store._connect() as db:
        row = db.execute(
            "SELECT secret FROM identities WHERE telegram_id=? AND revision=? AND status='active'",
            (user, revision),
        ).fetchone()
    return bool(row and row["secret"] and unseal(user, "binding", row["secret"]).get("managed_uid"))


def credentials():
    user = _actor.get()
    if user is None:
        if not _technical.get():
            raise IdentityError("Не определён пользователь запроса к Nextcloud.")
        base = os.getenv("NEXTCLOUD_BASE_URL", "").rstrip("/")
        login = os.getenv("NEXTCLOUD_USER", "").strip()
        uid = (os.getenv("NEXTCLOUD_SERVICE_UID") or login).strip()
        password = os.getenv("NEXTCLOUD_PASSWORD", "")
        if not base or not login or not uid or not password:
            raise IdentityError("Не настроено техническое подключение Nextcloud.")
        return Credentials(base, uid, login, password)
    with store._connect() as db:
        row = db.execute("SELECT * FROM identities WHERE telegram_id=? AND status='active'", (user,)).fetchone()
    if not row or not row["secret"]:
        raise IdentityError("Подключите личный аккаунт Nextcloud через /account.")
    if row["server"] != server_url():
        raise IdentityError("Сервер Nextcloud изменился. Проверьте подключение с администратором.")
    value = unseal(user, "binding", row["secret"])
    if value["uid"] != row["uid"] or value["server"] != row["server"]:
        raise IdentityError("Не удалось проверить владельца подключения.")
    return Credentials(row["server"], row["uid"], value["login"], value["password"])


async def request_json(method, url, *, credentials=None, data=None, expected=(200,)):
    headers = {"OCS-APIRequest": "true", "Accept": "application/json", "User-Agent": "Meeting Bot personal connection"}
    auth = aiohttp.BasicAuth(credentials.login, credentials.password, encoding="utf-8") if credentials else None
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=35, connect=10), auth=auth) as session:
        async with session.request(method, url, data=data, headers=headers, allow_redirects=False,
                                   **tls_options(personal=True, url=url)) as response:
            if response.status not in expected:
                raise IdentityError(f"Nextcloud не подтвердил запрос (HTTP {response.status}).")
            if response.status == 404:
                return None
            chunks, size = [], 0
            async for chunk in response.content.iter_chunked(8192):
                size += len(chunk)
                if size > 64_000:
                    raise IdentityError("Ответ Nextcloud слишком большой.")
                chunks.append(chunk)
            raw = b"".join(chunks)
            try:
                return json.loads(raw)
            except (ValueError, UnicodeError) as exc:
                raise IdentityError("Nextcloud вернул неожиданный ответ.") from exc


async def verify_account(credential):
    value = await request_json("GET", credential.base + "/ocs/v2.php/cloud/user?format=json", credentials=credential)
    ocs = value.get("ocs", {}) if isinstance(value, dict) else {}
    if ocs.get("meta", {}).get("statuscode") not in (100, 200) or not isinstance(ocs.get("data"), dict):
        raise IdentityError("Nextcloud не подтвердил личный аккаунт.")
    data = ocs["data"]
    uid = data.get("id")
    if not isinstance(uid, str) or not uid or len(uid) > 255 or any(ord(c) < 32 for c in uid):
        raise IdentityError("Nextcloud не вернул ID пользователя.")
    if data.get("enabled") in (False, 0, "0"):
        raise IdentityError("Аккаунт Nextcloud отключён.")
    technical = (os.getenv("NEXTCLOUD_SERVICE_UID") or os.getenv("NEXTCLOUD_USER", "")).strip()
    if uid == technical:
        raise IdentityError("Подключите личный аккаунт, а не техническую учётку бота.")
    return uid, str(data.get("displayname") or data.get("display-name") or uid)[:500]


async def validate_current():
    current = credentials()
    uid, _ = await verify_account(current)
    if uid != current.uid:
        raise IdentityError("Подключение Nextcloud больше не соответствует пользователю.")
    return current


async def revoke(credential):
    value = await request_json("DELETE", credential.base + "/ocs/v2.php/core/apppassword?format=json",
                               credentials=credential)
    if not isinstance(value, dict) or value.get("ocs", {}).get("meta", {}).get("statuscode") not in (100, 200):
        raise IdentityError("Nextcloud не подтвердил отзыв ключа приложения.")


async def start_flow(user, chat):
    server = server_url()
    value = await request_json("POST", server + "/index.php/login/v2")
    try:
        endpoint = checked_url(value["poll"]["endpoint"], server)
        login = checked_url(value["login"], server)
        token = value["poll"]["token"]
        if not isinstance(token, str) or not 16 <= len(token) <= 4096:
            raise ValueError()
    except (KeyError, TypeError, ValueError) as exc:
        raise IdentityError("Nextcloud не смог подготовить вход.") from exc
    ident = secrets.token_urlsafe(9)
    secret = seal(user, ident + ":poll", token)
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""UPDATE identity_flows SET state='cancelled',poll_secret=NULL,credential_secret=NULL
                      WHERE telegram_id=? AND state NOT IN ('done','failed','cancelled')""", (user,))
        db.execute("""INSERT INTO identity_flows
            (id,telegram_id,chat_id,server,poll_endpoint,poll_secret,login_url,created_at) VALUES(?,?,?,?,?,?,?,?)""",
                   (ident, user, chat, server, endpoint, secret, login, int(time.time())))
    return {"id": ident, "login_url": login}


def flow(ident, user):
    with store._connect() as db:
        row = db.execute("SELECT * FROM identity_flows WHERE id=? AND telegram_id=? AND created_at>=?",
                         (ident, user, int(time.time()) - 1200)).fetchone()
    return dict(row) if row else None


def expire_flows():
    with store._connect() as db:
        db.execute("""UPDATE identity_flows SET state='failed',poll_secret=NULL,credential_secret=NULL
                      WHERE created_at<? AND state NOT IN ('done','failed','cancelled')""", (int(time.time()) - 1200,))


def claim_pending():
    expire_flows()
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM identity_flows WHERE state='pending' AND next_poll<=? ORDER BY created_at LIMIT 1",
                         (int(time.time()),)).fetchone()
        if row:
            db.execute("UPDATE identity_flows SET state='polling' WHERE id=?", (row["id"],))
    return dict(row) if row else None


async def poll_once(job):
    ident, user = job["id"], job["telegram_id"]
    token = unseal(user, ident + ":poll", job["poll_secret"])
    value = await request_json("POST", checked_url(job["poll_endpoint"], server_url()), data={"token": token}, expected=(200, 404))
    if value is None:
        with store._connect() as db:
            db.execute("UPDATE identity_flows SET state='pending',next_poll=? WHERE id=? AND state='polling'",
                       (int(time.time()) + 3, ident))
        return False
    try:
        checked_url(value["server"], job["server"], root=True)
        login, password = value["loginName"], value["appPassword"]
        if not isinstance(login, str) or not login or not isinstance(password, str) or not password:
            raise ValueError()
    except (KeyError, TypeError, ValueError) as exc:
        raise IdentityError("Nextcloud не вернул ключ приложения.") from exc
    # Store the one-shot response before the next network request.
    secret = seal(user, ident + ":credentials", {"server": job["server"], "login": login, "password": password})
    with store._connect() as db:
        changed = db.execute("""UPDATE identity_flows SET credential_secret=?,poll_secret=NULL,state='verifying'
                                WHERE id=? AND state='polling'""", (secret, ident))
    return changed.rowcount == 1


async def verify_flow(job):
    if job["server"] != server_url() or not flow(job["id"], job["telegram_id"]):
        raise IdentityError("Вход истёк или сервер изменился. Начните подключение заново.")
    value = unseal(job["telegram_id"], job["id"] + ":credentials", job["credential_secret"])
    credential = Credentials(value["server"], "", value["login"], value["password"])
    uid, name = await verify_account(credential)
    with store._connect() as db:
        changed = db.execute("UPDATE identity_flows SET uid=?,display_name=?,state='preview' WHERE id=? AND state='verifying'",
                             (uid, name, job["id"]))
    return changed.rowcount == 1


async def confirm_flow(ident, user):
    job = flow(ident, user)
    if not job or job["state"] != "preview":
        raise IdentityError("Подтверждение устарело. Откройте /account.")
    if job["server"] != server_url():
        raise IdentityError("Сервер изменился. Начните подключение заново.")
    value = unseal(user, ident + ":credentials", job["credential_secret"])
    credential = Credentials(value["server"], job["uid"], value["login"], value["password"])
    uid, name = await verify_account(credential)
    if uid != job["uid"]:
        raise IdentityError("Аккаунт изменился. Подключение остановлено.")
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        changed = db.execute("""UPDATE identity_flows SET state='done',credential_secret=NULL,poll_secret=NULL
                                WHERE id=? AND telegram_id=? AND state='preview' AND created_at>=?""",
                             (ident, user, int(time.time()) - 1200))
        if changed.rowcount != 1:
            raise IdentityError("Подтверждение уже использовано.")
        return _save_binding(db, user, uid, name, value)


def _save_binding(db, user, uid, name, value, *, allow_shared_upgrade=False):
    from identity_archive import restore

    old = db.execute("SELECT uid,server,revision,shared FROM identities WHERE telegram_id=?", (user,)).fetchone()
    if old and (old["uid"] != uid or old["server"] != value["server"]):
        raise IdentityError("К Telegram уже привязан другой аккаунт. Перенос материалов требует администратора.")
    shared = bool(value.get("shared"))
    if old and bool(old["shared"]) != shared and not (allow_shared_upgrade and shared):
        raise IdentityError("Сначала отвяжите прежнее подключение.")
    if not shared and db.execute("SELECT 1 FROM identities WHERE server=? AND uid=? AND shared=1",
                                 (value["server"], uid)).fetchone():
        raise IdentityError("Подайте заявку на доступ к общей учётной записи.")
    encrypted = seal(user, "binding", value | {"uid": uid})
    try:
        restored = restore(db, user, value["server"], archive_uid(uid, user, shared))
        revision = next_revision(db, user, old["revision"] if old else 0)
        db.execute("""INSERT INTO identities(telegram_id,server,uid,display_name,secret,status,updated_at,revision,shared)
                      VALUES(?,?,?,?,?,'active',?,?,?) ON CONFLICT(telegram_id) DO UPDATE SET
                      display_name=excluded.display_name,secret=excluded.secret,status='active',
                      revision=excluded.revision,updated_at=excluded.updated_at,shared=excluded.shared""",
                   (user, value["server"], uid, name, encrypted, int(time.time()), revision, int(shared)))
    except sqlite3.IntegrityError as exc:
        raise IdentityError("Этот аккаунт уже связан с другим Telegram-пользователем.") from exc
    return restored


def disconnect(user, revision):
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        changed = db.execute("""UPDATE identities SET status='revoked',secret=NULL,revision=revision+1,updated_at=?
                             WHERE telegram_id=? AND revision=? AND status='active'""",
                          (int(time.time()), user, revision)).rowcount == 1
        if changed:
            db.execute("""UPDATE identity_flows SET state='cancelled',poll_secret=NULL,credential_secret=NULL
                          WHERE telegram_id=? AND state NOT IN ('done','failed','cancelled')""", (user,))
        return changed


def unlink(user, revision):
    """Release a verified account, keeping its local data outside any Telegram ID."""
    assert_idle(user)
    from identity_archive import release
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM identities WHERE telegram_id=? AND revision=?", (user, revision)).fetchone()
        if not row:
            return False
        release(db, user, row["server"], archive_uid(row["uid"], user, row["shared"]))
        next_revision(db, user, revision)
        db.execute("DELETE FROM telegram_managed_access WHERE telegram_id=?", (user,))
        db.execute("DELETE FROM identities WHERE telegram_id=?", (user,))
        db.execute("""UPDATE identity_flows SET state='cancelled',poll_secret=NULL,credential_secret=NULL
                      WHERE telegram_id=? AND state NOT IN ('done','failed','cancelled')""", (user,))
    return True


def fail_flow(ident):
    with store._connect() as db:
        db.execute("UPDATE identity_flows SET state='failed',poll_secret=NULL,credential_secret=NULL WHERE id=? AND state!='done'", (ident,))


def recover():
    with store._connect() as db:
        db.execute("UPDATE identity_flows SET state='failed',poll_secret=NULL WHERE state='polling'")
