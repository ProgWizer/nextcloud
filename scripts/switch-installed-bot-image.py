"""Switch the installed bot to a prepared image and restore the old image on failure."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile

spec = importlib.util.spec_from_file_location("installed_bot", Path(__file__).with_name("deploy-installed-bot.py"))
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)


def main(old_path, tag, image_id, admin_ids=None):
    old_path = deploy.private_file(old_path)
    old = json.loads(old_path.read_text())
    deploy.require(os.geteuid() == 0 and deploy.SHA.fullmatch(image_id), "Нужны sudo и точный ID образа.")
    actual = deploy.docker("image", "inspect", "--format", "{{.Id}}", tag,
                           message="Образ не найден.").decode().strip()
    deploy.require(actual == image_id, "Образ не совпадает с переданным ID.")
    with deploy.locked(Path(old["lock"]), True):
        old_profiles = deploy.load_profiles(old)
        current = old_profiles[1]["tgbot"]
        deploy.require(current and current["State"]["Running"], "Рабочий бот не найден.")
        ident = current["Id"]
        check_jobs = (
            "import workflow_store as s; context=s._connect(); db=context.__enter__(); "
            "tables={row[0] for row in db.execute(\"SELECT name FROM sqlite_master WHERE type='table'\")}; "
            "assert 'telemost_jobs' not in tables or not db.execute(\"SELECT 1 FROM telemost_jobs WHERE state IN ('queued','submitted') LIMIT 1\").fetchone(); "
            "assert 'zoom_jobs' not in tables or not db.execute(\"SELECT 1 FROM zoom_jobs WHERE state='waiting' LIMIT 1\").fetchone(); "
            "assert not db.execute(\"SELECT 1 FROM media_jobs WHERE state IN ('queued','running') LIMIT 1\").fetchone()"
        )
        deploy.docker("exec", ident, "python", "-c", check_jobs,
                      message="Есть активная обработка или не удалось проверить очередь.")
        candidate = {**old, "images": {**old["images"], "tgbot": image_id}, "profiles": []}
        target = Path(tempfile.mkdtemp(prefix="installed-" + image_id[7:19] + "-",
                                       dir=old_path.parent.parent))
        for value in old["profiles"]:
            source = deploy.private_file(value)
            dest = target / source.name
            shutil.copy2(source, dest)
            compose = json.loads(dest.read_text())
            if "tgbot" in compose["services"]:
                service = compose["services"]["tgbot"]
                service["image"] = tag
                if admin_ids is not None:
                    import re
                    deploy.require(re.fullmatch(r"[1-9][0-9]{0,18}(,[1-9][0-9]{0,18})*", admin_ids),
                                   "Некорректные ID администраторов.")
                    env = service["environment"]
                    users = {value.strip() for value in env.get("ALLOWED_TELEGRAM_USER_IDS", "").split(",")
                             if value.strip()}
                    admins = set(admin_ids.split(","))
                    env["BOT_ADMIN_TELEGRAM_IDS"] = admin_ids
                    env["ALLOWED_TELEGRAM_USER_IDS"] = ",".join(sorted(users | admins))
                dest.write_text(json.dumps(compose))
            candidate["profiles"].append(str(dest))
            deploy.command(deploy.compose(dest, compose["name"]) + ["config", "--quiet"],
                           "Новый Compose не прошёл проверку.")
        manifest = target / "profile.json"
        manifest.touch(mode=0o600)
        manifest.write_text(json.dumps(candidate))
        old_args = old_profiles[0][-1][0]
        new_file = Path(candidate["profiles"][-1])
        new_args = deploy.compose(new_file, json.loads(new_file.read_text())["name"])
        up = ["up", "-d", "--no-build", "--pull", "never", "--no-deps",
              "--wait", "--wait-timeout", "180", "tgbot"]
        try:
            deploy.command(new_args + up, "Не удалось запустить новый образ.", timeout=230)
            profiles = deploy.load_profiles(candidate)
            new_id = profiles[1]["tgbot"]["Id"]
            deploy.docker("exec", new_id, "python", "/app/telegram_preflight.py",
                          message="Новый контейнер не подтвердил доступ к Telegram.")
        except (Exception, KeyboardInterrupt):
            deploy.command(old_args + up, "Автоматический откат не удался.", timeout=230)
            deploy.load_profiles(old)
            print("Прежний образ восстановлен.", file=sys.stderr)
            raise
        print("Новый профиль:", manifest)


if __name__ == "__main__":
    main(*sys.argv[1:])
