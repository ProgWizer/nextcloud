"""Provision a separate Nextcloud on a fresh host with a local HTTPS proxy."""
import argparse
from pathlib import Path
import re
import secrets
import subprocess
import os

root = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("domain")
args = parser.parse_args()
if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*\.[a-z]{2,}", args.domain):
    parser.error("Укажите DNS-имя облака без схемы и порта")
os.chdir(root)
os.umask(0o077)
local = root / ".local"
local.mkdir(mode=0o700, exist_ok=True)
env = local / "nextcloud.env"
if not env.exists():
    with env.open("x") as f:
        for name in ("DB_ROOT_PASSWORD", "DB_PASSWORD", "NEXTCLOUD_ADMIN_PASSWORD"):
            print(name + "=" + secrets.token_hex(24), file=f)
        print("NEXTCLOUD_ADMIN_USER=cloudadmin", file=f)
        print("NEXTCLOUD_TRUSTED_DOMAINS=" + args.domain, file=f)
elif "NEXTCLOUD_TRUSTED_DOMAINS=" + args.domain not in env.read_text().splitlines():
    parser.error("Домен уже настроенного облака отличается")
cmd = ["docker", "compose", "--env-file", str(env), "-f", "deploy/nextcloud.yml"]
subprocess.run(cmd + ["up", "-d", "--wait", "--wait-timeout", "600"], check=True)
occ = cmd + ["exec", "-T", "--user", "www-data", "nextcloud", "php", "occ"]
subprocess.run(occ + ["status"], check=True)
subprocess.run(occ + ["background:cron"], check=True)
print("Nextcloud доступен на 127.0.0.1:8080. Данные администратора в .local/nextcloud.env")
