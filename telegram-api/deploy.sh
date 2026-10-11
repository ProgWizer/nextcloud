#!/usr/bin/env bash
set -Eeuo pipefail
DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec bash "$DIR/../scripts/service.sh" telegram-bot-api "${1:-check}" "${@:2}"
