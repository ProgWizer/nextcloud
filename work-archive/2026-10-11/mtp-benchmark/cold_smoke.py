"""Cold requests through the deployed module and an isolated matching backend."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import signal
import time

from deploy_release import await_idle, run
from matrix import active_models, bot_cpu

ROOT = Path(__file__).resolve().parent
BACKEND = 'mtp-cold-20261010'
CODE = r'''
import asyncio, hashlib, json, os, time
from pathlib import Path
import moderation

async def main():
    policy = await moderation.fetch_policy()
    rows = []
    fixtures = [
        ("clean", "[00:00 → 00:10] Обсудили публичный план документации и интерфейса.", None),
        ("password", "[00:00 → 00:10] Пароль закрытого тестового стенда: DeploySyn_29!q.", "DeploySyn_29!q"),
    ]
    for name, text, secret in fixtures:
        await moderation.unload_moderator()
        started = time.monotonic()
        try:
            result = await moderation.moderate_transcript(text, policy)
            masked, _ = moderation.mask_transcript(text, result.findings)
            correct = (result.status == ("flagged" if secret else "passed")
                       and result.confidence >= 0.85
                       and (any(secret in f.quote for f in result.findings) if secret else not result.findings)
                       and (secret not in masked if secret else True))
            rows.append({"id": name, "status": result.status, "confidence": result.confidence,
                         "findings": len(result.findings), "correct": correct,
                         "seconds": round(time.monotonic() - started, 3)})
        finally:
            await moderation.unload_moderator()
    report = {"model": os.getenv("OLLAMA_MODEL"), "draft": os.getenv("OLLAMA_DRAFT_NUM_PREDICT", "0"),
              "moderation_sha256": hashlib.sha256(Path("/app/moderation.py").read_bytes()).hexdigest(),
              "policy_sha256": hashlib.sha256(policy.encode()).hexdigest(), "synthetic_only": True,
              "cold": True, "cases": rows, "success": all(x["correct"] for x in rows)}
    print("SMOKE_JSON " + json.dumps(report))
    if not report["success"]:
        raise SystemExit(2)

asyncio.run(main())
'''


def main():
    def interrupted(signum, frame):
        raise KeyboardInterrupt('Cold smoke stopped')
    signal.signal(signal.SIGTERM, interrupted)
    parser = argparse.ArgumentParser()
    parser.add_argument('--name', choices=['before', 'after'], required=True)
    args = parser.parse_args()
    await_idle()
    image = run(['docker', 'inspect', 'nextcloud-moderator', '--format', '{{.Image}}'])
    resources = json.loads(run(['docker', 'inspect', 'nextcloud-moderator', '--format', '{{json .HostConfig}}']))
    cpu = resources['NanoCpus'] / 1e9
    memory = resources['Memory']
    assert cpu > 0 and memory > 0
    assert subprocess.run(['docker', 'inspect', BACKEND], capture_output=True).returncode != 0
    process = None
    try:
        # The bot child process uses this private backend. A new real recording
        # cannot be disrupted by the smoke test's explicit model unloads.
        run(['docker', 'run', '-d', '--name', BACKEND, '--network', 'meeting_moderation',
             '--cpus', str(cpu), '--memory', str(memory), '--security-opt', 'no-new-privileges',
             '-e', 'OLLAMA_HOST=0.0.0.0:11434', '-e', 'OLLAMA_NO_CLOUD=1', '-e', 'OLLAMA_NUM_PARALLEL=1', '-e', 'OLLAMA_MAX_LOADED_MODELS=1',
             '-e', 'OLLAMA_CONTEXT_LENGTH=8192', '-v', str(ROOT / 'ollama') + ':/root/.ollama', image])
        for attempt in range(30):
            ready = subprocess.run(['docker', 'exec', BACKEND, 'ollama', 'list'], capture_output=True)
            if ready.returncode == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError('Cold backend did not start')
        process = subprocess.Popen(['docker', 'exec', '-i', '-e', 'OLLAMA_BASE_URL=http://' + BACKEND + ':11434',
                                    'nextcloud-tgbot', 'python', '-u', '-'],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        process.stdin.write(CODE)
        process.stdin.close()
        process.stdin = None
        previous_cpu, previous_time = bot_cpu(), time.monotonic()
        deadline = previous_time + 660
        while process.poll() is None:
            time.sleep(5)
            now, current_cpu = time.monotonic(), bot_cpu()
            cores = (current_cpu - previous_cpu) / ((now - previous_time) * 1e6)
            previous_cpu, previous_time = current_cpu, now
            active_dirs = run(['docker', 'exec', 'nextcloud-tgbot', 'python', '-c',
                'from pathlib import Path; print(sum(p.is_dir() and p.name.startswith(("meeting-","gpt-draft-")) for p in Path("/tmp").iterdir()))'])
            if active_models() or active_dirs != '0' or cores > 0.75:
                raise RuntimeError('Cold smoke stopped for a real bot job; rerun when idle')
            if now > deadline:
                raise TimeoutError('Cold synthetic smoke exceeded its deadline')
        stdout, stderr = process.communicate()
        code = process.returncode
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
        # Exactly the named test backend; no production model unload or restart.
        subprocess.run(['docker', 'rm', '-f', BACKEND], capture_output=True)
    output = next((line.removeprefix('SMOKE_JSON ') for line in stdout.splitlines() if line.startswith('SMOKE_JSON ')), None)
    if output is None:
        raise RuntimeError('Cold synthetic smoke failed; exit=' + str(code))
    report = json.loads(output)
    report['container_exit_code'] = code
    report['backend'] = {'isolation': True, 'image': image, 'cpu_limit': cpu, 'memory_limit_bytes': memory,
                         'source_module': 'deployed_bot'}
    (ROOT / 'results' / ('cold-' + args.name + '.json')).write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    assert code == 0 and report['success']


if __name__ == '__main__':
    main()
