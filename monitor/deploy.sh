#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd -- "$DIR/.." && pwd)"
MODE="${1:---check}"
case "$MODE" in --check|up|stop) ;; *) echo "Использование: $0 [--check|up|stop]" >&2; exit 2 ;; esac
[[ -f "$ROOT/.env" ]] || { echo "Заполните корневой env по шаблону." >&2; exit 1; }
command -v flock >/dev/null
docker info >/dev/null
COMPOSE=(docker compose --project-directory "$DIR" --env-file "$ROOT/.env" -f "$DIR/compose.yml")
monitor_compose() { MONITOR_ROOT="$ROOT" "${COMPOSE[@]}" "$@"; }
monitor_compose config --quiet
ENABLED="$(monitor_compose config --format json | docker run --rm -i --network none \
  --mount "type=bind,src=$DIR,dst=/tool,readonly" \
  --entrypoint python python:3.12-slim /tool/validate_config.py)"
[[ "$ENABLED" == 0 || "$ENABLED" == 1 ]]
if [[ "$MODE" == "--check" ]]; then
  if [[ "${2:-}" == "--print-enabled" ]]; then echo "$ENABLED"
  else echo "Конфигурация мониторинга корректна; сервисы не менялись."; fi
  exit 0
fi
mkdir -p -m 700 "$ROOT/backups/system"
exec {LOCK}>"$ROOT/backups/system/.lock"
flock -n "$LOCK" || { echo "Сейчас выполняется установка или резервирование." >&2; exit 1; }
if [[ "$MODE" == "stop" || "$ENABLED" == 0 ]]; then
  monitor_compose stop --timeout 10 monitor
  echo "Мониторинг остановлен; данные состояния сохранены."
else
  monitor_compose up -d --wait --wait-timeout 120 monitor
  monitor_compose ps
fi
