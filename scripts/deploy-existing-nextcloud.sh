#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
MODE="${1:-up}"
case "$MODE" in up|check|status|logs|stop) ;; *)
  echo "Использование: $0 [up|check|status|logs|stop] [--installed-profile /путь/profile.json]" >&2; exit 2 ;;
esac

if [[ $# == 3 && $2 == --installed-profile ]]; then
  exec python3 "$ROOT_DIR/scripts/deploy-installed-bot.py" "$MODE" "$3"
fi
[[ $# -le 1 ]] || { echo "Укажите режим и при необходимости --installed-profile." >&2; exit 2; }

command -v docker >/dev/null || { echo "Не найден Docker CLI." >&2; exit 1; }
BOT_ENV="$ROOT_DIR/tgbot/.env"
[[ -f "$BOT_ENV" ]] || { echo "Не найден $BOT_ENV. Создайте его на сервере по tgbot/.env.example." >&2; exit 1; }

BOT_SOURCE=(docker compose --project-directory "$ROOT_DIR/tgbot" --env-file "$BOT_ENV" \
  -f "$ROOT_DIR/tgbot/compose.yml" -f "$ROOT_DIR/tgbot/compose.fast.yml")
"${BOT_SOURCE[@]}" config --quiet
mapfile -t SERVICES < <("${BOT_SOURCE[@]}" config --services)
[[ " ${SERVICES[*]} " == *" tgbot "* && " ${SERVICES[*]} " == *" moderator "* && " ${SERVICES[*]} " == *" telegram-bot-api "* ]] || {
  echo "Compose бота не содержит ожидаемый набор сервисов." >&2; exit 1;
}
for service in nextcloud db redis cron; do
  [[ " ${SERVICES[*]} " != *" $service "* ]] || { echo "Запрещено запускать инфраструктурный сервис $service." >&2; exit 1; }
done

case "$MODE" in
  check)
    # Validate the transformed remote config below as well.
    ;;
  status)
    "${BOT_SOURCE[@]}" ps
    exit 0
    ;;
  logs)
    "${BOT_SOURCE[@]}" logs --tail=100 tgbot moderator telegram-bot-api
    exit 0
    ;;
  stop)
    command -v flock >/dev/null || { echo "Нужен flock из util-linux для координации с обслуживанием backup." >&2; exit 1; }
    docker info >/dev/null
    mkdir -p -m 700 "$ROOT_DIR/backups/system"
    exec {STATE_LOCK}>"$ROOT_DIR/backups/system/.lock"
    flock -n "$STATE_LOCK" || { echo "Другая установка, резервная копия или восстановление уже выполняется." >&2; exit 1; }
    "${BOT_SOURCE[@]}" stop --timeout 60 tgbot moderator telegram-bot-api
    exit 0
    ;;
esac

command -v flock >/dev/null || { echo "Нужен flock из util-linux для координации с обслуживанием backup." >&2; exit 1; }
docker info >/dev/null
LOCK="$(mktemp -d "$ROOT_DIR/.deploy-remote.XXXXXXXX")"
cleanup() { rm -f -- "$LOCK/remote-compose.json"; rmdir "$LOCK"; }
trap cleanup EXIT

# Compose JSON includes credentials. Pass it only to an isolated helper that
# writes a private config without the same-host Nextcloud network and returns
# only validated, non-secret model identifiers; never print the JSON.
PARAMS="$("${BOT_SOURCE[@]}" config --format json | docker run --rm -i --network none \
  -v "$ROOT_DIR/scripts/deploy-config.py:/deploy-config.py:ro" \
  -v "$LOCK:/output" --user "$(id -u):$(id -g)" \
  python:3.12-slim python /deploy-config.py remote-compose /output/remote-compose.json)"
mapfile -t VALUES <<< "$PARAMS"
[[ "${#VALUES[@]}" -eq 4 && "${VALUES[3]}" =~ ^[01]$ ]] || { echo "Некорректные параметры развёртывания." >&2; exit 1; }
MODEL_VOLUME="${VALUES[0]}"
MODERATOR_IMAGE="${VALUES[1]}"
MODERATOR_MODEL="${VALUES[2]}"
API_BUILD="${VALUES[3]}"
BOT=(docker compose --project-directory "$ROOT_DIR/tgbot" -f "$LOCK/remote-compose.json")
"${BOT[@]}" config --quiet
if [[ "$MODE" == check ]]; then
  echo "Удалённая конфигурация корректна. Доступность Nextcloud и Telegram проверяется при up."
  exit 0
fi

mkdir -p -m 700 "$ROOT_DIR/backups/system"
exec {STATE_LOCK}>"$ROOT_DIR/backups/system/.lock"
flock -n "$STATE_LOCK" || { echo "Другая установка, резервная копия или восстановление уже выполняется." >&2; exit 1; }

if ! docker volume inspect "$MODEL_VOLUME" >/dev/null 2>&1; then
  docker volume create "$MODEL_VOLUME" >/dev/null
fi

# Fetch only the public Qwen weights into the persistent local model volume.
# Meeting content is never passed to this one-off provisioning container.
if [[ "$API_BUILD" == 1 ]]; then
  "${BOT[@]}" pull moderator
  "${BOT[@]}" build telegram-bot-api
  # Probe through the proxy before replacing any working API container. This
  # helper receives only the proxy file, no API state or service credentials.
  "${BOT[@]}" run --rm --no-deps telegram-egress-check
else
  "${BOT[@]}" pull telegram-bot-api moderator
fi
if ! docker run --rm --network none -v "$MODEL_VOLUME:/root/.ollama" \
    -e OLLAMA_NO_CLOUD=1 -e MODEL="$MODERATOR_MODEL" --entrypoint sh "$MODERATOR_IMAGE" -c \
    'ollama serve >/dev/null 2>&1 & server=$!; trap "kill $server" EXIT; for n in 1 2 3 4 5; do ollama show "$MODEL" >/dev/null 2>&1 && exit 0; sleep 1; done; exit 1'; then
  docker run --rm -v "$MODEL_VOLUME:/root/.ollama" \
    -e OLLAMA_NO_CLOUD=1 -e MODEL="$MODERATOR_MODEL" --entrypoint sh "$MODERATOR_IMAGE" -c \
    'ollama serve >/dev/null 2>&1 & server=$!; trap "kill $server" EXIT; for n in 1 2 3 4 5 6 7 8 9 10; do ollama list >/dev/null 2>&1 && ready=yes && break; sleep 1; done; test "${ready:-}" = yes; ollama pull "$MODEL"'
fi

"${BOT[@]}" build tgbot
"${BOT[@]}" run --rm --no-deps --entrypoint python tgbot nextcloud_preflight.py
"${BOT[@]}" run --rm --no-deps asr-preload
"${BOT[@]}" up -d --wait --wait-timeout 300 moderator telegram-bot-api
"${BOT[@]}" run --rm --no-deps --entrypoint python tgbot telegram_preflight.py || {
  echo "Local Bot API не отвечает: проверьте исходящий доступ ВМ к Telegram и параметры прокси/VPN." >&2
  exit 1
}
"${BOT[@]}" up -d --no-deps --wait --wait-timeout 360 tgbot
"${BOT[@]}" ps
echo "Бот и его модели готовы. Основной Nextcloud, его контейнеры и volumes этим скриптом не запускались и не изменялись."
