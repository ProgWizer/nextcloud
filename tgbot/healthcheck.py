"""Container readiness probe; reports component names only, never credentials."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
from urllib.error import URLError
from urllib.request import Request, urlopen
from urllib.parse import urlparse


def _get_json(url: str, headers: dict[str, str] | None = None) -> dict:
    request = Request(url, headers=headers or {})
    with urlopen(request, timeout=8) as response:
        return json.loads(response.read())


def _check_telegram() -> None:
    token = os.getenv("BOT_TOKEN", "").strip()
    base = os.getenv("TELEGRAM_API_BASE", "http://telegram-bot-api:8081").rstrip("/")
    if not token:
        raise RuntimeError
    result = _get_json(f"{base}/bot{token}/getMe")
    if not result.get("ok") or not (result.get("result") or {}).get("id"):
        raise RuntimeError


def _check_nextcloud() -> None:
    base = os.getenv("NEXTCLOUD_BASE_URL", "").rstrip("/")
    if not base:
        raise RuntimeError
    public = urlparse(os.getenv("NEXTCLOUD_PUBLIC_URL", "").strip())
    if public.scheme not in {"http", "https"} or not public.hostname or public.username or public.password \
            or public.query or public.fragment:
        raise RuntimeError
    try:
        public.port
    except ValueError as exc:
        raise RuntimeError from exc
    # The corporate server is reached by IP, with a private CA and an explicit
    # certificate hostname. Use the same verified transport as the application.
    # urllib's default trust/name handling does not implement that configuration.
    import aiohttp
    import identity

    async def status():
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8, connect=5)) as session:
                async with session.get(base + "/status.php", allow_redirects=False,
                                       **identity.tls_options()) as response:
                    if response.status != 200:
                        raise RuntimeError
                    chunks, size = [], 0
                    async for chunk in response.content.iter_chunked(8192):
                        size += len(chunk)
                        if size > 65536:
                            raise RuntimeError
                        chunks.append(chunk)
                    return json.loads(b"".join(chunks))
        except aiohttp.ClientError:
            raise RuntimeError from None

    result = asyncio.run(status())
    if not isinstance(result, dict):
        raise RuntimeError
    if not result.get("installed") or result.get("maintenance"):
        raise RuntimeError


def _check_moderator() -> None:
    base = os.getenv("OLLAMA_BASE_URL", "http://nextcloud-moderator:11434").rstrip("/")
    model = os.getenv("OLLAMA_MODEL", "qwen3.5:4b-q4_K_M")
    result = _get_json(base + "/api/tags")
    names = {str(item.get("name", "")) for item in result.get("models", [])}
    if model not in names and f"{model}:latest" not in names:
        raise RuntimeError


def _check_state() -> None:
    path = os.getenv("REVIEW_DB_PATH", "/state/reviews.sqlite3")
    with sqlite3.connect(f"file:{path}?mode=rw", uri=True, timeout=3) as connection:
        connection.execute("SELECT 1").fetchone()


def _check_identity() -> None:
    import identity
    identity.server_url()
    identity.tls_options()
    identity._box()


def _check_cabinet() -> None:
    from cabinet_config import cabinet_url
    if cabinet_url():
        with urlopen("http://127.0.0.1:8091/miniapp/", timeout=3) as response:
            if response.status != 200:
                raise RuntimeError


def _check_asr() -> None:
    from pathlib import Path
    from asr_models import MODEL_NAME, check_models
    if os.getenv("ASR_MODEL", MODEL_NAME) != MODEL_NAME:
        raise RuntimeError
    check_models(Path(os.getenv("ASR_MODEL_DIR", "/asr-models")))


def main() -> int:
    checks = (("telegram", _check_telegram), ("nextcloud", _check_nextcloud),
              ("moderator", _check_moderator), ("state", _check_state), ("asr", _check_asr),
              ("identity", _check_identity), ("cabinet", _check_cabinet))
    failed = []
    for name, check in checks:
        try:
            check()
        except (OSError, RuntimeError, ValueError, URLError, sqlite3.Error, TimeoutError):
            failed.append(name)
    if failed:
        print("Unhealthy components: " + ", ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
