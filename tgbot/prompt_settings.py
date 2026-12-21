"""Read administrator-owned model settings from Nextcloud."""
import logging

FOLDER = "Транскрибатор_настройки/Промпты"
MODERATION = "Политика проверки.md"
SUMMARY = "Суммаризация GPT.md"
LOCAL_PROTOCOL = "Локальный протокол.md"
WIKI_ANSWERS = "Ответы по Wiki.md"
DEFAULT_SUMMARY = ("Пиши кратко и по делу. Отделяй итог разговора от принятых решений "
                   "и явно поручённых действий. Если содержательного обсуждения не было, скажи об этом.")


async def read(name, *, limit=20_000):
    from bitrix_access import read_admin_setting

    return await read_admin_setting(FOLDER, name, limit=limit)


async def editable_prompt(name, default):
    """Read the latest saved prompt, with a built-in default for outages."""
    try:
        return (await read(name) or "").strip() or default
    except Exception as error:
        logging.warning("Prompt %s unavailable (%s)", name, type(error).__name__)
        return default
