"""Process ownership for the staged Telegram/core split.

This contract does not enable split startup by itself. Existing callers retain
an exclusive legacy lock until their startup recovery is assigned to a role.
"""
from contextlib import contextmanager, ExitStack
import os
from pathlib import Path

ROLES = frozenset({'legacy', 'core', 'telegram', 'summary', 'automatic'})


def validate_role(role):
    if role not in ROLES:
        raise ValueError('Unknown service role')
    if os.name == 'nt' and role != 'legacy':
        raise RuntimeError('Split service locks require POSIX flock')
    return role


@contextmanager
def _lock(directory, filename, *, shared=False):
    lock_path = directory / filename
    if lock_path.is_symlink():
        raise RuntimeError('State lock must not be a symbolic link')
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
                fcntl.flock(descriptor, mode | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError):
            raise RuntimeError('Another bot process owns this service or state volume') from None
        yield
    finally:
        os.close(descriptor)


@contextmanager
def exclusive_state(path, *, role='legacy'):
    """Exclude legacy vs split, and duplicate consumers of each split role.

    All roles first lock the same global inode. Never unlink the lock files:
    deleting one can let a second process lock a different inode at that path.
    """
    validate_role(role)
    directory = Path(path).parent
    directory.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        stack.enter_context(_lock(directory, 'bot-instance.lock', shared=role != 'legacy'))
        if role != 'legacy':
            stack.enter_context(_lock(directory, 'bot-' + role + '.lock'))
        yield
