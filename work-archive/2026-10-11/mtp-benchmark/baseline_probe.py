"""Compare observed safe false positives with the unchanged production prompt."""
import json
from pathlib import Path
import shutil
import subprocess
import time

ROOT = Path(__file__).resolve().parent


def main():
    while subprocess.run(['systemctl', 'is-active', '--quiet', 'mtp-main-v5-20261010.service']).returncode == 0:
        time.sleep(15)
    extra = json.loads((ROOT / 'results/q4-prompt-extended.json').read_text())
    assert extra.get('complete'), 'Extended validation must finish first'
    ids = {x['id'] for x in extra['cases'] if x['targets'] == 0 and not x['correct']}
    if not ids:
        print('BASELINE_PROBE_NOT_NEEDED', flush=True)
        return
    probe = ROOT / 'baseline-false-positive-probe'
    probe.mkdir(exist_ok=True)
    for name in ['baseline', 'candidate']:
        shutil.copytree(ROOT / name, probe / name, dirs_exist_ok=True)
    for name in ['bench.py', 'matrix.py', 'assets.json']:
        shutil.copy2(ROOT / name, probe / name)
    cases = [x for x in json.loads((ROOT / 'cases.json').read_text()) if x['id'] in ids]
    assert len(cases) == len(ids)
    for name in ['cases.json', 'core-cases.json']:
        (probe / name).write_text(json.dumps(cases, ensure_ascii=False, indent=2))
    if not (probe / 'ollama').exists():
        (probe / 'ollama').symlink_to(ROOT / 'ollama', target_is_directory=True)
    (probe / 'results').mkdir(exist_ok=True)
    while True:
        result = subprocess.run(['python3', '-u', str(probe / 'matrix.py'), '--suite', 'core', '--only', 'q4-original'])
        if result.returncode == 0:
            break
        path = probe / 'status.json'
        state = json.loads(path.read_text()) if path.exists() else {}
        if state.get('state') != 'interrupted_for_live_bot':
            raise RuntimeError('Baseline diagnostic failed; see its isolated results')
        time.sleep(15)
    data = json.loads((probe / 'results/q4-original-core.json').read_text())
    print('BASELINE_PROBE_FINISHED ' + json.dumps(data.get('summary', {})), flush=True)


if __name__ == '__main__':
    main()
