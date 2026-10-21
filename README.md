# Nextcloud и транскрибатор встреч

Текущие доработки ТЗ и результаты проверок на 21 октября 2026 года:
[состояние реализации и оставшаяся приёмка](docs/STATUS.md).

Девять сервисов работают на одной Linux-ВМ в Docker: Nextcloud, MariaDB, Redis,
cron, Telegram Bot API, бот с GigaAM, локальный модератор Qwen, backup и monitor.
Распознавание и проверка выполняются последовательно. Внешняя обработка текста
и создание карточек, статей и событий требуют отдельных действий пользователя.

## Требования к серверу

Нижний испытанный профиль восьми основных сервисов — **2 vCPU / 6 ГиБ RAM**:
три синтетические записи по 32 секунды с заменой Telegram-транспорта, обработка
каждой 181–185 секунд, без OOM. Длинные встречи, Office и видеоконференции на нём
не испытаны. Для обычного запуска планируйте **4 vCPU / 16 ГиБ RAM**, SSD от
80 ГиБ плюс данные и копии. Это инженерная рекомендация, не нагрузочная гарантия.
Минимумы каждого сервиса и измерения: [ресурсы](docs/RESOURCES.md).

## Установка

1. Подготовьте Linux-ВМ с Docker Engine, Docker Compose, Bash и flock.
2. Скопируйте `.env.example` в `.env`, `tgbot/.env.example` в `tgbot/.env`.
   Заполните адреса, аккаунты, пароли, Telegram credentials, allowlist и свой
   открытый age-ключ `BACKUP_AGE_RECIPIENT`.
3. Проверьте: `bash scripts/deploy.sh --check`.
4. Установите всё: `bash scripts/deploy.sh --all`.
5. Проверьте Nextcloud и отправьте боту синтетическую запись со своего аккаунта.

[Пошаговое развёртывание](docs/DEPLOYMENT.md) содержит обязательные настройки,
обновление, остановку и ручные команды. [Схема сетей](docs/NETWORKING.md) объясняет
адреса, порты и связи. Python/PHP, приложение и модели работают в контейнерах.

## Каждый сервис

| Сервис | Документация | Скрипт обслуживания |
| --- | --- | --- |
| Nextcloud / встроенный Office | [nextcloud](nextcloud/README.md) | `bash nextcloud/deploy.sh up` |
| MariaDB | [database](database/README.md) | `bash database/deploy.sh up` |
| Redis | [redis](redis/README.md) | `bash redis/deploy.sh up` |
| Cron | [cron](cron/README.md) | `bash cron/deploy.sh up` |
| Telegram Bot API | [telegram-api](telegram-api/README.md) | `bash telegram-api/deploy.sh up` |
| Бот и GigaAM | [tgbot](tgbot/README.md) | `bash tgbot/deploy.sh up` |
| Ollama / Qwen | [moderator](moderator/README.md) | `bash moderator/deploy.sh up` |
| Зашифрованные копии | [backup](backup/README.md) | `bash backup/deploy.sh up` |
| Мониторинг | [monitor](monitor/README.md) | `bash monitor/deploy.sh up` |

Для первой установки нужен общий `--all`: он готовит зависимости, аккаунт бота,
Nextcloud apps, модели и частные папки. Отдельные скрипты обслуживают установленный
сервис: `check`, `up`, `stop`, `status`, `logs`. Monitor: `--check`, `up`, `stop`;
status/logs — через `scripts/service.sh monitor`. Обновление только бота:
`bash scripts/deploy.sh bot`. Volumes при остановке сохраняются.

## Данные и приёмка

Секреты находятся в двух env, данные — в volumes; имена проектов/volumes при
обновлении сохраняйте. Не используйте `down -v` для обслуживания. Backup создаёт
локальный ежедневный архив; регулярный перенос вне ВМ настраивается отдельно.
Monitor пока сообщает локально, без внешнего адресата. Автоматического выпуска
TLS здесь нет. Office/Talk, длинные встречи и настоящий Telegram проверяются на
целевой нагрузке. [Инструкция бота](docs/Инструкция%20и%20ручные%20проверки%20бота.md),
[план продукта](ПЛАН_ПРОДУКТА.md), [история](docs/PROJECT_HISTORY.md), [правила](AGENTS.md).
