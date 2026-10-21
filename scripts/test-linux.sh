#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
TASK_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
[[ "$(uname -s)" == "Linux" ]] || { echo "Нужен Linux с Docker Engine и Compose." >&2; exit 2; }
command -v docker >/dev/null
docker info >/dev/null
mkdir -p -- "$TASK_ROOT/backups/linux-checks"
LINUX_TEST_RESULTS="$(mktemp -d "$TASK_ROOT/backups/linux-checks/run-XXXXXXXX")"
export LINUX_TEST_RESULTS
COMPOSE=(docker compose --env-file /dev/null --project-directory "$TASK_ROOT" -p meeting-linux-checks -f "$TASK_ROOT/compose.linux-tests.yml")
"${COMPOSE[@]}" config --quiet
"${COMPOSE[@]}" build linux-tests
echo "Синтетическая проверка без сети, рабочих volumes, Docker socket и секретов."
echo "Результаты: $LINUX_TEST_RESULTS"
"${COMPOSE[@]}" run --rm --no-deps --user "$(id -u):$(id -g)" linux-tests
