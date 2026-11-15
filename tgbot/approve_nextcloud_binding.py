"""Approve a verified personal Nextcloud binding from the server console."""
import argparse
import asyncio
import getpass
import sys
import time
import warnings

import identity
import workflow_store as store


def requests_table(db):
    db.execute("""CREATE TABLE IF NOT EXISTS nextcloud_access_requests (
        telegram_id INTEGER PRIMARY KEY, uid TEXT NOT NULL, requested INTEGER NOT NULL)""")


def request(user, uid):
    if not uid or len(uid) > 255 or any(char.isspace() for char in uid):
        raise ValueError("Укажите UID Nextcloud одним словом.")
    with store._connect() as db:
        requests_table(db)
        db.execute("INSERT OR REPLACE INTO nextcloud_access_requests VALUES (?,?,?)",
                   (user, uid, int(time.time())))


async def approve(user, expected_uid, login, key):
    if user <= 0 or not expected_uid or not login or not key:
        raise ValueError("Укажите Telegram ID, UID Nextcloud, логин и ключ приложения.")
    from bot import allowed_user_ids
    if user not in allowed_user_ids():
        raise ValueError("Telegram ID отсутствует в списке доступа бота.")
    server = identity.server_url()
    actor = identity.Credentials(server, "", login, key)
    uid, name = await identity.verify_account(actor)
    if uid != expected_uid:
        raise ValueError("Nextcloud вернул другой UID. Привязка не создана.")
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        requests_table(db)
        pending = db.execute("SELECT uid, requested FROM nextcloud_access_requests WHERE telegram_id=?",
                             (user,)).fetchone()
        if not pending or pending["uid"] != expected_uid or pending["requested"] < time.time() - 86400:
            raise ValueError("Нет соответствующей заявки за последние 24 часа.")
        identity._save_binding(db, user, uid, name, {"server": server, "login": login, "password": key})
        db.execute("DELETE FROM nextcloud_access_requests WHERE telegram_id=?", (user,))
        db.execute("""UPDATE identity_flows SET state='cancelled', poll_secret=NULL, credential_secret=NULL
                      WHERE telegram_id=? AND state NOT IN ('done','failed','cancelled')""", (user,))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provision", nargs=2, metavar=("UID", "LOGIN"))
    parser.add_argument("--shared", action="store_true")
    parser.add_argument("--alias")
    parser.add_argument("--for-telegram", type=int)
    parser.add_argument("--list", action="store_true")
    parser.add_argument("telegram_id", type=int, nargs="?")
    parser.add_argument("expected_uid", nargs="?")
    parser.add_argument("login", nargs="?")
    args = parser.parse_args()
    if (args.for_telegram and not args.alias) or (args.alias and not args.provision):
        parser.error("--alias и --for-telegram используются вместе с --provision.")
    if args.shared and not args.for_telegram:
        parser.error("--shared требует --alias и --for-telegram.")
    if args.list:
        with store._connect() as db:
            requests_table(db)
            for row in db.execute("SELECT telegram_id, uid FROM nextcloud_access_requests WHERE requested >= ?",
                                  (int(time.time()) - 86400,)):
                print(row["telegram_id"], ascii(row["uid"]))
        return
    if args.provision:
        args.expected_uid, args.login = args.provision
    if (args.telegram_id is None and not args.provision) or not args.expected_uid or not args.login:
        parser.error("Укажите Telegram ID, UID и логин или --list.")
    if not sys.stdin.isatty():
        parser.error("Используйте интерактивный терминал.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            key = getpass.getpass("Ключ приложения Nextcloud: ")
        if args.provision:
            from admin_login import provision
            asyncio.run(provision(args.expected_uid, args.login, key, alias=args.alias, telegram_id=args.for_telegram, shared=args.shared))
        else:
            asyncio.run(approve(args.telegram_id, args.expected_uid, args.login, key))
    except (ValueError, identity.IdentityError, getpass.GetPassWarning) as exc:
        parser.exit(1, str(exc) + "\n")
    print("Ключ подготовлен." if args.provision else "Личный аккаунт подтверждён и привязан.")


if __name__ == "__main__":
    main()
