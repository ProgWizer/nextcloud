# Прокси для Local Bot API

Необязательный режим `scripts/deploy-existing-nextcloud.sh` для ВМ с закрытым
прямым доступом к Telegram. Производный образ использует закреплённый digest
aiogram/telegram-bot-api 10.3. Прокси передаёт TCP Local Bot API, включая TDLib;
штатный `TELEGRAM_PROXY` обслуживает только исходящие webhooks и его не заменяет.

## Настройка на сервере

Создайте частный JSON-файл вне Git, например `/srv/meetingbot-private/telegram-egress.json`.
Каталог должен быть доступен только владельцу; файл — с правами `600`.
Пример структуры с вымышленными значениями:

```json
{"type":"socks5","host":"proxy.example.org","port":1080,"username":"FILL_USER","password":"FILL_PASSWORD"}
```

`type`: `socks5` или `http-connect`. Адрес — IPv4 или DNS-имя, порт — число.
Для прокси без авторизации удалите оба поля `username` и `password`.
IPv6-адрес провайдера, PAC, HTTPS-to-proxy и MTProxy здесь не поддерживаются.
HTTP CONNECT использует Basic-авторизацию. Сам транспорт к провайдеру не
шифруется; шифрование Telegram/TLS остаётся сквозным. Используйте доверенную сеть
или защищённый путь к провайдеру, если его пароль требует защиты на этом участке.

В серверном `tgbot/.env` укажите только путь:

```dotenv
TELEGRAM_EGRESS_PROXY_FILE=/srv/meetingbot-private/telegram-egress.json
```

Затем из корня репозитория:

```bash
bash scripts/deploy-existing-nextcloud.sh check
bash scripts/deploy-existing-nextcloud.sh up
```

`check` проверяет преобразованную конфигурацию. `up` собирает образ и проверяет
авторизацию, туннель и TLS Telegram до замены контейнера API. Проверка получает
только файл прокси: токен бота, API ID/hash, Nextcloud и рабочий volume ей не нужны.
Последующий `getMe` проверяет реальный Local Bot API до запуска polling.
HTTP-доступность `api.telegram.org` сама по себе не подтверждает доступ TDLib ко
всем нужным центрам обработки данных.

Файл подключается read-only; relay читает его перед переходом на отдельный UID
без привилегий. Пароль не передаётся в env/аргументах, журналы relay отключены. Режим
добавляет `NET_ADMIN` исключительно контейнеру API с собственной bridge-сетью;
host/shared/external network запрещены. Публичный порт не добавляется. IPv6
отключается только внутри этого контейнера. Бот и его доступ к Nextcloud не
меняются; частные/loopback назначения и сам провайдер идут напрямую.

Обёртка запускает relay и правила до API. При отказе relay останавливает API,
сохраняя правила до завершения процесса. Прямого обхода для публичного TCP нет.
Для выключения режима очистите `TELEGRAM_EGRESS_PROXY_FILE` и повторите проверку
и `up`; рабочий volume Telegram остаётся прежним. Команды `telegram-api/deploy.sh`
работают с обычным профилем: для данного режима используйте existing-nextcloud.

## Изолированные проверки

```bash
bash scripts/test-telegram-egress.sh
bash scripts/test-linux.sh
```

Первый сценарий создаёт временный контейнер с `--network none`, без секретов,
Docker socket и рабочих volumes. Настоящие TCP relay/iptables проверяются на
синтетических SOCKS5/HTTP CONNECT: авторизация, буквальные `$/#/\\/"`, передача
данных и отсутствие прямого обхода при отказе/остановке relay. Второй запускает общий suite.
Успех этих проверок не подтверждает работу конкретного прокси провайдера.
