"""One process per persisted state volume; lock survives neither exit nor kill."""
from contextlib import contextmanager
import os
from pathlib import Path


@contextmanager
def exclusive_state(path):
    directory = Path(path).parent
    directory.mkdir(parents=True,exist_ok=True)
    lock_path = directory/'bot-instance.lock'
    if lock_path.is_symlink():
        raise RuntimeError('State lock must not be a symbolic link')
    descriptor = os.open(lock_path,os.O_CREAT|os.O_RDWR|getattr(os, 'O_NOFOLLOW', 0),0o600)
    try:
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(descriptor,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError):
            raise RuntimeError('Another bot process is already using this state volume') from None
        yield
    finally:
        os.close(descriptor)
