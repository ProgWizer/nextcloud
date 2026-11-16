"""Shared fail-closed path for original and corrected meeting copies."""
import hashlib
import logging
from dataclasses import replace

from moderation import ModerationResult, mask_obvious_secrets
from monetary_redaction import money_spans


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
    elif result.status == "flagged" and result.findings and not money_spans(checked):
        # The complete local scan found exact spans and rendering masked them.
        # Keep the redaction notice in the saved copy while admitting it to generation.
        result = replace(result, status="passed")
    return checked, result
