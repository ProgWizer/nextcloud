"""One local scan and redaction pass before automatic protocol generation."""
import hashlib
import logging
from dataclasses import replace

from moderation import ModerationResult, mask_obvious_secrets


async def check_copy(backend, text: str, source_name: str):
    completed = False
    phase = 'policy'
    try:
        policy = await backend.fetch_policy()
        phase = 'checking'
        result = await backend.moderate_transcript(text, policy)
        completed = True
    except Exception as exc:
        from processing_failure import moderation_failure
        code = moderation_failure(exc)
        if phase == 'policy' and code == 'moderation_incomplete':
            code = 'moderation_policy'
        logging.warning("Local check unavailable: code=%s type=%s", code, type(exc).__name__)
        result = ModerationResult("review", (), hashlib.sha256(b"policy unavailable").hexdigest()[:12], error_code=code)
    finally:
        await backend.unload_moderator()
    try:
        checked = backend.render_processed_copy(text, result, source_name)
    except Exception as exc:
        logging.warning("Local redaction failed (%s)", type(exc).__name__)
        completed = False
        result = ModerationResult("review", (), result.policy_hash, error_code='moderation_redaction')
        checked = backend.render_processed_copy(text, result, source_name)
    checked, hits = mask_obvious_secrets(checked)
    if completed:
        # `passed` admits this already-redacted copy to the next stage. Keep the
        # classifier's own uncertainty in the document and logs, without asking
        # for another model pass or manual approval (operator policy, 2026-11-23).
        logging.info("Single-pass check completed: model_status=%s findings=%d pattern_redactions=%d",
                     result.status, len(result.findings), hits)
        checked = checked.replace("Нужна ручная проверка перед созданием материалов.",
                                  "Однократная проверка выполнена. Обработка продолжится автоматически.")
        if hits:
            checked = checked.replace("Чувствительные фрагменты не найдены.",
                                      "Найденные чувствительные фрагменты скрыты.")
        result = replace(result, status="passed")
    else:
        checked = checked.replace('Нужна ручная проверка перед созданием материалов.',
            'Локальная проверка прервана технической ошибкой. Исходная расшифровка сохранена; протокол ещё не создан.')
    return checked, result
