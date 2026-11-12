"""Configuration shared by Telegram navigation and service health checks."""
import os
from urllib.parse import urlsplit


def cabinet_paused():
    return os.getenv("MINIAPP_PAUSED", "").strip().lower() in {"1", "true", "yes", "on"}


def cabinet_url():
    value = os.getenv("MINIAPP_PUBLIC_URL", "").strip()
    if not value or cabinet_paused():
        return ""
    parsed = urlsplit(value)
    if (any(char.isspace() for char in value) or parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or
            parsed.path != "/miniapp/" or parsed.query or parsed.fragment):
        raise ValueError("MINIAPP_PUBLIC_URL должен быть HTTPS-адресом с путём /miniapp/.")
    _ = parsed.port
    return value
