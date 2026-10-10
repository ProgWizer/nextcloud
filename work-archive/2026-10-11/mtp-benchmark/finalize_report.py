"""Finalize the synthetic report without losing deployment rollback checks."""
import hashlib
import json
from pathlib import Path
import subprocess
import time

from deploy_release import STATE, RELEASE, EXPERIMENT, checked_path, digest


def main():
    state = json.loads(STATE.read_text())
    assert state['state'] == 'deployed'
    cold = json.loads((EXPERIMENT / 'results/cold-after.json').read_text())
    assert cold['success'] and cold['container_exit_code'] == 0
    subprocess.run(['python3', str(EXPERIMENT / 'analyze.py')], check=True, capture_output=True)
    name = 'tgbot/MODERATION_BENCHMARK_20261010.txt'
    expected = state['manifest'][name]['after_sha256']
    target = checked_path(name)
    assert digest(target) == expected, 'Concurrent report edit detected'
    assert digest(RELEASE / name) == expected
    data = (EXPERIMENT / 'results/report.txt').read_bytes() + b'\n\n' + (EXPERIMENT / 'EXPERIMENT.txt').read_bytes()
    updated = hashlib.sha256(data).hexdigest()
    (RELEASE / name).write_bytes(data)
    target.write_bytes(data)
    state.setdefault('report_initial_sha256', expected)
    state['manifest'][name]['after_sha256'] = updated
    state['report_updated_utc'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    STATE.write_text(json.dumps(state, indent=2))
    manifest_path = RELEASE / 'manifest.json'
    manifest = json.loads(manifest_path.read_text())
    manifest[name]['after_sha256'] = updated
    manifest_path.write_text(json.dumps(manifest, indent=2))
    print('REPORT_FINALIZED ' + updated, flush=True)


if __name__ == '__main__':
    main()
