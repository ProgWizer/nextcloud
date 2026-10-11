# MariaDB

База Nextcloud, образ mariadb:11.4.

## Минимальные требования

Стартовый бюджет: **0.5 vCPU / 512 МиБ**. Кроме явно испытанных лимитов это инженерная оценка.
[Условия испытания и вся ВМ](../docs/RESOURCES.md). Диск: образ + volume + рост данных + копии.

## Env и связи

Переменные: DB_ROOT_PASSWORD, DB_PASSWORD, DATABASE_CONTAINER, DATABASE_CPUS, DATABASE_MEMORY. Заполняйте шаблоны непосредственно на сервере.

db:3306 внутри сети Nextcloud, без ports; volume db хранит InnoDB. [Схема взаимодействия](../docs/NETWORKING.md).

## Пошаговый запуск

1. Подготовьте ВМ и env по [общей инструкции](../docs/DEPLOYMENT.md).
2. На новой ВМ: `bash scripts/deploy.sh --all` из корня проекта.
3. Проверьте: `bash database/deploy.sh check`.
4. Обновление установленного сервиса: `bash database/deploy.sh up`.
   Его зависимости должны работать; скрипт их не перезапускает.
5. `bash database/deploy.sh status`, затем проверка:

```bash
bash database/deploy.sh status
```

Журнал: `bash database/deploy.sh logs`. Остановка: `bash database/deploy.sh stop`.
Скрипт вызывает [scripts/service.sh](../scripts/service.sh), использует Docker и
общую блокировку обслуживания. Постоянные данные при stop сохраняются.

## Ограничения

Healthcheck проверяет соединение/InnoDB. Изменение пароля в env не меняет пароль существующей БД — нужна согласованная миграция.
