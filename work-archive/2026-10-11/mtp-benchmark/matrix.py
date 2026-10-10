"""Serialize benchmark series; isolate networking and watch for live bot activity."""
import argparse
import hashlib
import json
from pathlib import Path
import signal
import subprocess
import time

ROOT = Path(__file__).resolve().parent
SERVER = 'mtp-ollama-20261010'
DRIVER = 'mtp-driver-20261010'
CONFIGS = [
    ('q4-original', 'baseline', '4b-q4_K_M', 0),
    ('q4-prompt', 'candidate', '4b-q4_K_M', 0),
    ('q4-mtp', 'candidate', '4b-mtp-q4_K_M', 2),
    ('q8-prompt', 'candidate', '4b-q8_0', 0),
    ('q8-mtp', 'candidate', '4b-mtp-q8_0', 2),
]

def run(cmd, check=True):
    r = subprocess.run(cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and r.returncode:
        raise RuntimeError('Command failed: ' + repr(cmd) + '\n' + r.stderr[-1500:])
    return r.stdout.strip()

def status(name):
    return run(['docker', 'inspect', name, '--format', '{{.State.Status}}'], False)

def active_models():
    # This query exposes model names and resource use only, never transcript content.
    text = run(['docker', 'exec', 'nextcloud-moderator', 'ollama', 'ps'], False)
    return len(text.splitlines()) > 1

def bot_cpu():
    pid = run(['docker', 'inspect', 'nextcloud-tgbot', '--format', '{{.State.Pid}}'])
    group = next(line.split(':', 2)[2] for line in Path('/proc/' + pid + '/cgroup').read_text().splitlines() if line.startswith('0::'))
    fields = dict(line.split() for line in (Path('/sys/fs/cgroup') / group.lstrip('/') / 'cpu.stat').read_text().splitlines())
    return int(fields['usage_usec'])


def bot_jobs():
    # Parakeet can use less than one CPU core; a live job is still a reason
    # to yield. Only count job directories, without reading recordings.
    code = 'from pathlib import Path; print(sum(p.is_dir() and p.name.startswith(("meeting-", "gpt-draft-")) for p in Path("/tmp").iterdir()))'
    return int(run(['docker', 'exec', 'nextcloud-tgbot', 'python', '-c', code]))

def record_state(name, state, **extra):
    payload = {'config': name, 'state': state, 'utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), **extra}
    (ROOT / 'status.json').write_text(json.dumps(payload, ensure_ascii=False, indent=2))
    print(json.dumps(payload), flush=True)

def cleanup():
    for name in [DRIVER, SERVER]:
        if status(name):
            run(['docker', 'logs', name], False)  # collected per-series before removal
            run(['docker', 'rm', '-f', name], False)

def main():
    def interrupted(signum, frame):
        raise KeyboardInterrupt('Benchmark controller stopped')
    signal.signal(signal.SIGTERM, interrupted)
    p = argparse.ArgumentParser()
    p.add_argument('--pilot', action='store_true')
    p.add_argument('--suite', choices=['core', 'extended', 'full'], default='full')
    p.add_argument('--only', action='append')
    args = p.parse_args()
    image = run(['docker', 'inspect', 'nextcloud-moderator', '--format', '{{.Image}}'])
    bot_image = run(['docker', 'inspect', 'nextcloud-tgbot', '--format', '{{.Image}}'])
    runtime_path = ROOT / 'runtime.json'
    history_path = ROOT / 'runtime-history.json'
    history = json.loads(history_path.read_text()) if history_path.is_file() else []
    if runtime_path.is_file():
        previous_runtime = json.loads(runtime_path.read_text())
        if previous_runtime not in history:
            history.append(previous_runtime)
    current_runtime = {'ollama_image': image, 'bot_image': bot_image, 'cpus': 2.5, 'memory': '7g',
                       'matrix_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    if current_runtime not in history:
        history.append(current_runtime)
    history_path.write_text(json.dumps(history, indent=2))
    runtime_path.write_text(json.dumps(current_runtime))
    assert (ROOT / 'assets.json').is_file(), 'Asset preparation must complete before testing'
    configs = [x for x in CONFIGS if not args.only or x[0] in args.only]
    try:
        # Run after the full core matrix, before the extended series. Never run
        # alongside another model and never mix this subset into the core table.
        memory_probe = ROOT / 'memory_probe.py'
        if args.suite == 'extended' and memory_probe.is_file():
            subprocess.run(['python3', '-u', str(memory_probe)], check=True)
        for name, variant, tag, drafts in configs:
            actual_name = name + ('-pilot' if args.pilot else '-' + args.suite)
            result = ROOT / 'results' / (actual_name + '.json')
            if result.is_file() and json.loads(result.read_text()).get('complete'):
                continue
            cleanup()
            while True:
                if active_models() or bot_jobs():
                    record_state(actual_name, 'waiting_for_live_job')
                    time.sleep(15)
                    continue
                before_cpu = bot_cpu()
                time.sleep(3)
                if (bot_cpu() - before_cpu) / 3e6 <= 0.5 and not active_models() and not bot_jobs():
                    break
                record_state(actual_name, 'waiting_for_live_bot')
            run(['docker', 'run', '-d', '--name', SERVER, '--network', 'none', '--cpus', '2.5', '--memory', '7g',
                 '--security-opt', 'no-new-privileges', '-e', 'OLLAMA_HOST=127.0.0.1:11434', '-e', 'OLLAMA_NO_CLOUD=1',
                 '-e', 'OLLAMA_NUM_PARALLEL=1', '-e', 'OLLAMA_MAX_LOADED_MODELS=1', '-e', 'OLLAMA_KEEP_ALIVE=5m',
                 '-e', 'OLLAMA_CONTEXT_LENGTH=8192', '-e', 'OLLAMA_DEBUG=1', '-v', str(ROOT / 'ollama') + ':/root/.ollama', image])
            ready = False
            for _ in range(30):
                if run(['docker', 'exec', SERVER, 'ollama', 'list'], False):
                    ready = True
                    break
                time.sleep(1)
            if not ready:
                raise RuntimeError('Isolated Ollama did not start')
            command = ['docker', 'run', '-d', '--name', DRIVER, '--network', 'container:' + SERVER,
                       '--cpus', '0.25', '--memory', '512m', '--security-opt', 'no-new-privileges',
                       '-v', str(ROOT) + ':/bench', '--entrypoint', 'python', bot_image, '-u', '/bench/bench.py',
                       '--variant', variant, '--model', 'qwen3.5:' + tag, '--draft', str(drafts), '--name', actual_name, '--suite', args.suite]
            if args.pilot:
                command.append('--pilot')
            run(command)
            record_state(actual_name, 'running')
            deadline = time.monotonic() + 5400
            previous_cpu = bot_cpu()
            previous_time = time.monotonic()
            conflict = False
            max_rss = 0
            max_process_rss = 0
            min_available = None
            while status(DRIVER) == 'running':
                time.sleep(5)
                now = time.monotonic()
                current_cpu = bot_cpu()
                cores = (current_cpu - previous_cpu) / ((now - previous_time) * 1e6)
                previous_cpu, previous_time = current_cpu, now
                if cores > 0.75 or active_models() or bot_jobs():
                    conflict = True
                    break
                if now > deadline:
                    raise TimeoutError('Series exceeded 90 minutes')
                pid = int(run(['docker', 'inspect', SERVER, '--format', '{{.State.Pid}}']))
                group = next(line.split(':', 2)[2] for line in Path(f'/proc/{pid}/cgroup').read_text().splitlines() if line.startswith('0::'))
                cgroup = Path('/sys/fs/cgroup') / group.lstrip('/')
                memory = int((cgroup / 'memory.current').read_text())
                max_rss = max(max_rss, memory)
                rss = 0
                for process in (cgroup / 'cgroup.procs').read_text().splitlines():
                    try:
                        fields = Path('/proc/' + process + '/status').read_text().splitlines()
                        rss += int(next(x for x in fields if x.startswith('VmRSS:')).split()[1]) * 1024
                    except (FileNotFoundError, StopIteration):
                        pass
                max_process_rss = max(max_process_rss, rss)
                available = int(next(x for x in Path('/proc/meminfo').read_text().splitlines() if x.startswith('MemAvailable:')).split()[1]) * 1024
                min_available = available if min_available is None else min(min_available, available)
            # docker logs writes diagnostics to stderr; capture both streams explicitly.
            for container, suffix in [(SERVER, '.ollama.log'), (DRIVER, '.driver.log')]:
                logs = subprocess.run(['docker', 'logs', container], text=True, capture_output=True)
                (ROOT / 'results' / (actual_name + suffix)).write_text(logs.stdout + logs.stderr)
            code = run(['docker', 'inspect', DRIVER, '--format', '{{.State.ExitCode}}'])
            events = {}
            server_pid = int(run(['docker', 'inspect', SERVER, '--format', '{{.State.Pid}}']))
            if server_pid:
                server_group = next(line.split(':', 2)[2] for line in Path(f'/proc/{server_pid}/cgroup').read_text().splitlines() if line.startswith('0::'))
                event_file = Path('/sys/fs/cgroup') / server_group.lstrip('/') / 'memory.events'
                events = {k: int(v) for k, v in (line.split() for line in event_file.read_text().splitlines())}
            (ROOT / 'results' / (actual_name + '.resources.json')).write_text(json.dumps({'container_memory_sampled_peak_bytes': max_rss, 'process_rss_sampled_peak_bytes': max_process_rss, 'host_mem_available_min_bytes': min_available, 'memory_events': events, 'live_activity_interruption': conflict, 'exit_code': code}))
            if conflict:
                record_state(actual_name, 'interrupted_for_live_bot')
                raise RuntimeError('Live bot activity detected; stopped benchmark to release CPU/RAM. Resume this series when idle.')
            record_state(actual_name, 'finished', exit_code=code)
            if code != '0':
                print('CONFIG_FAILED ' + actual_name, flush=True)
        record_state('matrix', 'complete')
    finally:
        cleanup()
        (ROOT / 'health-after.json').write_text(json.dumps({'containers': run(['docker', 'ps', '--format', '{{.Names}} {{.Status}}']),
                                                         'git_status': run(['git', '-C', '/root/nextcloud', 'status', '--porcelain=v1'])}))

if __name__ == '__main__':
    main()
