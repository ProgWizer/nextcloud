#!/usr/bin/env bash
set -Eeuo pipefail
ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
# Builds an optional test image. No production env, volumes or network are used.
IMAGE="meetingbot-telegram-egress:synthetic-check"
docker build -t "$IMAGE" "$ROOT_DIR/telegram-api/egress"
docker run --rm --init --network none --cap-add NET_ADMIN --read-only \
  --tmpfs /tmp:rw,nosuid,nodev,size=16m --security-opt no-new-privileges:true \
  --mount "type=bind,source=$ROOT_DIR/scripts/test_telegram_egress_linux.py,target=/fixture.py,readonly" \
  --entrypoint python3 "$IMAGE" /fixture.py
