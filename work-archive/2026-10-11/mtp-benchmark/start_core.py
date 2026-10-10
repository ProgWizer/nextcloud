"""Wait for the compatibility pilot; freeze it; run comparison and validation."""
import json
from pathlib import Path
import shutil
import subprocess
import time

ROOT = Path(__file__).resolve().parent.parent
INCOMING = ROOT / 'incoming'


def main():
    while subprocess.run(['systemctl', 'is-active', '--quiet', 'mtp-pilot-20261010.service']).returncode == 0:
        time.sleep(15)
    for name in ['q4-prompt', 'q4-mtp', 'q8-prompt', 'q8-mtp']:
        result = json.loads((ROOT / 'results' / (name + '-pilot.json')).read_text())
        assert result.get('complete') and result.get('schema_verified'), 'Pilot not complete: ' + name
        assert result['summary']['errors'] == 0, 'Pilot failed: ' + name
    archive = ROOT / 'pilot-v1'
    if not archive.exists():
        archive.mkdir()
        for name in ['candidate', 'bench.py', 'matrix.py', 'cases.json']:
            source, target = ROOT / name, archive / name
            if source.is_dir():
                shutil.copytree(source, target)
            else:
                shutil.copy2(source, target)
    for name in ['candidate', 'bench.py', 'matrix.py', 'cases.json', 'core-cases.json', 'analyze.py', 'EXPERIMENT.txt']:
        source, target = INCOMING / name, ROOT / name
        if source.is_dir():
            shutil.copytree(source, target, dirs_exist_ok=True)
        else:
            shutil.copy2(source, target)
    subprocess.run(['/usr/bin/python3', '-u', str(ROOT / 'matrix.py'), '--suite', 'core'], check=True)
    subprocess.run(['/usr/bin/python3', str(ROOT / 'analyze.py')], check=True)
    eligible = []
    baseline = json.loads((ROOT / 'results/q4-original-core.json').read_text())
    for name in ['q4-prompt', 'q4-mtp', 'q8-prompt', 'q8-mtp']:
        result = json.loads((ROOT / 'results' / (name + '-core.json')).read_text())
        summary = result.get('summary', {})
        if (result.get('complete') and result.get('schema_verified') and len(result['cases']) == 11
            and summary.get('targets_found') == summary.get('targets')
            and summary.get('unsafe_passes') == 0 and summary.get('errors') == 0
            and summary.get('correct', 0) >= baseline.get('summary', {}).get('correct', 0)):
            eligible.append((-summary['correct'], summary['median_seconds'], name))
    if not eligible:
        (ROOT / 'selection.json').write_text(json.dumps({'state': 'no_qualified_candidate'}))
        raise RuntimeError('No candidate qualified. Production unchanged; inspect saved failures.')
    selected = min(eligible)[2]
    (ROOT / 'selection.json').write_text(json.dumps({'state': 'validating', 'selected': selected}, indent=2))
    subprocess.run(['/usr/bin/python3', '-u', str(ROOT / 'matrix.py'), '--suite', 'extended', '--only', selected], check=True)
    subprocess.run(['/usr/bin/python3', str(ROOT / 'analyze.py')], check=True)
    extra = json.loads((ROOT / 'results' / (selected + '-extended.json')).read_text())
    summary = extra.get('summary', {})
    qualified = (extra.get('complete') and extra.get('schema_verified') and len(extra['cases']) == 20
                 and summary.get('targets_found') == summary.get('targets')
                 and summary.get('unsafe_passes') == 0 and summary.get('errors') == 0)
    (ROOT / 'selection.json').write_text(json.dumps({'state': 'validated' if qualified else 'needs_review',
                                                  'selected': selected, 'extended_summary': summary}, indent=2))
    print('VALIDATION_FINISHED ' + selected + ' qualified=' + str(qualified), flush=True)
    # This program never changes production files, images, environment or volumes.


if __name__ == '__main__':
    main()
