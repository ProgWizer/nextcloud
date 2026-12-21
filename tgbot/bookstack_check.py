"""Check a BookStack book and optionally associate it with a Deck board."""
import argparse
import asyncio
import getpass
import re
import ssl
import sys
import warnings
from urllib.parse import urlsplit

import aiohttp

import bookstack_staging
import identity
import nextcloud_objects as nc


async def check_book(url, book_id, token_id, secret, *, ca_file=None):
    parts = urlsplit(url)
    if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
            or parts.query or parts.fragment or book_id <= 0):
        raise ValueError("Укажите HTTPS-адрес BookStack и положительный номер книги.")
    if not all(re.fullmatch(r"[A-Za-z0-9_-]+", value) for value in (token_id, secret)):
        raise ValueError("Проверьте данные токена BookStack.")
    context = ssl.create_default_context(cafile=ca_file)
    headers = {"Authorization": f"Token {token_id}:{secret}", "Accept": "application/json"}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
        async with session.get(f"{url.rstrip('/')}/api/books/{book_id}", headers=headers,
                               allow_redirects=False, ssl=context) as response:
            if response.status != 200:
                raise ValueError(f"BookStack не подтвердил доступ к книге. HTTP {response.status}.")
            book = await response.json()
    if not isinstance(book, dict) or book.get("id") != book_id or not isinstance(book.get("name"), str):
        raise ValueError("BookStack вернул другую книгу или неожиданный ответ.")
    return book["name"]


async def run(args, token_id, secret):
    name = await check_book(args.url, args.book, token_id, secret, ca_file=args.ca_file)
    print("Книга доступна", ascii(name))
    if args.board is not None:
        with identity.service_scope():
            boards = await nc.list_boards(include_readonly=True)
        if not any(int(board["id"]) == args.board for board in boards):
            raise ValueError("Доска недоступна технической учётной записи.")
        bookstack_staging.initialize()
        bookstack_staging.set_project_book(identity.server_url(), args.board, args.book)
        print("Связь доски с книгой сохранена. Публикация не запускалась.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("book", type=int)
    parser.add_argument("--board", type=int)
    parser.add_argument("--ca-file", help="PEM корпоративного УЦ внутри контейнера")
    args = parser.parse_args()
    if not sys.stdin.isatty():
        parser.error("Используйте интерактивный терминал.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            token_id = getpass.getpass("BookStack token ID: ")
            secret = getpass.getpass("BookStack token secret: ")
        asyncio.run(run(args, token_id, secret))
    except ValueError as exc:
        parser.exit(1, str(exc) + "\n")
    except (aiohttp.ClientError, OSError, identity.IdentityError, nc.NextcloudError, getpass.GetPassWarning):
        parser.exit(1, "Не удалось проверить подключение к BookStack или Nextcloud.\n")


if __name__ == "__main__":
    main()
