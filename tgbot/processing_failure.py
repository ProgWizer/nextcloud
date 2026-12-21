"""Small, public error codes. Never persist exception bodies or model output."""
from pathlib import Path

MODERATION_FAILURES = {'moderation_timeout', 'moderation_dns', 'moderation_incomplete',
    'moderation_metadata', 'moderation_completion', 'moderation_output_limit', 'moderation_policy', 'moderation_format', 'moderation_context', 'moderation_service',
    'moderation_alignment', 'moderation_redaction', 'moderation_memory'}


class ModerationFailure(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def oom_kills():
    try:
        values = dict(line.split() for line in Path('/sys/fs/cgroup/memory.events').read_text().splitlines())
        return int(values['oom_kill'])
    except (OSError, KeyError, ValueError):
        return None


def worker_failure(code, before, after):
    if code and before is not None and after is not None and after > before:
        return 'memory'
    return 'worker_stopped' if code == -9 else 'transcription'


def moderation_failure(error):
    import asyncio
    import socket
    if isinstance(error, ModerationFailure):
        return error.code
    if isinstance(error, (asyncio.TimeoutError, TimeoutError)):
        return 'moderation_timeout'
    if isinstance(error, socket.gaierror):
        return 'moderation_dns'
    # aiohttp connector errors preserve the OS cause without exposing URLs.
    if isinstance(getattr(error, 'os_error', None), socket.gaierror):
        return 'moderation_dns'
    return 'moderation_incomplete'


def validate_moderation_completion(result, *, context_tokens=8192, output_tokens=1800):
    """Classify completion failures without retaining text or provider error bodies."""
    reason=result.get('done_reason')
    if reason=='length':
        raise ModerationFailure('moderation_output_limit')
    prompt=result.get('prompt_eval_count')
    if type(prompt) is not int or prompt<=0 or not isinstance(reason,str) or not reason:
        raise ModerationFailure('moderation_metadata')
    if prompt>=context_tokens-output_tokens:
        raise ModerationFailure('moderation_context')
    if reason!='stop':
        raise ModerationFailure('moderation_completion')
