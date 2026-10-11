# Фоновые задания Nextcloud

Контейнер с /cron.sh выполняет фоновые задания Nextcloud.

## Минимальные требования

Стартовый бюджет: **0.25 vCPU / 256 МиБ; тяжёлым заданиям планируйте 1 ГиБ**. Кроме явно испытанных лимитов это инженерная оценка.
[Условия испытания и вся ВМ](../docs/RESOURCES.md). Диск: образ + volume + рост данных + копии.

## Env и связи

Переменные: DB_PASSWORD, CRON_CONTAINER, CRON_CPUS, CRON_MEMORY, NEXTCLOUD_NETWORK_NAME. Заполняйте шаблоны непосредственно на сервере.

Общий volume nextcloud, db:3306, redis:6379; внешнего адреса нет. [Схема взаимодействия](../docs/NETWORKING.md).

## Пошаговый запуск

1. Подготовьте ВМ и env по [общей инструкции](../docs/DEPLOYMENT.md).
2. На новой ВМ: `bash scripts/deploy.sh --all` из корня проекта.
3. Проверьте: `bash cron/deploy.sh check`.
4. Обновление установленного сервиса: `bash cron/deploy.sh up`.
   Его зависимости должны работать; скрипт их не перезапускает.
5. `bash cron/deploy.sh status`, затем проверка:

```bash
bash cron/deploy.sh logs
```

Журнал: `bash cron/deploy.sh logs`. Остановка: `bash cron/deploy.sh stop`.
Скрипт вызывает [scripts/service.sh](../scripts/service.sh), использует Docker и
общую блокировку обслуживания. Постоянные данные при stop сохраняются.

## Ограничения

Running не доказывает исполнение заданий. Проверьте отсутствие ошибок и свежесть фонового запуска в настройках Nextcloud.
