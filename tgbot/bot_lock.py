"""One process per persisted state volume; lock survives neither exit nor kill."""
from contextlib import contextmanager
import os
from pathlib import Path


@contextmanager
def exclusive_state(path):
    import fcntl  # Production runs in Linux Docker containers.
    directory = Path(path).parent
    directory.mkdir(parents=True,exist_ok=True)
    descriptor = os.open(directory/'bot-instance.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    try:
        try:
            fcntl.flock(descriptor,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Another bot process is already using this state volume') from None
        yield
    finally:
        os.close(descriptor)
