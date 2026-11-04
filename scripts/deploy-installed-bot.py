"""Reapply an approved, image-pinned bot deployment across existing Compose projects."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

REQUIRED = {"telegram-bot-api", "moderator", "tgbot"}
OPTIONAL = {"telemost-recorder", "zoom-recorder"}
PROXY = "/run/secrets/telegram-egress.json"
SHA = re.compile(r"sha256:[a-f0-9]{64}")
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")
CLI_ENV = {key: value for key, value in os.environ.items() if not key.startswith("COMPOSE_")}


class DeploymentError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise DeploymentError(message)


def command(args, message, *, timeout=45, display=False):
    try:
        result = subprocess.run(args, capture_output=not display, timeout=timeout, env=CLI_ENV)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DeploymentError(message) from exc
    require(result.returncode == 0, message)
    return result.stdout


def docker(*args, message, timeout=45):
    return command(["docker", *args], message, timeout=timeout)


def private_file(value):
    path = Path(value)
    require(path.is_absolute() and not path.is_symlink(), "Укажите абсолютный путь к приватному файлу.")
    info = path.stat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077,
            "Приватный файл должен принадлежать запускающему пользователю и иметь права 600 или 400.")
    return path


def compose(path, project):
    # Ignore implicit .env and Compose CLI overrides for the pre-rendered profile.
    return ["docker", "compose", "--project-name", project, "--project-directory", str(path.parent),
            "--env-file", "/dev/null", "--file", str(path)]


@contextmanager
def locked(path, mutate):
    if not mutate:
        yield
        return
    require(path.is_absolute() and path.parent.is_dir(), "Укажите действующий общий файл блокировки backup.")
    fd = os.open(path, os.O_NOFOLLOW | os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "r+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise DeploymentError("Идёт другое развёртывание, резервное копирование или восстановление.") from exc
        yield


def installed_container(project, service, name, config_hash, image_id):
    filters = ["--filter", "label=com.docker.compose.project=" + project,
               "--filter", "label=com.docker.compose.service=" + service]
    ids = docker("ps", "-aq", *filters, message="Не удалось определить владельца " + service).split()
    # Filter by exact name as well. A container in a different project would cause
    # a late name collision after earlier services had already been started.
    named = docker("ps", "-aq", "--filter", "name=^/" + re.escape(name) + "$",
                   message="Не удалось проверить имя контейнера " + service).split()
    require(len(ids) <= 1 and ids == named, "Владение Compose или имя не совпадает для " + service)
    if not ids:
        return None
    item = json.loads(docker("inspect", "--type", "container", ids[0].decode(),
                            message="Не удалось прочитать контейнер " + service))[0]
    require(item["Config"]["Labels"].get("com.docker.compose.config-hash") == config_hash
            and item["Image"] == image_id and not item["HostConfig"].get("PortBindings")
            and item["HostConfig"]["RestartPolicy"]["Name"] == "unless-stopped",
            "Действующий контейнер отличается от согласованного профиля " + service)
    return item


def assert_single_token(token, expected):
    require(token, "В согласованном профиле отсутствует токен бота.")
    ids = docker("ps", "-q", message="Не удалось проверить единственный экземпляр бота.").split()
    if not ids:
        return
    running = json.loads(docker("inspect", "--type", "container", *[v.decode() for v in ids],
                                message="Не удалось проверить единственный экземпляр бота."))
    require(not any(item["Id"] != expected and "BOT_TOKEN=" + token in (item["Config"].get("Env") or [])
                    for item in running), "На этом Docker-хосте запущен другой контейнер с тем же токеном.")


def load_profiles(manifest):
    images = manifest["images"]
    require(REQUIRED <= images.keys() <= REQUIRED | OPTIONAL and all(SHA.fullmatch(v) for v in images.values()),
            "Укажите закреплённый локальный образ каждого сервиса.")
    profiles, containers, proxy, token = [], {}, None, None
    for group in manifest["profiles"]:
        path = private_file(group)
        project = json.loads(path.read_text())["name"]
        require(NAME.fullmatch(project), "В приватном профиле требуется имя Compose-проекта.")
        args = compose(path, project)
        message = "Не удалось проверить приватный профиль Compose."
        config = json.loads(command(args + ["config", "--format", "json"], message))
        hashes = dict(line.split() for line in command(args + ["config", "--hash=*"], message).decode().splitlines())
        targets = config["services"]
        require(targets and targets.keys() <= images.keys() and not targets.keys() & containers.keys(),
                "Профили должны содержать только согласованные сервисы бота, по одному разу.")
        for volume in config.get("volumes", {}).values():
            docker("volume", "inspect", volume["name"], message="Рабочий Docker volume отсутствует.")
        for network in config.get("networks", {}).values():
            docker("network", "inspect", network["name"], message="Рабочая Docker-сеть отсутствует.")
        for service, spec in targets.items():
            require(spec.get("image") and not (spec.get("build") or spec.get("ports")
                    or spec.get("privileged") or spec.get("network_mode")) and spec.get("restart") == "unless-stopped"
                    and spec.get("scale", 1) == spec.get("deploy", {}).get("replicas", 1) == 1,
                    "Профиль " + service + " должен использовать готовый образ и автозапуск во внутренней сети.")
            image_id = docker("image", "inspect", "--format", "{{.Id}}", spec["image"],
                              message="Требуемый локальный образ отсутствует для " + service).decode().strip()
            require(image_id == images[service], "Изменился локальный образ " + service)
            name = spec.get("container_name") or f"{project}-{service}-1"
            require(NAME.fullmatch(name), "Некорректное имя контейнера " + service)
            containers[service] = installed_container(project, service, name, hashes[service], image_id)
            if service == "tgbot":
                token = spec.get("environment", {}).get("BOT_TOKEN", "").replace("$$", "$")
            elif service == "telegram-bot-api":
                mount = next((v for v in spec.get("volumes", []) if v.get("target") == PROXY), {})
                env = spec.get("environment", {})
                require(mount.get("type") == "bind" and mount.get("read_only")
                        and env.get("TELEGRAM_EGRESS_REQUIRED") == "1",
                        "Local Bot API требует согласованный прокси с монтированием только для чтения.")
                proxy_path = private_file(mount["source"])
                require("," not in str(proxy_path), "Недопустимый путь к файлу прокси.")
                api_networks = list(spec["networks"])
                require(len(api_networks) == 1, "Local Bot API должен использовать одну сеть.")
                proxy = (str(proxy_path), config["networks"][api_networks[0]]["name"], image_id)
        profiles.append((args, list(targets)))
    require(containers.keys() == images.keys(), "Манифест и Compose-профили содержат разные сервисы.")
    require("tgbot" in profiles[-1][1] and REQUIRED - {"tgbot"} <= containers.keys() - set(profiles[-1][1]),
            "Разместите Local Bot API и модератор перед профилем бота.")
    assert_single_token(token, (containers["tgbot"] or {}).get("Id"))
    return profiles, containers, proxy


def apply(mode, profiles, containers, proxy):
    if mode == "check":
        print("Состав, владельцы, рабочие тома и закреплённые образы проверены.")
        return
    if mode == "up":
        source, network, image = proxy
        docker("run", "--rm", "--pull", "never", "--network", network, "--read-only",
               "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
               "--mount", f"type=bind,src={source},dst={PROXY},readonly",
               "--entrypoint", "python3", image, "/opt/telegram-egress/egress_runtime.py", "--probe",
               message="Проверка выхода Local Bot API через прокси завершилась ошибкой.", timeout=60)
        for args, services in profiles:
            command(args + ["up", "-d", "--no-build", "--pull", "never", "--no-deps", "--no-recreate",
                            "--wait", "--wait-timeout", "180", *services],
                    "Не удалось применить профиль " + ", ".join(services), timeout=210)
        bot = containers["tgbot"]
        if bot is None:
            bot = load_profiles_after_start(profiles)
        docker("exec", bot["Id"], "python", "/app/telegram_preflight.py",
               message="Local Bot API не подтвердил доступ к Telegram.")
        print("Профили применены, выход через прокси и доступ к Telegram подтверждены.")
        return
    if mode == "stop":
        for args, services in reversed(profiles):
            command(args + ["stop", "--timeout", "60", *services],
                    "Не удалось остановить " + ", ".join(services), timeout=100)
        return
    for args, services in profiles:
        selected = ["ps", "-a"] if mode == "status" else ["logs", "--tail", "100"]
        command(args + selected + services, "Не удалось прочитать состояние сервисов.", display=True)


def load_profiles_after_start(profiles):
    args, _ = profiles[-1]
    ident = command(args + ["ps", "-q", "tgbot"], "Новый контейнер бота не найден.").decode().strip()
    require(re.fullmatch(r"[a-f0-9]{12,64}", ident), "Ожидался один новый контейнер бота.")
    return {"Id": ident}


def main():
    mode, path = sys.argv[1:]
    try:
        require(mode in {"up", "check", "status", "logs", "stop"}, "Неизвестный режим развёртывания.")
        manifest = json.loads(private_file(path).read_text())
        with locked(Path(manifest["lock"]), mode in {"up", "stop"}):
            apply(mode, *load_profiles(manifest))
    except DeploymentError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (KeyError, OSError, TypeError, ValueError):
        print("Не удалось прочитать согласованный профиль или состояние Docker.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
