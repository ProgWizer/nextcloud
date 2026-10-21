"""Shared fail-closed path for original and corrected meeting copies."""
import hashlib
import logging

from moderation import ModerationResult, mask_obvious_secrets


async def check_copy(backend, text: str, source_name: str):
    try:
        policy = await backend.fetch_policy()
        result = await backend.moderate_transcript(text, policy)
    except Exception as exc:
        logging.warning("Local check unavailable (%s)", type(exc).__name__)
        result = ModerationResult("review", (), hashlib.sha256(b"policy unavailable").hexdigest()[:12])
    finally:
        await backend.unload_moderator()
    try:
        checked = backend.render_processed_copy(text, result, source_name)
    except Exception as exc:
        logging.warning("Local redaction failed (%s)", type(exc).__name__)
        result = ModerationResult("review", (), result.policy_hash)
        checked = backend.render_processed_copy(text, result, source_name)
    checked, hits = mask_obvious_secrets(checked)
    if hits:
        # A deterministic hit never approves text on the model's behalf.
        result = ModerationResult("review", result.findings, result.policy_hash)
        checked, _ = mask_obvious_secrets(backend.render_processed_copy(text, result, source_name))
    return checked, result
