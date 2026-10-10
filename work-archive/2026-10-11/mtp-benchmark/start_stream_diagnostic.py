"""Run a single isolated response-prefix diagnostic."""
import json
from pathlib import Path
import shutil
import subprocess

ROOT = Path(__file__).resolve().parent
target = ROOT / 'stream-diagnostic-v4'
target.mkdir(mode=0o700)
(target / 'results').mkdir()
for name in ['matrix.py', 'assets.json']:
    shutil.copy2(ROOT / name, target / name)
shutil.copy2(ROOT / 'stream_diagnostic.py', target / 'bench.py')
shutil.copytree(ROOT / 'prompt-v4-probe/candidate', target / 'candidate')
(target / 'ollama').symlink_to(ROOT / 'ollama', target_is_directory=True)
cases = [x for x in json.loads((ROOT / 'core-cases.json').read_text()) if x['id'] == 'multiple_categories']
(target / 'cases.json').write_text(json.dumps(cases, ensure_ascii=False))
subprocess.run(['/usr/bin/python3', '-u', str(target / 'matrix.py'), '--suite', 'core', '--only', 'q4-prompt'], check=True)
