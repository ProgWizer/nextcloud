# Telegram Local Bot API

Локальный API для больших файлов, aiogram/telegram-bot-api:10.3.

## Минимальные требования

Стартовый бюджет: **0.25 vCPU / 128 МиБ**. Кроме явно испытанных лимитов это инженерная оценка.
[Условия испытания и вся ВМ](../docs/RESOURCES.md). Диск: образ + volume + рост данных + копии.

## Env и связи

Переменные: tgbot/.env: TELEGRAM_API_ID, TELEGRAM_API_HASH, TELEGRAM_API_BASE; .env: TELEGRAM_API_CONTAINER, TELEGRAM_API_CPUS, TELEGRAM_API_MEMORY. Заполняйте шаблоны непосредственно на сервере.

telegram-bot-api:8081 внутри ботской сети; исходящий TCP к Telegram, включая
соединения TDLib. API пишет volume telegram_bot_api_data, бот читает.
[Схема взаимодействия](../docs/NETWORKING.md).

Для отдельной ВМ с существующим Nextcloud и закрытым прямым доступом к Telegram
подготовлен [необязательный режим SOCKS5/HTTP CONNECT](egress/README.md).
Он использует `scripts/deploy-existing-nextcloud.sh`; сеть ВМ не перенастраивает.

## Пошаговый запуск

1. Подготовьте ВМ и env по [общей инструкции](../docs/DEPLOYMENT.md).
2. На новой ВМ: `bash scripts/deploy.sh --all` из корня проекта.
3. Проверьте: `bash telegram-api/deploy.sh check`.
4. Обновление установленного сервиса: `bash telegram-api/deploy.sh up`.
   Его зависимости должны работать; скрипт их не перезапускает.
5. `bash telegram-api/deploy.sh status`, затем проверка:

```bash
bash telegram-api/deploy.sh status
```

Журнал: `bash telegram-api/deploy.sh logs`. Остановка: `bash telegram-api/deploy.sh stop`.
Скрипт вызывает [scripts/service.sh](../scripts/service.sh), использует Docker и
общую блокировку обслуживания. Постоянные данные при stop сохраняются.

## Ограничения

API ID/hash отличаются от BOT_TOKEN. Порт наружу не открывается. Отдельного API healthcheck нет — доступ проверяет бот. При переносе учтите Telegram logout/session.
