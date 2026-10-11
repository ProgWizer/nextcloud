#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
MODE="${1:-bot}"
case "$MODE" in bot|--all|--check) ;; *)
  echo "Использование: $0 [bot|--all|--check]" >&2; exit 2 ;; esac

command -v docker >/dev/null || { echo "Не найден Docker CLI." >&2; exit 1; }
command -v flock >/dev/null || { echo "Нужен flock из util-linux для координации обновления и backup." >&2; exit 1; }
docker info >/dev/null
for path in "$ROOT_DIR/.env" "$ROOT_DIR/tgbot/.env"; do
  [[ -f "$path" ]] || { echo "Сначала заполните оба env-файла по шаблонам." >&2; exit 1; }
done

MAIN=(docker compose --project-directory "$ROOT_DIR" --env-file "$ROOT_DIR/.env" -f "$ROOT_DIR/docker-compose.yml")
BOT=(docker compose --project-directory "$ROOT_DIR/tgbot" --env-file "$ROOT_DIR/.env" --env-file "$ROOT_DIR/tgbot/.env" -f "$ROOT_DIR/tgbot/compose.yml" -f "$ROOT_DIR/tgbot/compose.fast.yml")
BACKUP=(docker compose --project-directory "$ROOT_DIR/backup" --env-file "$ROOT_DIR/.env" -f "$ROOT_DIR/backup/compose.yml")
# Scope backup bind mounts to this installation, including custom project paths.
backup_compose() { BACKUP_ROOT="$ROOT_DIR" "${BACKUP[@]}" "$@"; }
if [[ -n "${DEPLOY_BOT_OVERRIDE:-}" ]]; then
  [[ -f "$DEPLOY_BOT_OVERRIDE" ]] || { echo "Не найден дополнительный Compose-файл." >&2; exit 1; }
  BOT+=(-f "$DEPLOY_BOT_OVERRIDE")
fi
"${MAIN[@]}" config --quiet
"${BOT[@]}" config --quiet
backup_compose config --quiet
if [[ -f "$ROOT_DIR/monitor/deploy.sh" ]]; then
  bash "$ROOT_DIR/monitor/deploy.sh" --check
fi
BACKUP_ENABLED="$(backup_compose config --format json | docker run --rm -i --network none \
  -v "$ROOT_DIR/scripts/deploy-config.py:/deploy-config.py:ro" \
  python:3.12-slim python /deploy-config.py backup-enabled)"
BACKUP_STARTUP_TIMEOUT="$(backup_compose config --format json | docker run --rm -i --network none \
  -v "$ROOT_DIR/scripts/deploy-config.py:/deploy-config.py:ro" \
  python:3.12-slim python /deploy-config.py backup-startup-timeout)"
if [[ "$MODE" == "--check" ]]; then
  echo "Конфигурация Compose корректна. Установка и готовность сервисов ещё не проверены."
  exit 0
fi

mkdir -p -m 700 "$ROOT_DIR/backups/system"
exec {STATE_LOCK}>"$ROOT_DIR/backups/system/.lock"
flock -n "$STATE_LOCK" || { echo "Другая установка, резервирование или восстановление обслуживания уже выполняется." >&2; exit 1; }
# Kernel lock survives neither SIGKILL nor a host restart. An orphaned private
# work directory cannot block another deployment or be reused for credentials.
LOCK="$(mktemp -d "$ROOT_DIR/.deploy-work.XXXXXXXX")"
cleanup() {
  [[ ! -f "$LOCK/bootstrap.env" ]] || rm -- "$LOCK/bootstrap.env"
  rmdir "$LOCK"
}
trap cleanup EXIT

# JSON contains credentials: it passes directly into a temporary container.
# Only four non-secret identifiers are returned; env values are never logged.
PARAMS="$("${BOT[@]}" config --format json | docker run --rm -i --network none \
  -v "$ROOT_DIR/scripts/deploy-config.py:/deploy-config.py:ro" \
  python:3.12-slim python /deploy-config.py)"
mapfile -t VALUES <<< "$PARAMS"
[[ "${#VALUES[@]}" -eq 4 ]] || { echo "Некорректные параметры развёртывания." >&2; exit 1; }
NC_NETWORK="${VALUES[0]}"
MODEL_VOLUME="${VALUES[1]}"
MODERATOR_IMAGE="${VALUES[2]}"
MODERATOR_MODEL="${VALUES[3]}"

