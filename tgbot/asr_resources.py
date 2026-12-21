"""Read-only process-group RSS accounting and conservative cgroup headroom."""
import os
from pathlib import Path


def group_rss(group):
    if os.name != 'posix':
        return 0
    total = 0
    page = os.sysconf('SC_PAGE_SIZE')
    for entry in Path('/proc').iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            fields = (entry/'stat').read_text().rsplit(')', 1)[1].split()
            if int(fields[2]) == group:
                total += int((entry/'statm').read_text().split()[1]) * page
        except (OSError, ValueError, IndexError):
            continue
    return total


def memory_ceiling_reached(rss):
    # Bound one inference group even when the container itself has more memory.
    limit_mib = int(os.getenv('ASR_WORKER_MEMORY_MIB', '5120'))
    if not 512 <= limit_mib <= 6144:
        raise ValueError('ASR_WORKER_MEMORY_MIB must be between 512 and 6144')
    if rss > limit_mib * 1024**2:
        return True
    try:
        maximum = (Path('/sys/fs/cgroup')/'memory.max').read_text().strip()
        current = int((Path('/sys/fs/cgroup')/'memory.current').read_text())
        if maximum != 'max':
            maximum = int(maximum)
            return current > maximum - min(1024**3, maximum//4)
    except (OSError, ValueError):
        pass
    return False

def apply_address_limit():
    """A hard per-process ceiling complements RSS sampling on Linux."""
    if os.name == 'posix':
        import resource
        ceiling = 6144 * 1024**2
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        if soft != resource.RLIM_INFINITY:
            ceiling = min(ceiling, soft)
        if hard != resource.RLIM_INFINITY:
            ceiling = min(ceiling, hard)
        resource.setrlimit(resource.RLIMIT_AS, (ceiling, ceiling))
