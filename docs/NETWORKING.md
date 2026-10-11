# Сети и взаимодействие сервисов

Все контейнеры размещаются на одной ВМ. Docker DNS разрешает имена сервисов;
фиксированные IP контейнеров не нужны и могут меняться после пересоздания.
[Документация Docker](https://docs.docker.com/compose/how-tos/networking/).

```mermaid
flowchart LR
  U[Браузер] -->|порт ВМ из env| NC[Nextcloud]
  API[Local Bot API] <-->|исходящий HTTPS| T[Telegram]
  B[Бот / GigaAM] -->|HTTP 8081| API
  B -->|WebDAV / OCS / CalDAV, HTTP 80| NC
  B -->|HTTP 11434, закрытая сеть| Q[Ollama / Qwen]
  NC -->|TCP 3306| DB[MariaDB]
  NC -->|TCP 6379| R[Redis]
  C[Cron] --> DB
  C --> R
  BK[Backup] -->|Docker socket и volumes| NC
  M[Monitor] -->|GET inspect / SQLite read-only| B
```

| Соединение | Адрес | Настройка |
| --- | --- | --- |
| Бот → Nextcloud | `http://nextcloud:80` | `NEXTCLOUD_BASE_URL` в `tgbot/.env` |
| Браузер/ссылки → Nextcloud | IP/домен ВМ и внешний порт | `NEXTCLOUD_PUBLIC_URL` в `tgbot/.env`; `NEXTCLOUD_HTTP_BIND`, `NEXTCLOUD_TRUSTED_DOMAINS` в `.env` |
| Бот → Telegram API | `http://telegram-bot-api:8081` | `TELEGRAM_API_BASE` в `tgbot/.env` |
| Бот → Qwen | `http://moderator:11434` | `OLLAMA_BASE_URL`, `OLLAMA_MODEL` в `tgbot/.env` |
| Nextcloud/cron → MariaDB | `db:3306` | service alias в общем Compose; `DB_PASSWORD` |
| Nextcloud/cron → Redis | `redis:6379` | service alias в общем Compose |
| Backup/monitor → Docker | `/var/run/docker.sock` | Unix socket ВМ, сетевого порта нет |

`localhost` внутри контейнера означает этот контейнер. Публичный URL нужен людям,
внутренний — боту. Например bind `8080:80` соответствует публичному URL
`http://cloud.example:8080`. Loopback/private bind требует существующего прокси/VPN
для внешнего доступа. HTTPS используется только при уже настроенном TLS-входе.

Имена сетей/проектов/контейнеров задаются в корневом `.env`:
`NEXTCLOUD_NETWORK_NAME` (nextcloud_default), `MODERATION_NETWORK_NAME`
(meeting_moderation), `MODERATION_MODELS_VOLUME`, имена из `.env.example`.
Бот подключён к сети Nextcloud, собственной API-сети и закрытой сети Qwen.
Qwen имеет только internal-сеть, без ports, с `OLLAMA_NO_CLOUD=1`.
Веса загружаются временным provisioning-контейнером; данные встреч проверяются локально.
Backup и monitor имеют network_mode none; Docker socket всё равно даёт сильные права.

Наружу публикуется только порт Nextcloud. 3306, 6379, 8081 и 11434 не публикуются;
`expose` не открывает порт ВМ. Установке нужен интернет для образов, apps и весов,
API-контейнеру — для Telegram. CODE работает внутри Nextcloud.
При переносе сохраняйте согласованность сетевых имён. В уже установленном Nextcloud
проверьте сохранённый trusted_domains: изменение env не гарантирует изменение
старого config. Добавляйте новый hostname через occ внутри Nextcloud.
