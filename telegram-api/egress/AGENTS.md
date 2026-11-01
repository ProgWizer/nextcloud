# Правила режима Telegram egress

Действуют ../../AGENTS.md. Это дополнение Local Bot API, а не host VPN.
Не изменять маршруты/firewall ВМ, не разрешать host/shared namespace,
privileged или внешний порт. NET_ADMIN допустим только внутри отдельного
контейнера API, когда TELEGRAM_EGRESS_PROXY_FILE явно настроен владельцем.
Запрет прямого публичного обхода сохранять до завершения API, даже при отказе relay.

Настоящие реквизиты — только private JSON 600 вне Git, read-only bind.
Не передавать их через env, аргументы, Docker build context или журналы.
Не передавать BOT_TOKEN/Nextcloud/OpenAI в API или egress preflight.
Не запускать второй poller и не читать getUpdates в пробах.

Изменения проверять настоящим scripts/test-telegram-egress.sh на Linux
в network-none контейнере с синтетическими реквизитами, затем общим suite
scripts/test-linux.sh и реальным Compose config --quiet. Не заменять native
проверку TCP relay/iptables только моками NAT. Документировать переменные/ограничения в README.
Рабочие API volume, модели и данные Nextcloud сохранять.
