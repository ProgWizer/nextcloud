"""Verify Compose rendering with dummy credentials in a disposable directory."""
from pathlib import Path
import tempfile
import shutil
import sys
import json
import subprocess

root = Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory() as tmp:
    path = Path(tmp)
    for name in ("install.py", "compose.yaml"):
        shutil.copy(root / name, path)
    shutil.copytree(root / "deploy", path / "deploy")
    cmd = [sys.executable, "install.py"]
    subprocess.run(cmd + ["--init"], cwd=path, check=True)
    file = path / ".local/config.json"
    assert subprocess.run(cmd + ["--check"], cwd=path).returncode
    config = json.loads(file.read_text().replace("example.org", "example.test"))
    config.update(WEB_ADMIN_UID="tester", BOT_ADMIN_TELEGRAM_IDS="456",
                  TELEGRAM_API_ID="123", TELEGRAM_API_HASH="0"*32,
                  BITRIX_WEBHOOK="https://crm.example.test/rest/321/test/",
                  BOT_TOKEN="123:" + "a"*30, OIDC_CLIENT_SECRET="fake",
                  OIDC_CLIENT_ID="demo", NEXTCLOUD_PASSWORD="fake$word",
                  OPENAI_API_KEY="dummy", OPENAI_MODEL="test")
    file.write_text(json.dumps(config))
    subprocess.run(cmd + ["--check", "--models", str(Path(sys.argv[1]).resolve())], cwd=path, check=True)
    subprocess.run(cmd[:1] + ["-c", """
import install as i
c = i.json.loads(i.CONFIG.read_text())
i.validate(c)
i.configure(c)
i.compose('config','-q')
assert 'NEXTCLOUD_PASSWORD=fake$word' in (i.LOCAL/'bot.env').read_text()
assert 'BOT_TOKEN' not in (i.LOCAL/'dashboard.env').read_text()
"""], cwd=path, check=True)
    print("PASS installer")
