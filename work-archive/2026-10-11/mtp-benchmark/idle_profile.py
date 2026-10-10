"""Read CPU/thread metadata only; never inspect media, arguments or logs."""
import json
from pathlib import Path
import subprocess
import time

pid = subprocess.check_output(['docker', 'inspect', 'nextcloud-tgbot', '--format', '{{.State.Pid}}'], text=True).strip()
group = next(x.split(':', 2)[2] for x in Path('/proc/' + pid + '/cgroup').read_text().splitlines() if x.startswith('0::'))
folder = Path('/sys/fs/cgroup') / group.lstrip('/')


def sample():
    usage = int(dict(x.split() for x in (folder / 'cpu.stat').read_text().splitlines())['usage_usec'])
    threads = {}
    for process in (folder / 'cgroup.procs').read_text().splitlines():
        for task in Path('/proc/' + process + '/task').glob('*/stat'):
            try:
                data = task.read_text()
                name, tail = data.split('(', 1)[1].rsplit(')', 1)
                fields = tail.split()
                threads[task.parent.name] = {'name': name, 'state': fields[0], 'ticks': int(fields[11]) + int(fields[12])}
            except (FileNotFoundError, ProcessLookupError):
                pass
    return usage, threads


previous, start = sample(), time.monotonic()
rows = []
totals = {}
for i in range(15):
    time.sleep(1)
    current, now = sample(), time.monotonic()
    rows.append(round((current[0] - previous[0]) / ((now - start) * 1e6), 3))
    for task, data in current[1].items():
        old = previous[1].get(task)
        if old:
            entry = totals.setdefault(task, {'comm': data['name'], 'cpu_ticks': 0, 'last_state': data['state']})
            entry['cpu_ticks'] += data['ticks'] - old['ticks']
            entry['last_state'] = data['state']
    previous, start = current, now
report = {'one_second_core_use': rows, 'thread_cpu_ticks': sorted(totals.values(), key=lambda x: -x['cpu_ticks'])[:8]}
print(json.dumps(report, indent=2))
