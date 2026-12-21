"""Explicit publication of reviewed meeting results into the approved bot book."""
import os
import asyncio
import hashlib
import json
import re
import ssl
import time
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

import aiohttp

import identity
import workflow_store as store

BASE = os.getenv('BOOKSTACK_URL','https://bookstack.example.org').rstrip('/')
BOOK = "ТранскрибаторБот"
PURPOSE = "bookstack-api"
CA = "/state/bookstack/internal-ca.crt"
_chapter_lock = asyncio.Lock()


class RequestRejected(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def initialize():
    with store._connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS bookstack_connection (
            id INTEGER PRIMARY KEY CHECK(id=1), secret TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS bookstack_publications (
            material_id TEXT PRIMARY KEY, digest TEXT NOT NULL, state TEXT NOT NULL,
            page_id INTEGER, url TEXT, updated INTEGER NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS bookstack_chapters (
            book_id INTEGER NOT NULL, name TEXT NOT NULL, state TEXT NOT NULL,
            chapter_id INTEGER, PRIMARY KEY(book_id,name))""")


def connection():
    initialize()
    with store._connect() as db:
        row = db.execute("SELECT secret FROM bookstack_connection WHERE id=1").fetchone()
    if not row:
        raise ValueError("BookStack ещё не подключён. Администратору нужно сохранить API-токен.")
    return identity.unseal(0, PURPOSE, row[0])


def tls():
    return ssl.create_default_context(cafile=CA if Path(CA).exists() else None)


async def request(session, config, method, path, *, payload=None, params=None):
    # No redirects and no configurable host: credentials and meetings stay on the approved server.
    headers = {"Authorization": f"Token {config['token_id']}:{config['token_secret']}",
               "Accept": "application/json"}
    async with session.request(method, BASE + "/api/" + path, headers=headers,
                               json=payload, params=params, ssl=tls(), allow_redirects=False) as response:
        if method == 'DELETE' and response.status == 204:
            return {}
        if response.status not in (200, 201):
            hint = {
                401: "Пара Token ID / Token Secret не принята. Проверьте, что введены две части API-токена BookStack.",
                403: "У пользователя токена нет права Access system API или доступа к книге.",
                404: "Книга или глава не найдена либо недоступна пользователю токена.",
                422: "BookStack не принял параметры запроса.",
                429: "Превышен лимит запросов BookStack. Повторите подключение позже.",
            }.get(response.status, "Проверьте доступность API и настройки сервера.")
            raise RequestRejected(response.status, f"BookStack: HTTP {response.status}. {hint}")
        raw = bytearray()
        async for chunk in response.content.iter_chunked(8192):
            raw.extend(chunk)
            if len(raw) > 262144:
                raise ValueError("Ответ BookStack превышает допустимый размер.")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("BookStack вернул неожиданный ответ.")
        return data


async def verify_book(session, config):
    book = await request(session, config, "GET", f"books/{config['book_id']}")
    if book.get("id") != config["book_id"] or book.get("name") != config.get('original_book_name',BOOK):
        raise ValueError("Не подтверждена книга «ТранскрибаторБот».")
    chapter = config.get("chapter_id")
    if chapter:
        value = await request(session, config, "GET", f"chapters/{chapter}")
        if value.get("book_id") != config["book_id"] or value.get("id") != chapter:
            raise ValueError("Выбранная глава не относится к книге «ТранскрибаторБот».")
    return book


async def configure(token_id, token_secret, chapter_id=None):
    token_id, token_secret = token_id.strip(), token_secret.strip()
    if not all(re.fullmatch(r"[A-Za-z0-9_-]{1,256}", v) for v in (token_id, token_secret)):
        raise ValueError("Проверьте API-токен BookStack.")
    config = {"token_id": token_id, "token_secret": token_secret}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20), trust_env=False) as session:
        result = await request(session, config, "GET", "books", params={"filter[name]": BOOK, "count": 2})
        books = result.get("data")
        if not isinstance(books, list):
            raise ValueError("BookStack вернул неожиданный список книг.")
        if not books:
            raise ValueError("Токен принят, но книга «ТранскрибаторБот» не найдена. Проверьте точное название и право пользователя на чтение книги.")
        if result.get("total") != 1 or len(books) != 1:
            raise ValueError("Токен принят, но найдено несколько книг «ТранскрибаторБот». Нужно однозначно определить книгу.")
        book_id = books[0].get("id")
        if type(book_id) is not int or book_id <= 0:
            raise ValueError("BookStack не подтвердил номер книги.")
        config.update(book_id=book_id, chapter_id=chapter_id)
        await verify_book(session, config)
    initialize()
    secret = identity.seal(0, PURPOSE, config)
    with store._connect() as db:
        db.execute("INSERT OR REPLACE INTO bookstack_connection VALUES(1,?)", (secret,))


def content_for(row, content):
    """Publish reviewed results and material links, excluding the editor's help text."""
    body = content.partition("# Протокол встречи")[2]
    if not body:
        # The organiser may rename the protocol heading in the editor.
        body = content.partition("## Краткие итоги")[2]
        if not body:
            raise ValueError("Заполните итоги встречи в Nextcloud перед выгрузкой.")
        body = "## Краткие итоги" + body
    body = re.split(r"(?m)^После сохранения вернитесь в личный чат Битрикс24\.", body)[0]
    body = re.split(r"(?m)^## (?:База знаний|Действия с итогами)\s*$", body)[0].strip()
    title = row["source_name"].removeprefix("Телемост · ").strip() or "Итоги встречи"
    folder = row.get("storage_folder") or ""
    if folder:
        body = f"Проект: **{project_for(row)}**\n\n" + body
    match = re.search(r"/(\d{2}-\d{2}-\d{4})/([^/]+)$", folder)
    if match:
        date, folder_title = match.groups()
        clock = re.search(r"(?:—|-)\s*(\d{2}):(\d{2})$", folder_title)
        if not clock:
            clock = re.search(r"(?:—|-)\s*(\d{2}) ч (\d{2}) мин(?: МСК)?$", folder_title)
        if clock:
            title = f"{date} {clock[1]}:{clock[2]} — {title}"
    elif row.get("created_at"):
        stamp = datetime.fromtimestamp(row["created_at"], ZoneInfo("Europe/Moscow"))
        title = stamp.strftime("%d-%m-%Y %H:%M") + " — " + title
    if len(title) > 240 or not body or len(body.encode()) > 65536:
        raise ValueError("Проверьте название и размер итогов в Nextcloud.")
    return title, body


def digest_for(title, body, config):
    return hashlib.sha256(json.dumps([title, body, config["book_id"], config.get("chapter_id"),
                                     config.get("project_name"), config.get("page_id"), config.get("page_version")],
                                    ensure_ascii=False).encode()).hexdigest()[:24]


def content_digest(title, body, config):
    return digest_for(title, body, {key: value for key, value in config.items()
                                   if key not in {"page_id", "page_version"}})


def published_url(material_id):
    initialize()
    with store._connect() as db:
        row = db.execute("SELECT url FROM bookstack_publications WHERE material_id=? AND state='published'",
                         (material_id,)).fetchone()
    return row[0] if row else None


def project_for(row):
    from meeting_storage import department_storage, recording_department

    folder = row.get("storage_folder") or ""
    return recording_department(folder) if department_storage(folder) else "Входящие"


async def prepare_destination(material_id, row):
    config = connection() | {"project_name": project_for(row), "chapter_id": None}
    with store._connect() as db:
        old = db.execute("SELECT page_id FROM bookstack_publications WHERE material_id=?", (material_id,)).fetchone()
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25), trust_env=False) as session:
        await verify_book(session, config)
        if old and old["page_id"]:
            page = await request(session, config, "GET", f"pages/{old['page_id']}")
            if page.get("id") != old["page_id"]:raise ValueError('Не подтверждена опубликованная страница.')
            if page.get('book_id')!=config['book_id']:
                import bookstack_policy as policy
                inv=await policy.inventory(session,config,chapters=False);policy.allow_book(inv,config,page['book_id'])
                book=await request(session,config,'GET',f"books/{page['book_id']}")
                config.update(book_id=page['book_id'],original_book_name=book['name'])
            config.update(page_id=old["page_id"], page_version=page.get("updated_at"),chapter_id=page.get('chapter_id') or None)
    return config


async def project_chapter(session, config):
    name = config.get("project_name")
    if not name:
        return config.get("chapter_id")
    async with _chapter_lock:
        result = await request(session, config, "GET", "chapters", params={
            "filter[book_id]": config["book_id"], "filter[name]": name, "count": 2})
        chapters = result.get("data")
        if result.get("total") == 1 and isinstance(chapters, list) and len(chapters) == 1:
            chapter = chapters[0]
        elif result.get("total") == 0 and chapters == []:
            with store._connect() as db:
                claimed = db.execute("INSERT OR IGNORE INTO bookstack_chapters VALUES(?,?,'creating',NULL)",
                                     (config["book_id"], name)).rowcount
            if not claimed:
                raise ValueError("Создание главы ранее не подтверждено. Проверьте книгу перед повтором.")
            try:
                chapter = await request(session, config, "POST", "chapters", payload={
                    "book_id": config["book_id"], "name": name})
            except RequestRejected as error:
                if 400 <= error.status < 500 and error.status != 408:
                    with store._connect() as db:
                        db.execute("DELETE FROM bookstack_chapters WHERE book_id=? AND name=?",
                                   (config["book_id"], name))
                raise
        else:
            raise ValueError("Найдено несколько глав проекта. Устраните одинаковые названия в книге.")
        ident = chapter.get("id")
        if (type(ident) is not int or ident <= 0 or chapter.get("book_id") != config["book_id"]
                or chapter.get("name") != name):
            raise ValueError("BookStack не подтвердил главу проекта.")
        with store._connect() as db:
            db.execute("INSERT OR REPLACE INTO bookstack_chapters VALUES(?,?,'ready',?)",
                       (config["book_id"], name, ident))
        return ident


async def publish(material_id, title, body, config, digest, *, author=None):
    """Create or update one page, including a confirmed move to another project chapter."""
    import bookstack_access
    await bookstack_access.require_admin(author, material_id=material_id)
    if digest_for(title, body, config) != digest:
        raise ValueError("Итоги изменились. Откройте предпросмотр заново.")
    initialize()
    stable_digest = content_digest(title, body, config)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25), trust_env=False) as session:
        import bookstack_policy
        await bookstack_policy.allow_original(session,config)
        await verify_book(session, config)
        with store._connect() as db:
            previous = db.execute("SELECT * FROM bookstack_publications WHERE material_id=?", (material_id,)).fetchone()
            if previous:
                if previous["state"] == "published" and previous["digest"] == stable_digest:
                    return previous["url"]
                if previous["state"] == "publishing" or not previous["page_id"]:
                    raise ValueError("Результат прошлой выгрузки не подтверждён. Проверьте книгу перед повтором.")
                db.execute("UPDATE bookstack_publications SET state='publishing' WHERE material_id=?", (material_id,))
            else:
                db.execute("INSERT INTO bookstack_publications VALUES(?,?,'publishing',NULL,NULL,?)",
                           (material_id, digest, int(time.time())))
        page_attempted = False
        try:
            old_id = previous["page_id"] if previous else None
            if old_id:
                remote = await request(session, config, "GET", f"pages/{old_id}")
                if remote.get("book_id") != config["book_id"] or remote.get("id") != old_id:
                    raise ValueError("Страница больше не относится к разрешённой книге.")
                if config.get("page_id") != old_id or config.get("page_version") != remote.get("updated_at"):
                    raise ValueError("Страница BookStack изменилась. Откройте предпросмотр заново.")
            chapter_id = await project_chapter(session, config)
            parent = {"chapter_id": chapter_id} if chapter_id else {"book_id": config["book_id"]}
            page_attempted = True
            page = await request(session, config, "PUT" if old_id else "POST",
                                 f"pages/{old_id}" if old_id else "pages",
                                 payload={**parent, "name": title, "markdown": body})
            page_id = page.get("id")
            if (type(page_id) is not int or page_id <= 0 or page.get("book_id") != config["book_id"]
                    or page.get("name") != title):
                raise ValueError("BookStack не подтвердил созданную страницу.")
            if old_id and page_id != old_id:
                raise ValueError("BookStack вернул другую страницу при обновлении.")
            if chapter_id and page.get("chapter_id") != chapter_id:
                raise ValueError("BookStack не подтвердил главу страницы.")
            url = f"{BASE}/link/{page_id}"
            with store._connect() as db:
                db.execute("UPDATE bookstack_publications SET state='published',digest=?,page_id=?,url=?,updated=? WHERE material_id=?",
                           (stable_digest, page_id, url, int(time.time()), material_id))
            return url
        except BaseException as error:
            with store._connect() as db:
                rejected = isinstance(error, RequestRejected) and 400 <= error.status < 500 and error.status != 408
                if not page_attempted or rejected:
                    if previous:
                        db.execute("UPDATE bookstack_publications SET state=? WHERE material_id=?",
                                   (previous["state"], material_id))
                    else:
                        db.execute("DELETE FROM bookstack_publications WHERE material_id=?", (material_id,))
                else:
                    db.execute("UPDATE bookstack_publications SET state='attention',updated=? WHERE material_id=?",
                               (int(time.time()), material_id))
            raise


