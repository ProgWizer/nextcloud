"""Two synthetic cases at 8 GiB to check observed Q8/MTP memory pressure."""
import json
from pathlib import Path
import shutil
import subprocess
import time

ROOT = Path(__file__).resolve().parent


def main():
    probe = ROOT / 'memory8g-probe'
    probe.mkdir(exist_ok=True)
    for name in ['candidate', 'baseline']:
        shutil.copytree(ROOT / name, probe / name, dirs_exist_ok=True)
    for name in ['bench.py', 'assets.json']:
        shutil.copy2(ROOT / name, probe / name)
    matrix = (ROOT / 'matrix.py').read_text()
    assert matrix.count("'--memory', '7g'") == 1
    assert matrix.count("'memory': '7g'") == 1
    matrix = matrix.replace("'--memory', '7g'", "'--memory', '8g'").replace("'memory': '7g'", "'memory': '8g'")
    (probe / 'matrix.py').write_text(matrix)
    cases = json.loads((ROOT / 'core-cases.json').read_text())
    cases = [x for x in cases if x['id'] in ['clean_planning', 'personal_email']]
    assert len(cases) == 2
    for name in ['cases.json', 'core-cases.json']:
        (probe / name).write_text(json.dumps(cases, ensure_ascii=False, indent=2))
    if not (probe / 'ollama').exists():
        (probe / 'ollama').symlink_to(ROOT / 'ollama', target_is_directory=True)
    (probe / 'results').mkdir(exist_ok=True)
    while True:
        result = subprocess.run(['python3', '-u', str(probe / 'matrix.py'), '--suite', 'core', '--only', 'q8-mtp'])
        if result.returncode == 0:
            break
        status_path = probe / 'status.json'
        state = json.loads(status_path.read_text()) if status_path.exists() else {}
        if state.get('state') != 'interrupted_for_live_bot':
            raise RuntimeError('8 GiB diagnostic failed; see its isolated results')
        time.sleep(15)
    data = json.loads((probe / 'results/q8-mtp-core.json').read_text())
    print('MEMORY_PROBE_FINISHED ' + json.dumps(data.get('summary', {})), flush=True)


if __name__ == '__main__':
    main()
