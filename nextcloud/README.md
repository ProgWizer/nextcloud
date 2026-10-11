# Nextcloud / встроенный Office

Файлы, Deck, Calendar, Collectives, Notes, Contacts, Talk, Office. CODE работает внутри Nextcloud.

## Минимальные требования

Стартовый бюджет: **1 vCPU / 1 ГиБ; активному CODE планируйте 2 vCPU / 2 ГиБ**. Кроме явно испытанных лимитов это инженерная оценка.
[Условия испытания и вся ВМ](../docs/RESOURCES.md). Диск: образ + volume + рост данных + копии.

## Env и связи

Переменные: NEXTCLOUD_HTTP_BIND, NEXTCLOUD_TRUSTED_DOMAINS, NEXTCLOUD_ADMIN_USER, NEXTCLOUD_ADMIN_PASSWORD, DB_PASSWORD, NEXTCLOUD_CPUS, NEXTCLOUD_MEMORY, NEXTCLOUD_PHP_MEMORY_LIMIT, NEXTCLOUD_UPLOAD_LIMIT. Заполняйте шаблоны непосредственно на сервере.

db:3306, redis:6379, общий volume nextcloud; наружу только порт NEXTCLOUD_HTTP_BIND. [Схема взаимодействия](../docs/NETWORKING.md).

## Пошаговый запуск

1. Подготовьте ВМ и env по [общей инструкции](../docs/DEPLOYMENT.md).
2. На новой ВМ: `bash scripts/deploy.sh --all` из корня проекта.
3. Проверьте: `bash nextcloud/deploy.sh check`.
4. Обновление установленного сервиса: `bash nextcloud/deploy.sh up`.
   Его зависимости должны работать; скрипт их не перезапускает.
5. `bash nextcloud/deploy.sh status`, затем проверка:

```bash
docker compose exec -T -u www-data nextcloud php occ status
```

Журнал: `bash nextcloud/deploy.sh logs`. Остановка: `bash nextcloud/deploy.sh stop`.
Скрипт вызывает [scripts/service.sh](../scripts/service.sh), использует Docker и
общую блокировку обслуживания. Постоянные данные при stop сохраняются.

## Ограничения

Проверьте maintenance/needsDbUpgrade и saved trusted_domains при новом адресе. PHP limit действует на процесс; CODE/Talk малым тестом не нагружены.