async def move_published(material_id, row, *, author=None):
    """Follow an explicitly selected Nextcloud project without changing the reviewed text."""
    initialize()
    with store._connect() as db:
        previous = db.execute("SELECT * FROM bookstack_publications WHERE material_id=?", (material_id,)).fetchone()
    if not previous or previous["state"] != "published":
        return
    import bookstack_access
    await bookstack_access.require_admin(author, material_id=material_id)
    config = connection() | {"chapter_id": None, "project_name": project_for(row)}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25), trust_env=False) as session:
        import bookstack_policy
        await bookstack_policy.allow_original(session,config)
        await verify_book(session, config)
        remote = await request(session, config, "GET", f"pages/{previous['page_id']}")
        if remote.get('id')==previous['page_id'] and remote.get('book_id')!=config['book_id']:
            # A directly routed original keeps its reviewed BookStack destination.
            bookstack_policy.allow_book(await bookstack_policy.inventory(session,config,chapters=False),config,remote['book_id'])
            return previous['url']
        if remote.get("book_id") != config["book_id"] or remote.get("id") != previous["page_id"]:
            raise ValueError("Страница больше не относится к разрешённой книге.")
        chapter_id = await project_chapter(session, config)
        if remote.get("chapter_id") == chapter_id:
            return
        with store._connect() as db:
            if not db.execute("""UPDATE bookstack_publications SET state='publishing'
                WHERE material_id=? AND state='published' AND updated=?""",
                (material_id, previous["updated"])).rowcount:
                raise ValueError("Дождитесь завершения другой выгрузки встречи.")
        try:
            payload = {"chapter_id": chapter_id}
            if isinstance(remote.get("markdown"), str) and remote["markdown"].startswith("Проект: **"):
                payload["markdown"] = re.sub(r"\AПроект: \*\*[^\n]*\*\*",
                    lambda _: f"Проект: **{config['project_name']}**", remote["markdown"], count=1)
            moved = await request(session, config, "PUT", f"pages/{previous['page_id']}",
                                  payload=payload)
            if (moved.get("id") != previous["page_id"] or moved.get("book_id") != config["book_id"]
                    or moved.get("chapter_id") != chapter_id):
                raise ValueError("BookStack не подтвердил перенос страницы.")
            with store._connect() as db:
                db.execute("UPDATE bookstack_publications SET state='published',digest='',updated=? WHERE material_id=?",
                           (int(time.time()), material_id))
        except BaseException:
            with store._connect() as db:
                db.execute("UPDATE bookstack_publications SET state='attention' WHERE material_id=?", (material_id,))
            raise


def main():
    import argparse
    import getpass
    import sys
    import warnings

    parser = argparse.ArgumentParser(description="Подключение книги ТранскрибаторБот без публикации встреч")
    parser.add_argument("--chapter", type=int)
    args = parser.parse_args()
    if not sys.stdin.isatty() or (args.chapter is not None and args.chapter <= 0):
        parser.error("Введите токен в интерактивном терминале. Глава — положительное число.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            token_id = getpass.getpass("BookStack token ID: ")
            secret = getpass.getpass("BookStack token secret: ")
        asyncio.run(configure(token_id, secret, args.chapter))
        print("Книга ТранскрибаторБот подключена. Токен сохранён в зашифрованном виде.")
    except ValueError as error:
        parser.exit(1, f"Подключение не завершено. {error}\n")
    except aiohttp.ClientConnectorCertificateError:
        parser.exit(1, "Подключение не завершено. Сертификат HTTPS BookStack не подтверждён.\n")
    except (OSError, aiohttp.ClientError, TimeoutError, getpass.GetPassWarning) as error:
        parser.exit(1, f"Подключение не завершено ({type(error).__name__}). Проверьте токен, права и сертификат.\n")


if __name__ == "__main__":
    main()
