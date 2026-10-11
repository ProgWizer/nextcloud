# Redis

Кеш и блокировки Nextcloud, redis:7-alpine.

## Минимальные требования

Стартовый бюджет: **0.1 vCPU / 64 МиБ**. Кроме явно испытанных лимитов это инженерная оценка.
[Условия испытания и вся ВМ](../docs/RESOURCES.md). Диск: образ + volume + рост данных + копии.

## Env и связи

Переменные: REDIS_CONTAINER, REDIS_CPUS, REDIS_MEMORY, NEXTCLOUD_NETWORK_NAME. Заполняйте шаблоны непосредственно на сервере.

redis:6379 в сети Nextcloud, без внешнего порта; volume redis. [Схема взаимодействия](../docs/NETWORKING.md).

## Пошаговый запуск

1. Подготовьте ВМ и env по [общей инструкции](../docs/DEPLOYMENT.md).
2. На новой ВМ: `bash scripts/deploy.sh --all` из корня проекта.
3. Проверьте: `bash redis/deploy.sh check`.
4. Обновление установленного сервиса: `bash redis/deploy.sh up`.
   Его зависимости должны работать; скрипт их не перезапускает.
5. `bash redis/deploy.sh status`, затем проверка:

```bash
docker compose exec -T redis redis-cli ping
```

Журнал: `bash redis/deploy.sh logs`. Остановка: `bash redis/deploy.sh stop`.
Скрипт вызывает [scripts/service.sh](../scripts/service.sh), использует Docker и
общую блокировку обслуживания. Постоянные данные при stop сохраняются.

## Ограничения

Ожидается PONG. Остановка влияет на операции Nextcloud; кеш не заменяет копию файлов/БД.
