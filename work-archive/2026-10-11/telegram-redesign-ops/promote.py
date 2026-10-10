"""Promote the reviewed source, preserving server-only configuration and data."""
from pathlib import Path
import hashlib
import json
import shutil
import subprocess
import sys

root = Path('/root/nextcloud').resolve()
candidate = Path('/tmp/telegram-redesign-candidate').resolve()
baseline = json.loads(Path('/tmp/telegram-redesign-baseline.json').read_text())
manifest = json.loads(Path('/tmp/telegram-redesign-manifest.json').read_text())
files = [n for n in manifest if n.startswith(('tgbot/','scripts/')) or n in {
    '.gitattributes','AGENTS.md','README.md','ОПИСАНИЕ_ПРОЕКТА.md','ТЗ_развития_бота.md'}]
conflicts = []
for name in files:
    target = (root/name).resolve()
    assert root in target.parents and not target.is_symlink()
    assert not (target.name.startswith('.env') and target.name != '.env.example')
    source = candidate/name
    assert hashlib.sha256(source.read_bytes()).hexdigest() == manifest[name], name
    if target.exists():
        current = hashlib.sha256(target.read_bytes()).hexdigest()
        if current != manifest[name] and current != baseline.get(name):
            conflicts.append(name)
if conflicts:
    print('CONCURRENT_CHANGES: ' + json.dumps(conflicts,ensure_ascii=False))
    sys.exit(2)
if len(sys.argv) < 2 or sys.argv[1] != '--apply':
    print('SOURCE_GUARD_OK: ' + str(len(files)) + ' files')
    sys.exit(0)
for name in files:
    target = root/name
    target.parent.mkdir(parents=True,exist_ok=True)
    shutil.copyfile(candidate/name,target)
print('SOURCE_PROMOTED: ' + str(len(files)) + ' files')
receipt = {'github_merge':sys.argv[2],'files':{n:manifest[n] for n in files}}
Path('/root/nextcloud/.telegram-redesign-release.json').write_text(json.dumps(receipt,ensure_ascii=False))
