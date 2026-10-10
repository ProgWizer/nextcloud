"""Probe the failed categories before rerunning the corrected comparison."""
import json
from pathlib import Path
import shutil
import subprocess
import time

ROOT = Path(__file__).resolve().parent.parent


def run_protected(command, folder):
    while True:
        result = subprocess.run(command)
        if result.returncode == 0:
            return
        status_file = folder / 'status.json'
        state = json.loads(status_file.read_text()).get('state') if status_file.is_file() else None
        if state != 'interrupted_for_live_bot':
            result.check_returncode()
        print('WAITING_FOR_LIVE_BOT; resume identical completed cases only', flush=True)
        time.sleep(15)


def main():
    probe = ROOT / 'prompt-v5-probe'
    if not probe.exists():
        probe.mkdir(mode=0o700)
        (probe / 'results').mkdir()
        for name in ['bench.py', 'matrix.py', 'assets.json']:
            shutil.copy2(ROOT / name, probe / name)
        shutil.copytree(ROOT / 'incoming/candidate', probe / 'candidate')
        (probe / 'ollama').symlink_to(ROOT / 'ollama', target_is_directory=True)
        cases = json.loads((ROOT / 'core-cases.json').read_text())
        cases = [x for x in cases if x['id'] in {'client_terms', 'multiple_categories'}]
        assert len(cases) == 2
        (probe / 'cases.json').write_text(json.dumps(cases, ensure_ascii=False))
        (probe / 'core-cases.json').write_text(json.dumps(cases, ensure_ascii=False))
    else:
        for name in ['moderation.py', 'moderation_policy.md']:
            assert (probe / 'candidate' / name).read_bytes() == (ROOT / 'incoming/candidate' / name).read_bytes()
    run_protected(['/usr/bin/python3', '-u', str(probe / 'matrix.py'), '--suite', 'core', '--only', 'q4-prompt'], probe)
    result = json.loads((probe / 'results/q4-prompt-core.json').read_text())
    summary = result['summary']
    assert result.get('complete') and result.get('schema_verified')
    assert summary['correct'] == 2 and summary['targets_found'] == summary['targets']
    assert summary['unsafe_passes'] == 0 and summary['errors'] == 0
    print('PROMPT_V5_PROBE_PASSED ' + json.dumps(summary), flush=True)
    run_protected(['/usr/bin/python3', '-u', str(ROOT / 'incoming/start_core.py')], ROOT)


if __name__ == '__main__':
    main()
