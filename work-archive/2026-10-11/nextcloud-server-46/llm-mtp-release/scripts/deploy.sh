#!/usr/bin/env bash
set -Eeuo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
MODE="${1:-bot}"

if [[ "$MODE" != "bot" && "$MODE" != "--all" ]]; then
  echo "Использование: $0 [bot|--all]" >&2
  exit 2
fi

command -v docker >/dev/null || { echo "Не найден Docker CLI." >&2; exit 1; }
docker info >/dev/null

if [[ "$MODE" == "--all" ]]; then
  docker compose -f "$ROOT_DIR/docker-compose.yml" config --quiet
fi
BOT_COMPOSE=(-f "$ROOT_DIR/tgbot/compose.yml" -f "$ROOT_DIR/tgbot/compose.fast.yml")
docker compose "${BOT_COMPOSE[@]}" config --quiet

docker network inspect nextcloud_default >/dev/null
docker volume inspect nextcloud_moderation_models >/dev/null

if [[ "$MODE" == "--all" ]]; then
  docker compose -f "$ROOT_DIR/docker-compose.yml" up -d
fi

docker compose "${BOT_COMPOSE[@]}" build tgbot
# Only public model weights are fetched here, before any bot restart or user data.
docker compose "${BOT_COMPOSE[@]}" run --rm --no-deps -e HF_HUB_OFFLINE=0 \
  --entrypoint python tgbot preload_asr.py

# Existing dependencies retain their current configuration during a bot-only update.
if [[ "$MODE" == "--all" ]]; then
  docker compose "${BOT_COMPOSE[@]}" up -d tgbot
else
  docker compose "${BOT_COMPOSE[@]}" up -d --no-deps tgbot
fi

echo "Ожидаю готовности Telegram-бота…"
for attempt in $(seq 1 36); do
  health="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}missing{{end}}' nextcloud-tgbot 2>/dev/null || true)"
  if [[ "$health" == "healthy" ]]; then
    break
  fi
  if [[ "$health" == "unhealthy" || "$health" == "missing" ]]; then
    docker compose -f "$ROOT_DIR/tgbot/compose.yml" ps
    docker compose -f "$ROOT_DIR/tgbot/compose.yml" logs --tail=80 tgbot
    echo "Контейнер бота не прошёл проверку готовности (статус: $health)." >&2
    exit 1
  fi
  sleep 10
done

health="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}missing{{end}}' nextcloud-tgbot 2>/dev/null || true)"
if [[ "$health" != "healthy" ]]; then
  docker compose -f "$ROOT_DIR/tgbot/compose.yml" ps
  echo "Бот не стал готов за 6 минут (статус: $health)." >&2
  exit 1
fi

docker compose -f "$ROOT_DIR/tgbot/compose.yml" ps
if [[ "$MODE" == "--all" ]]; then
  docker compose -f "$ROOT_DIR/docker-compose.yml" exec -T -u www-data nextcloud php occ status
fi
echo "Развёртывание завершено. Для входящего Telegram-теста используйте только синтетическую запись."
