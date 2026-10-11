#!/usr/bin/env bash
# Manage one installed service without deleting its persistent state.
set -Eeuo pipefail
umask 077
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
SERVICE="${1:-}"
ACTION="${2:-check}"
case "$SERVICE" in nextcloud|db|redis|cron|tgbot|telegram-bot-api|moderator|backup|monitor) ;; *)
  echo "Сервис: nextcloud|db|redis|cron|tgbot|telegram-bot-api|moderator|backup|monitor" >&2; exit 2 ;; esac
case "$ACTION" in check|up|stop|status|logs) ;; *)
  echo "Действие: check|up|stop|status|logs" >&2; exit 2 ;; esac
[[ "$#" -le 2 ]] || { echo "Лишние аргументы." >&2; exit 2; }
command -v docker >/dev/null || { echo "Не найден Docker CLI." >&2; exit 1; }
[[ -f "$ROOT/.env" ]] || { echo "Заполните .env по .env.example." >&2; exit 1; }
case "$SERVICE" in
  nextcloud|db|redis|cron)
    COMPOSE=(docker compose --project-directory "$ROOT" --env-file "$ROOT/.env" -f "$ROOT/docker-compose.yml") ;;
  tgbot|telegram-bot-api|moderator)
    [[ -f "$ROOT/tgbot/.env" ]] || { echo "Заполните tgbot/.env по шаблону." >&2; exit 1; }
    COMPOSE=(docker compose --project-directory "$ROOT/tgbot" --env-file "$ROOT/.env" --env-file "$ROOT/tgbot/.env" -f "$ROOT/tgbot/compose.yml" -f "$ROOT/tgbot/compose.fast.yml") ;;
  backup)
    export BACKUP_ROOT="$ROOT"
    COMPOSE=(docker compose --project-directory "$ROOT/backup" --env-file "$ROOT/.env" -f "$ROOT/backup/compose.yml") ;;
  monitor)
    export MONITOR_ROOT="$ROOT"
    COMPOSE=(docker compose --project-directory "$ROOT/monitor" --env-file "$ROOT/.env" -f "$ROOT/monitor/compose.yml") ;;
esac
"${COMPOSE[@]}" config --quiet
case "$ACTION" in
  check) echo "Конфигурация $SERVICE корректна; сервисы не менялись."; exit 0 ;;
  status) "${COMPOSE[@]}" ps -a "$SERVICE"; exit 0 ;;
  logs) "${COMPOSE[@]}" logs --tail=100 "$SERVICE"; exit 0 ;;
esac
# Delegate special provisioning to the same scripts used by the full installation.
if [[ "$ACTION" == up && "$SERVICE" == tgbot ]]; then
  exec bash "$ROOT/scripts/deploy.sh" bot
fi
if [[ "$SERVICE" == monitor ]]; then
  exec bash "$ROOT/monitor/deploy.sh" "$ACTION"
fi
docker info >/dev/null
command -v flock >/dev/null || { echo "Нужен flock из util-linux." >&2; exit 1; }
mkdir -p -m 700 "$ROOT/backups/system"
exec {LOCK}>"$ROOT/backups/system/.lock"
flock -n "$LOCK" || { echo "Сейчас выполняется установка или резервирование." >&2; exit 1; }
if [[ "$ACTION" == stop ]]; then
  TIMEOUT=60
  [[ "$SERVICE" != backup ]] || TIMEOUT=900
  "${COMPOSE[@]}" stop --timeout "$TIMEOUT" "$SERVICE"
elif [[ "$SERVICE" == backup ]]; then
  ENABLED="$("${COMPOSE[@]}" config --format json | docker run --rm -i --network none \
    -v "$ROOT/scripts/deploy-config.py:/deploy-config.py:ro" python:3.12-slim python /deploy-config.py backup-enabled)"
  [[ "$ENABLED" == 1 ]] || { echo "BACKUP_ENABLED=0; запуск резервирования отключён." >&2; exit 1; }
  TIMEOUT="$("${COMPOSE[@]}" config --format json | docker run --rm -i --network none \
    -v "$ROOT/scripts/deploy-config.py:/deploy-config.py:ro" python:3.12-slim python /deploy-config.py backup-startup-timeout)"
  "${COMPOSE[@]}" build backup
  "${COMPOSE[@]}" run --rm --no-deps backup preflight
  # The scheduler itself takes this lock for its first snapshot.
  flock -u "$LOCK"
  exec {LOCK}>&-
  "${COMPOSE[@]}" up -d --no-deps --wait --wait-timeout "$TIMEOUT" backup
else
  # Independent service maintenance never restarts its dependencies.
  # The full first installation is scripts/deploy.sh --all.
  "${COMPOSE[@]}" up -d --no-deps --wait --wait-timeout 300 "$SERVICE"
fi
"${COMPOSE[@]}" ps "$SERVICE"
