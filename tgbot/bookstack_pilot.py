"""Check one approved BookStack book and optionally create its synthetic pilot page."""

import argparse
import asyncio
import getpass
import re
import sys
import warnings
from urllib.parse import quote

import aiohttp

BASE = "https://bookstack.po.orbita-post.ru"
BOOK = "ТранскрибаторБот"
PAGE = "Проверка интеграции с ботом"
BODY = "<p>Тестовая страница. На ней нет данных встреч.</p>"


async def response_json(request, statuses, action):
    async with request as response:
        if response.status not in statuses:
            raise ValueError(f"{action}: HTTP {response.status}.")
        data = await response.json()
    if not isinstance(data, dict):
        raise ValueError(f"{action}: неожиданный ответ.")
    return data


async def run(token_id, secret, *, create=False):
    if not all(re.fullmatch(r"[A-Za-z0-9_-]+", part) for part in (token_id, secret)):
        raise ValueError("Проверьте идентификатор и секрет токена.")
    headers = {"Authorization": f"Token {token_id}:{secret}", "Accept": "application/json"}
    async with aiohttp.ClientSession(headers=headers, timeout=aiohttp.ClientTimeout(total=15),
                                     trust_env=False) as session:
        books = await response_json(session.get(
            BASE + "/api/books", params={"filter[name]": BOOK, "count": 2}, allow_redirects=False,
        ), (200,), "Проверка книги")
        matches = books.get("data")
        if (books.get("total") != 1 or not isinstance(matches, list) or len(matches) != 1
                or not isinstance(matches[0], dict) or matches[0].get("name") != BOOK):
            raise ValueError("BookStack не подтвердил единственную книгу «ТранскрибаторБот».")
        book = matches[0]
        book_id, slug = book.get("id"), book.get("slug")
        if type(book_id) is not int or book_id <= 0 or not isinstance(slug, str) or not slug.strip():
            raise ValueError("BookStack не вернул адрес тестовой книги.")
        book_url = f"{BASE}/books/{quote(slug, safe='')}"
        if not create:
            return book_url

        pages = await response_json(session.get(
            BASE + "/api/pages", params={"filter[book_id]": book_id, "filter[name]": PAGE, "count": 2},
            allow_redirects=False,
        ), (200,), "Поиск тестовой страницы в книге")
        if pages.get("total") == 0 and pages.get("data") == []:
            page = await response_json(session.post(
                BASE + "/api/pages", json={"book_id": book_id, "name": PAGE, "html": BODY},
                allow_redirects=False,
            ), (200, 201), "Создание тестовой страницы")
        elif pages.get("total") == 1 and isinstance(pages.get("data"), list) and len(pages["data"]) == 1:
            page = pages["data"][0]
        else:
            raise ValueError("Не удалось однозначно проверить тестовую страницу в книге.")
        if (not isinstance(page, dict) or page.get("book_id") != book_id or page.get("name") != PAGE
                or not isinstance(page.get("slug"), str) or not page["slug"].strip()):
            raise ValueError("BookStack не подтвердил тестовую страницу в разрешённой книге.")
        return f"{book_url}/page/{quote(page['slug'], safe='')}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--create-test-page", action="store_true")
    args = parser.parse_args()
    if not sys.stdin.isatty():
        parser.error("Введите токен в интерактивном терминале.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            token_id = getpass.getpass("BookStack token ID: ")
            secret = getpass.getpass("BookStack token secret: ")
        print(asyncio.run(run(token_id, secret, create=args.create_test_page)))
    except aiohttp.ClientConnectorCertificateError:
        parser.exit(1, "Не подтверждён TLS-сертификат BookStack. Запрос к API не отправлен.\n")
    except ValueError as exc:
        parser.exit(1, str(exc) + "\n")
    except (aiohttp.ClientError, TimeoutError, OSError, getpass.GetPassWarning):
        parser.exit(1, "BookStack не подтвердил результат. Проверьте книгу перед повтором.\n")


if __name__ == "__main__":
    main()
