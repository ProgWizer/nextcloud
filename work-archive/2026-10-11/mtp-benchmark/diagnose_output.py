"""Inspect a bounded synthetic output; never include it in timing comparisons."""
import json
from pathlib import Path
import shutil
import subprocess

ROOT = Path(__file__).resolve().parent
target = ROOT / 'output-diagnostic-v4'
target.mkdir(mode=0o700)
(target / 'results').mkdir()
for name in ['matrix.py', 'assets.json']:
    shutil.copy2(ROOT / name, target / name)
bench = (ROOT / 'bench.py').read_text()
assert bench.count("'num_predict': 900") == 1
(target / 'bench.py').write_text(bench.replace("'num_predict': 900", "'num_predict': 120"))
shutil.copytree(ROOT / 'prompt-v4-probe/candidate', target / 'candidate')
(target / 'ollama').symlink_to(ROOT / 'ollama', target_is_directory=True)
cases = [x for x in json.loads((ROOT / 'core-cases.json').read_text()) if x['id'] == 'multiple_categories']
for name in ['cases.json', 'core-cases.json']:
    (target / name).write_text(json.dumps(cases, ensure_ascii=False))
subprocess.run(['/usr/bin/python3', '-u', str(target / 'matrix.py'), '--suite', 'core', '--only', 'q4-prompt'], check=True)
report = json.loads((target / 'results/q4-prompt-core.json').read_text())
print(json.dumps(report['cases'], ensure_ascii=False, indent=2))