if [[ "$MODE" == "--all" ]]; then
  # Nextcloud creates its network on a clean host before the bot checks it.
  "${MAIN[@]}" up -d --wait --wait-timeout 300
  docker network inspect "$NC_NETWORK" >/dev/null
  # Parse Compose env semantics (including quoted values) without exposing secrets in argv/logs.
  "${BOT[@]}" config --format json | docker run --rm -i --network none \
    -v "$ROOT_DIR/scripts/deploy-config.py:/deploy-config.py:ro" -v "$LOCK:/output" \
    python:3.12-slim python /deploy-config.py bootstrap-env /output/bootstrap.env
  NC_ID="$("${MAIN[@]}" ps -q nextcloud)"
  [[ -n "$NC_ID" ]] || { echo "Не найден контейнер Nextcloud." >&2; exit 1; }
  NC_IMAGE="$(docker inspect --format '{{.Image}}' "$NC_ID")"
  # Read source through stdin: a privately extracted (0600) project must still
  # work as www-data, without changing ownership or loosening file permissions.
  docker run --rm -i --network "$NC_NETWORK" --volumes-from "$NC_ID" --user www-data \
    --env-file "$LOCK/bootstrap.env" --entrypoint php "$NC_IMAGE" \
    < "$ROOT_DIR/scripts/bootstrap-nextcloud.php"
  if ! docker volume inspect "$MODEL_VOLUME" >/dev/null 2>&1; then
    docker volume create "$MODEL_VOLUME" >/dev/null
  fi
  # Only public model weights are mounted in these provisioning containers.
  # Existing models are checked offline and never pulled again on an update.
  if ! docker run --rm --network none -v "$MODEL_VOLUME:/root/.ollama" \
      -e OLLAMA_NO_CLOUD=1 -e MODEL="$MODERATOR_MODEL" --entrypoint sh "$MODERATOR_IMAGE" -c \
      'ollama serve >/dev/null 2>&1 & server=$!; trap "kill $server" EXIT; for n in 1 2 3 4 5; do ollama show "$MODEL" >/dev/null 2>&1 && exit 0; sleep 1; done; exit 1'; then
    docker run --rm -v "$MODEL_VOLUME:/root/.ollama" \
      -e OLLAMA_NO_CLOUD=1 -e MODEL="$MODERATOR_MODEL" --entrypoint sh "$MODERATOR_IMAGE" -c \
      'ollama serve >/dev/null 2>&1 & server=$!; trap "kill $server" EXIT; for n in 1 2 3 4 5 6 7 8 9 10; do ollama list >/dev/null 2>&1 && ready=yes && break; sleep 1; done; test "${ready:-}" = yes; ollama pull "$MODEL"'
  fi
else
  docker network inspect "$NC_NETWORK" >/dev/null
  docker volume inspect "$MODEL_VOLUME" >/dev/null
fi

"${BOT[@]}" build tgbot
"${BOT[@]}" run --rm --no-deps -e HF_HUB_OFFLINE=0 --entrypoint python tgbot preload_asr.py
if [[ "$MODE" == "--all" ]]; then
  "${BOT[@]}" run --rm --no-deps --entrypoint python tgbot bootstrap_sources.py
  "${BOT[@]}" up -d --wait --wait-timeout 360 tgbot
else
  "${BOT[@]}" up -d --no-deps --wait --wait-timeout 360 tgbot
fi

"${BOT[@]}" ps
"${MAIN[@]}" exec -T -u www-data nextcloud php occ status
cleanup
trap - EXIT
flock -u "$STATE_LOCK"
exec {STATE_LOCK}>&-
if [[ "$MODE" == "--all" ]]; then
  if [[ "$BACKUP_ENABLED" == "1" ]]; then
    backup_compose build backup
    backup_compose run --rm --no-deps backup preflight
    # The scheduler creates its first encrypted snapshot before reporting healthy.
    # It takes the common state lock itself; no publication or external retry occurs.
    echo "Ожидаю первую резервную копию и готовность backup (до $BACKUP_STARTUP_TIMEOUT сек.; первый экспорт образов может занять больше 20 минут)."
    backup_compose up -d --wait --wait-timeout "$BACKUP_STARTUP_TIMEOUT" backup
    backup_compose ps
  else
    backup_compose stop --timeout 900 backup
    echo "Расписание резервирования остановлено через BACKUP_ENABLED=0. Для проду требуется проверенная копия и расписание."
  fi
  if [[ -f "$ROOT_DIR/monitor/deploy.sh" ]]; then
    bash "$ROOT_DIR/monitor/deploy.sh" up
  fi
fi
echo "Сервисы запущены. Проверьте входящий Telegram-сценарий на синтетической записи."
