#!/usr/bin/env python3
"""Install the Compose stack on a dedicated Linux host."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
LOCAL = ROOT / ".local"
CONFIG = LOCAL / "config.json"
EXAMPLE = ROOT / "deploy/config.example.json"
MODEL = "qwen3.5:4b-q4_K_M"


def compose(*args, capture=False):
    return subprocess.run(["docker", "compose", *args], check=True, text=True,
                          stdout=subprocess.PIPE if capture else None).stdout


def write_private(path, value):
    with tempfile.NamedTemporaryFile(dir=LOCAL, delete=False, mode="w", encoding="utf-8",
                                     newline="\n") as f:
        f.write(value)
    os.replace(f.name, path)


def validate(c):
    template = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    if not isinstance(c, dict) or set(c) != set(template):
        raise SystemExit("Сверьте набор полей с deploy/config.example.json")
    for k, v in c.items():
        if not isinstance(v, str) or not v.strip() or v != v.strip() or not v.isprintable():
            raise SystemExit("Заполните строковое поле " + k)
        if k.endswith("_URL") or k == "BITRIX_WEBHOOK":
            u = urlsplit(v)
            if (u.scheme != "https" or not u.hostname or u.username is not None or
                    u.query or u.fragment or " " in v or "\\" in v or v == template[k]):
                raise SystemExit("Проверьте HTTPS-адрес " + k)
            if k == "WEB_PUBLIC_URL" and u.path.strip("/"):
                raise SystemExit("Для сайта нужен отдельный домен без подкаталога")
            c[k] = v.rstrip("/")
    for k, pattern in {
        "TELEGRAM_API_ID": r"[1-9]\d{0,14}",
        "TELEGRAM_API_HASH": r"[0-9a-fA-F]{32}",
        "BOT_TOKEN": r"[0-9]+:[\w-]{25,}",
        "BOT_ADMIN_TELEGRAM_IDS": r"[1-9]\d{0,17}",
        "WEB_ADMIN_UID": r"[\w.@+-]{1,128}",
        "STAFF_MAIL_DOMAIN": r"[\w.-]+\.[\w-]+",
    }.items():
        if not re.fullmatch(pattern, c[k]):
            raise SystemExit("Проверьте " + k)
    if c["WEB_ADMIN_UID"].lower() == "meeting_bot" or c["STAFF_MAIL_DOMAIN"] == "example.org":
        raise SystemExit("Укажите личный UID администратора и домен организации")
    if len({v.casefold() for k, v in c.items() if k.endswith("_GROUP")}) != 3:
        raise SystemExit("Назначьте три разные группы OIDC")
    hook = urlsplit(c["BITRIX_WEBHOOK"])
    match = re.fullmatch(r"/rest/([1-9][0-9]{0,17})/[A-Za-z0-9]+", hook.path)
    if not match:
        raise SystemExit("Ожидается вебхук Битрикс24 /rest/ID/token/")
    c.update(WEB_BITRIX_AUTHOR=match[1], BITRIX_HOST=hook.netloc,
             NEXTCLOUD_BASE_URL=c["NEXTCLOUD_PUBLIC_URL"],
             TRANSCRIBER_WEB_URL=c["WEB_PUBLIC_URL"],
             ALLOWED_TELEGRAM_USER_IDS=c["BOT_ADMIN_TELEGRAM_IDS"],
             BITRIX_RECORDING_TELEGRAM_ID=c["BOT_ADMIN_TELEGRAM_IDS"],
             BITRIX_RECORDING_NEXTCLOUD_UID=c["WEB_ADMIN_UID"])


def configure(c):
    groups = {
        "common": "WEB_PUBLIC_URL WEB_ADMIN_UID WEB_BITRIX_AUTHOR BITRIX_HOST STAFF_MAIL_DOMAIN "
                  "NEXTCLOUD_PUBLIC_URL NEXTCLOUD_BASE_URL BOOKSTACK_URL TRANSCRIBER_WEB_URL "
                  "OIDC_ADMIN_GROUP OIDC_EDITOR_GROUP OIDC_VIEWER_GROUP",
        "bot": "BOT_TOKEN BOT_ADMIN_TELEGRAM_IDS ALLOWED_TELEGRAM_USER_IDS NEXTCLOUD_PASSWORD "
               "BITRIX_RECORDING_TELEGRAM_ID BITRIX_RECORDING_NEXTCLOUD_UID OPENAI_API_KEY OPENAI_MODEL",
        "cloud": "NEXTCLOUD_PASSWORD",
        "dashboard": "OIDC_CLIENT_ID OIDC_DISCOVERY_URL",
        "telegram": "TELEGRAM_API_ID TELEGRAM_API_HASH",
    }
    for name, keys in groups.items():
        write_private(LOCAL / (name + ".env"), "".join(f"{k}={c[k]}\n" for k in keys.split()))
    write_private(LOCAL / "oidc", c["OIDC_CLIENT_SECRET"])
    write_private(LOCAL / "bitrix", c["BITRIX_WEBHOOK"] + "/")


def models(archive, check):
    lines = (ROOT / "deploy/voice.sha256").read_text().splitlines()
    expected = {name: digest for digest, name in (line.split() for line in lines)}
    target = ROOT / "models"
    with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
        if archive:
            with tarfile.open(archive, "r:") as tar:
                seen = set()
                for member in tar:
                    if (member.name not in expected or not member.isfile() or member.name in seen
                            or member.size > 400_000_000):
                        raise SystemExit("Некорректный архив моделей")
                    seen.add(member.name)
                    out = Path(tmp) / member.name
                    out.parent.mkdir(parents=True, exist_ok=True)
                    with out.open("xb") as f:
                        shutil.copyfileobj(tar.extractfile(member), f)
        source = Path(tmp) if archive else target
        for name, digest in expected.items():
            path = source / name
            if not path.is_file():
                raise SystemExit("Нет файла " + name + ". Передайте --models с путём к архиву.")
            h = hashlib.sha256()
            with path.open("rb") as f:
                for block in iter(lambda: f.read(1048576), b""):
                    h.update(block)
            if h.hexdigest() != digest:
                raise SystemExit("Ошибка SHA-256 " + name)
        if archive and not check:
            for name in expected:
                out = target / name
                out.parent.mkdir(parents=True, exist_ok=True)
                os.replace(source / name, out)
                out.chmod(0o644)
                out.parent.chmod(0o755)
    print("SHA-256 OK", len(expected))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--init", action="store_true")
    mode.add_argument("--check", action="store_true")
    parser.add_argument("--models", type=Path)
    args = parser.parse_args()
    archive = args.models.resolve() if args.models else None
    os.chdir(ROOT)
    os.umask(0o077)
    LOCAL.mkdir(exist_ok=True, mode=0o700)
    LOCAL.chmod(0o700)
    if args.init:
        with CONFIG.open("xb") as f:
            f.write(EXAMPLE.read_bytes())
        print("Заполните .local/config.json")
        return
    if not CONFIG.exists():
        raise SystemExit("Сначала выполните python3 install.py --init")
    CONFIG.chmod(0o600)
    c = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
    validate(c)
    if not args.check:
        subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"], check=True)
        if subprocess.check_output(["docker", "ps", "-q", "--filter",
                                    "label=com.docker.compose.project=transcriber"]).strip():
            raise SystemExit("Сначала завершите задания и остановите проект transcriber")
    models(archive, args.check)
    if args.check:
        with tempfile.TemporaryDirectory() as tmp:
            check_dir = Path(tmp)
            shutil.copyfile(ROOT / "compose.yaml", check_dir / "compose.yaml")
            (check_dir / ".local").mkdir()
            for name in ("common.env", "bot.env", "telegram.env", "cloud.env", "dashboard.env", "oidc", "bitrix"):
                (check_dir / ".local" / name).touch()
            compose("-f", str(check_dir / "compose.yaml"), "config", "-q")
        print("Конфигурация проверена локально. Подключения к интеграциям не проверялись.")
        return
    configure(c)
    compose("config", "-q")
    compose("build", "core", "voices", "recorder")
    run = ("run", "--rm", "--no-deps")
    compose(*run, "-e", "HF_HUB_OFFLINE=0", "core", "python", "preload_asr.py")
    compose("up", "-d", "moderator")
    for _ in range(30):
        try:
            compose("exec", "-T", "moderator", "ollama", "list", capture=True)
            break
        except subprocess.CalledProcessError:
            time.sleep(2)
    else:
        raise SystemExit("Ollama не отвечает")
    compose("exec", "-T", "moderator", "ollama", "pull", MODEL)
    compose(*run, "core", "python", "bootstrap.py", "--cloud")
    if not (LOCAL / "meeting-record-v1").exists():
        compose(*run, "core", "python", "-c",
                "import asyncio, meeting_record; asyncio.run(meeting_record.install())")
        write_private(LOCAL / "meeting-record-v1", "installed")
    compose("up", "-d", "--no-build", "--wait", "--wait-timeout", "300")
    subprocess.run(["sh", "docs/handbook/check.sh"], check=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, tarfile.TarError, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error)) from None
