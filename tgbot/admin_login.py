"""Administrator decisions for private Nextcloud login requests."""
import logging
import os
import re
import secrets
import time
from urllib.parse import urlencode

from aiogram.types import ForceReply

import identity
import material_ui as ui
import nextcloud_objects as nc
import workflow_store as store

PROMPT = "Введите логин Nextcloud."
TTL = 86400


def admins():
    return {int(value) for part in os.getenv("BOT_ADMIN_TELEGRAM_IDS", "").split(",")
            if (value := part.strip()).isascii() and value.isdecimal() and len(value) <= 19 and int(value) > 0}


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS nextcloud_login_requests (
        token TEXT PRIMARY KEY, telegram_id INTEGER UNIQUE NOT NULL,
        uid TEXT NOT NULL, created INTEGER NOT NULL)""")
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    columns = {row[1] for row in db.execute("PRAGMA table_info(nextcloud_login_requests)")}
    if "telegram_label" not in columns:
        db.execute("ALTER TABLE nextcloud_login_requests ADD COLUMN telegram_label TEXT")
    db.execute("""CREATE TABLE IF NOT EXISTS nextcloud_login_keys (
        server TEXT NOT NULL, uid TEXT NOT NULL, secret TEXT NOT NULL, PRIMARY KEY(server,uid))""")


def is_login_reply(message, bot_id):
    reply = message.reply_to_message
    return bool(reply and reply.from_user and reply.from_user.id == bot_id and reply.text == PROMPT)


async def prompt(message):
    await message.answer(PROMPT, reply_markup=ForceReply(force_reply=True))


async def provision(uid, login, key, *, alias=None, telegram_id=None, shared=False):
    if alias and (not re.fullmatch(r"[\w.@+-]{1,128}", alias) or (alias == uid and not shared) or (telegram_id is not None and not ui.authorized(telegram_id))):
        raise ValueError("Укажите отдельный псевдоним и Telegram ID из списка доступа.")
    server = identity.server_url()
    confirmed, _ = await identity.verify_account(identity.Credentials(server, "", login, key))
    if confirmed != uid:
        raise ValueError("Ключ принадлежит другой учётной записи.")
    if shared and not alias:
        raise ValueError("Для общего доступа укажите логин заявки.")
    lookup = identity.archive_uid(alias, telegram_id, True) if shared and telegram_id is not None else alias or uid
    value = {"login": login, "password": key}
    if alias:
        value.update(managed_uid=uid, telegram_id=telegram_id, shared=shared)
        if shared and telegram_id is None:
            value["allow_enrollment"] = False
    secret = identity.seal(0, f"login:{server}:{lookup}", value)
    with store._connect() as db:
        initialize(db)
        db.execute("INSERT OR REPLACE INTO nextcloud_login_keys VALUES(?,?,?)", (server, lookup, secret))


def prepared_key(db, server, uid, user):
    scoped = identity.archive_uid(uid, user, True)
    return db.execute("""SELECT uid, secret FROM nextcloud_login_keys
        WHERE server=? AND uid IN (?,?) ORDER BY uid=? DESC LIMIT 1""",
        (server, scoped, uid, scoped)).fetchone()


async def exists(uid, user=None):
    server = identity.server_url()
    with store._connect() as db:
        initialize(db)
        key = prepared_key(db, server, uid, user)
    if key:
        value = identity.unseal(0, f"login:{server}:{key['uid']}", key["secret"])
        if (value.get("managed_uid") and value.get("telegram_id") in (None, user)
                and (value.get("allow_enrollment", True) or ui.authorized(user))):
            return True
        if not ui.authorized(user):
            return False
        confirmed, _ = await identity.verify_account(
            identity.Credentials(server, "", value["login"], value["password"]))
        return confirmed == value.get("managed_uid", uid)
    if not ui.authorized(user):
        return False
    query = urlencode({"search": uid, "itemType": "file", "shareType": 0, "format": "json"})
    with identity.service_scope():
        result = await nc._json("GET", "/ocs/v2.php/apps/files_sharing/api/v1/sharees?" + query)
    return any(str(item.get("value", {}).get("shareWith")) == uid
               for item in result.get("exact", {}).get("users", []))


def buttons(token):
    return ui.markup([[ui.button("Подтвердить", "a:approve:" + token),
                       ui.button("Отклонить", "a:reject:" + token)]])


def description(label, uid):
    return f"Заявка на вход в Nextcloud\nЛогин: {uid}\nTelegram: {label or 'имя пользователя не указано'}\nСверьте личность сотрудника перед подтверждением."


async def submit(message, user, uid):
    if not re.fullmatch(r"[\w.@+-]{1,128}", uid):
        await message.answer("Введите только логин. Для новой попытки откройте /login.")
        return
    if not admins():
        await message.answer("Приём заявок пока не настроен. Обратитесь к администратору.")
        return
    try:
        if not await exists(uid, user):
            await message.answer("Аккаунт не найден. Проверьте логин и откройте /login снова.")
            return
    except Exception as exc:
        logging.warning("Nextcloud account lookup failed (%s)", type(exc).__name__)
        await message.answer("Не удалось проверить логин. Попробуйте позже.")
        return
    sender = message.from_user
    label = f"@{sender.username}" if sender.username else " ".join(sender.full_name.split())[:120] + " (без @username)"
    token = secrets.token_urlsafe(18)
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        initialize(db)
        db.execute("DELETE FROM nextcloud_login_requests WHERE created<=?", (int(time.time()) - TTL,))
        current = db.execute("SELECT uid FROM nextcloud_login_requests WHERE telegram_id=?", (user,)).fetchone()
        same_request = current and current["uid"] == uid
        if not same_request:
            db.execute("""INSERT INTO nextcloud_login_requests (token,telegram_id,uid,created,telegram_label)
                          VALUES (?,?,?,?,?) ON CONFLICT(telegram_id) DO UPDATE SET token=excluded.token,
                          uid=excluded.uid,created=excluded.created,telegram_label=excluded.telegram_label""",
                       (token, user, uid, int(time.time()), label))
    if same_request:
        await message.answer("У вас уже есть заявка. Она появится у администратора.")
        return
    for admin in sorted(admins()):
        if not ui.authorized(admin):
            continue
        try:
            await message.bot.send_message(admin, description(label, uid), reply_markup=buttons(token), parse_mode=None)
        except Exception as exc:
            logging.warning("Login request notification failed (%s)", type(exc).__name__)
    await message.answer("Заявка сохранена. Бот сообщит, когда администратор её рассмотрит.")


async def list_requests(message):
    with store._connect() as db:
        initialize(db)
        rows = db.execute("SELECT * FROM nextcloud_login_requests WHERE created>? ORDER BY created LIMIT 20",
                          (int(time.time()) - TTL,)).fetchall()
    if not rows:
        await message.answer("Нет ожидающих заявок.")
    for row in rows:
        await message.answer(description(row["telegram_label"], row["uid"]), reply_markup=buttons(row["token"]),
                             parse_mode=None)


async def decide(message, token, accept):
    server = identity.server_url() if accept else ""
    with store._connect() as db:
        initialize(db)
        row = db.execute("SELECT * FROM nextcloud_login_requests WHERE token=? AND created>?",
                         (token, int(time.time()) - TTL)).fetchone()
        key = prepared_key(db, server, row["uid"], row["telegram_id"]) if row and accept else None
    if not row:
        raise ValueError("Заявка уже рассмотрена или срок истёк.")
    user, uid = row["telegram_id"], row["uid"]
    if accept:
        if not key:
            raise ValueError("Сначала загрузите личный ключ приложения на сервер. Заявка сохранена.")
        value = identity.unseal(0, f"login:{server}:{key['uid']}", key["secret"])
        if value.get("managed_uid") and value.get("telegram_id") not in (None, user):
            raise ValueError("Telegram заявки не совпадает с настройкой учётной записи.")
        invite = bool(value.get("managed_uid") and value.get("telegram_id") is None
                      and value.get("allow_enrollment", True))
        if not invite and not ui.authorized(user):
            raise ValueError("Сотрудник больше не в списке доступа бота.")
        confirmed, name = await identity.verify_account(
            identity.Credentials(server, "", value["login"], value["password"]))
        if confirmed != value.get("managed_uid", uid):
            raise ValueError("Nextcloud вернул другой аккаунт.")
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        changed = db.execute("DELETE FROM nextcloud_login_requests WHERE token=? AND created>?",
                             (token, int(time.time()) - TTL)).rowcount
        if not changed:
            raise ValueError("Заявка уже рассмотрена или срок истёк.")
        if accept:
            if (not invite and not ui.authorized(user)) or not db.execute(
                "SELECT secret FROM nextcloud_login_keys WHERE server=? AND uid=? AND secret=?",
                (server, key["uid"], key["secret"]),
            ).fetchone():
                raise ValueError("Доступ изменился. Проверьте настройки и повторите подтверждение.")
            old = db.execute("SELECT * FROM identities WHERE telegram_id=?", (user,)).fetchone()
            if old and value.get("managed_uid") and (old["uid"], old["server"]) != (confirmed, server):
                from identity_archive import release

                identity.assert_idle(user)
                release(db, user, old["server"], identity.archive_uid(old["uid"], user, old["shared"]))
                db.execute("DELETE FROM identities WHERE telegram_id=?", (user,))
            identity._save_binding(db, user, confirmed, name, value | {"server": server},
                                   allow_shared_upgrade=bool(value.get("managed_uid")))
            if invite:
                db.execute("INSERT OR IGNORE INTO telegram_managed_access VALUES(?)", (user,))
            if not value.get("managed_uid"):
                db.execute("DELETE FROM nextcloud_login_keys WHERE server=? AND uid=?", (server, uid))
            db.execute("""UPDATE identity_flows SET state='cancelled', poll_secret=NULL, credential_secret=NULL
                          WHERE telegram_id=? AND state NOT IN ('done','failed','cancelled')""", (user,))
    if accept:
        from project_wiki import wake
        wake()
    result = "Аккаунт подключён." if accept else "Заявка отклонена."
    keyboard = ui.menu_keyboard() if accept else None
    if message.chat.id == user:
        await message.answer(result, reply_markup=keyboard)
        return
    try:
        await message.bot.send_message(user, result, reply_markup=keyboard)
    except Exception as exc:
        logging.warning("Login decision notification failed (%s)", type(exc).__name__)
    await message.answer(result)
