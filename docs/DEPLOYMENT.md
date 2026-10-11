# Пошаговое развёртывание

## 1. ВМ и файлы

Профили ВМ: [ресурсы](RESOURCES.md). Испытана Ubuntu 24.04 x86_64 с Docker
29.8.2 / Compose 5.6.0. На хосте нужны Docker Engine, Compose plugin, Bash и
flock (util-linux). Compose должен поддерживать --wait, несколько --env-file,
JSON config и env_file.required. Приложения, Python/PHP и модели работают в Docker.
Проверьте `docker info`, `docker compose version`, `command -v flock`.
Перенесите доверенную копию проекта, далее команды из её корня, например /root/nextcloud.

```bash
cp .env.example .env
cp tgbot/.env.example tgbot/.env
chmod 600 .env tgbot/.env
```

Редактируйте настройки на сервере. Пароли с `$`/`#` заключайте в одинарные кавычки
для Compose. Не выполняйте source .env; скрипт не исполняет env как shell-код.

## 2. Обязательные параметры

| Файл | Переменные | Значение |
| --- | --- | --- |
| `.env` | `DB_ROOT_PASSWORD`, `DB_PASSWORD` | разные длинные случайные пароли |
| `.env` | `NEXTCLOUD_TRUSTED_DOMAINS` | реальный IP/домен без схемы; порт при необходимости |
| `.env` | `NEXTCLOUD_HTTP_BIND` | внешний bind, например 8080:80 |
| `.env` | `NEXTCLOUD_ADMIN_USER`, `NEXTCLOUD_ADMIN_PASSWORD` | admin для новой установки |
| `.env` | `BACKUP_AGE_RECIPIENT` | свой открытый age-ключ; закрытый хранится вне ВМ |
| `tgbot/.env` | `BOT_TOKEN`, `TELEGRAM_API_ID`, `TELEGRAM_API_HASH` | BotFather token и отдельные credentials my.telegram.org |
| `tgbot/.env` | `ALLOWED_TELEGRAM_USER_IDS` | числовые ID через запятую |
| `tgbot/.env` | `NEXTCLOUD_BASE_URL`, `NEXTCLOUD_PUBLIC_URL` | внутренний http://nextcloud и доступный людям URL с портом |
| `tgbot/.env` | `NEXTCLOUD_USER`, `NEXTCLOUD_PASSWORD` | отдельный ботский аккаунт, пароль от 16 символов |
| `tgbot/.env` | `NEXTCLOUD_OWNER_USER` | существующий владелец; на новой ВМ совпадает с admin user |

Бот и владелец — разные аккаунты. Скрипт создаёт бота без admin-группы; существующий
пароль не меняет. OPENAI_API_KEY необязателен для локальной расшифровки. Внешний
генератор вызывается по отдельной кнопке. Все параметры: два .env.example.
На малой ВМ выставьте профиль ASR/Qwen из RESOURCES. При обновлении сохраняйте
имена проектов/volumes. Второму экземпляру нужны другие проекты, контейнеры и сети.

## 3. Проверка и общий автоматический запуск

```bash
bash scripts/deploy.sh --check
bash scripts/deploy.sh --all
```

--check валидирует Compose и параметры backup/monitor; авторизацию/модели/TLS
он не подтверждает. --all выполняет: Nextcloud/БД/Redis/cron → apps и ботский
аккаунт → публичные веса Qwen/GigaAM → частные папки/политика → API/Qwen/бот →
первая зашифрованная копия и расписание → monitor. Скрипт ждёт готовности.
Первая копия с экспортом образов может занять более 20 минут, ожидание задаёт
BACKUP_STARTUP_TIMEOUT_SECONDS (7200). Backup кратковременно останавливает
app/cron/бот/API для согласованного снимка и возвращает их. Не запускайте второй
deploy параллельно. Существующие аккаунты, политика/shares не перезаписываются.
Доски, Wiki и календарь пользователь выбирает в интерфейсе бота.

Для новой установки обязательно укажите **свой recipient**: backup/recipient.txt
сохранён для прежнего владельца и не даёт вам ключ расшифровки. Получение пары
ключей описано в backup/README.md; на основной сервер нужен только открытый ключ.
BACKUP_ENABLED=0 допустим в изолированном тесте. Тогда задайте MONITOR_ENABLED=0
либо доступный MONITOR_IMAGE (например python:3.12-slim): локальный BACKUP_IMAGE
на свежем хосте не будет собран. Такой тест не подтверждает резервирование.

## 4. Приёмка

```bash
bash nextcloud/deploy.sh status
bash tgbot/deploy.sh status
bash backup/deploy.sh status
bash scripts/service.sh monitor status
docker compose exec -T -u www-data nextcloud php occ status
```

Nextcloud: installed, maintenance false, needsDbUpgrade false. Войдите по публичному
URL, отправьте /start и синтетическую запись разрешённым Telegram-пользователем.
Проверьте исходную/проверенную копии и приватный доступ к источникам. Внешний GPT
для проверки не нужен. Healthcheck не заменяет входящий Telegram-тест с телефона.
Healthy backup подтверждает локальную копию, регулярный перенос вне ВМ — отдельно.
TLS, доставка alerts, Office/Talk и длинные встречи требуют отдельной приёмки.

## 5. Каждый сервис: обновление и остановка

```bash
bash database/deploy.sh check
bash database/deploy.sh up
bash database/deploy.sh status
bash database/deploy.sh logs
bash database/deploy.sh stop
bash tgbot/deploy.sh up
```

Имена остальных скриптов — в README. Они используют scripts/service.sh и общий
flock backup/deploy. Отдельный up не перезапускает зависимости; они должны работать.
Бот перед перезапуском проверяет веса. Volumes сохраняются. Остановка БД/Redis/Qwen
делает соответствующие функции недоступными. Backup получает 15 минут для возврата
сервисов. Monitor использует monitor/deploy.sh (--check/up/stop). Изменённый env
применяется при up; restart не обновляет окружение. До обновления проверьте копию.

## Ручные команды для диагностики

1. Проверить Compose без вывода секретов:
   `docker compose --env-file .env -f docker-compose.yml config --quiet`;
   `docker compose --env-file .env --env-file tgbot/.env -f tgbot/compose.yml -f tgbot/compose.fast.yml config --quiet`.
2. Поднять основной стек: `docker compose --env-file .env up -d --wait`.
3. Проверить `occ status`. Затем `bash scripts/deploy.sh --all` для проверенного
   bootstrap apps/аккаунта/весов/политики. Он сохранит уже поднятые данные.
4. `scripts/service.sh <service> status|logs` покажет состояние/журнал выбранного
   сервиса. Nextcloud: `occ app:list --enabled`; Qwen:
   `docker compose --env-file .env --env-file tgbot/.env -f tgbot/compose.yml exec moderator ollama list`.
5. При ошибке backup проверьте backups/system/active.json и журнал, дождитесь
   возврата сервисов. Тайм-аут не разрешает удалить блокировку или данные.
