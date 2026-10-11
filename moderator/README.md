# Ollama / Qwen

Локально проверяет копию текста по политике Nextcloud.

## Минимальные требования

Стартовый бюджет: **2 vCPU / 5 ГиБ для qwen3.5:4b-q4_K_M — испытанные лимиты**. Кроме явно испытанных лимитов это инженерная оценка.
[Условия испытания и вся ВМ](../docs/RESOURCES.md). Диск: образ + volume + рост данных + копии.

## Env и связи

Переменные: tgbot/.env: OLLAMA_BASE_URL, OLLAMA_MODEL, OLLAMA_DRAFT_NUM_PREDICT, MODERATION_CPUS, MODERATION_MEMORY; .env: MODERATION_NETWORK_NAME, MODERATION_MODELS_VOLUME, MODERATOR_CONTAINER. Заполняйте шаблоны непосредственно на сервере.

moderator:11434 в internal-сети, без ports; внешний volume moderation_models. [Схема взаимодействия](../docs/NETWORKING.md).

## Пошаговый запуск

1. Подготовьте ВМ и env по [общей инструкции](../docs/DEPLOYMENT.md).
2. На новой ВМ: `bash scripts/deploy.sh --all` из корня проекта.
3. Проверьте: `bash moderator/deploy.sh check`.
4. Обновление установленного сервиса: `bash moderator/deploy.sh up`.
   Его зависимости должны работать; скрипт их не перезапускает.
5. `bash moderator/deploy.sh status`, затем проверка:

```bash
docker compose --env-file .env --env-file tgbot/.env -f tgbot/compose.yml exec moderator ollama list
```

Журнал: `bash moderator/deploy.sh logs`. Остановка: `bash moderator/deploy.sh stop`.
Скрипт вызывает [scripts/service.sh](../scripts/service.sh), использует Docker и
общую блокировку обслуживания. Постоянные данные при stop сохраняются.

## Ограничения

Сначала --all создаёт volume и скачивает публичные веса временным контейнером. Отдельный up модель не скачивает. Сохраняйте выбранный тег; сомнение/ошибка блокирует внешнюю обработку. Qwen не гарантирует отсутствие всех секретов.
