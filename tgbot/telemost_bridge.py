"""Private, single-purpose file exchange between the bot and Chrome worker."""
import json
import os
from pathlib import Path
import re
import tempfile

INVITE = re.compile(r"https://telemost\.yandex\.ru/j/([0-9]{8,20})")
RUN_ID = re.compile(r"[0-9a-f]{32}")
RECORDING = "recording.webm"
MAX_SECONDS = 4 * 3600
MAX_BYTES = 500 * 1024 * 1024


def room_id(url):
    match = INVITE.fullmatch(url)
    if not match:
        raise ValueError("Нужна ссылка на встречу вида https://telemost.yandex.ru/j/…")
    return match.group(1)


def directory(spool, run_id):
    if not RUN_ID.fullmatch(run_id):
        raise ValueError("Неверный номер записи.")
    path = spool / run_id
    if path.is_symlink():
        raise ValueError("Недоступна папка записи.")
    return path


def read_json(path):
    with path.open("rb") as file:
        data = file.read(8193)
    if len(data) > 8192:
        raise ValueError("Некорректные данные записи.")
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError("Некорректные данные записи.")
    return value


def write_json(path, value):
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            os.chmod(name, 0o660)
            json.dump(value, file, ensure_ascii=False)
            file.flush()
            os.fsync(file.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
