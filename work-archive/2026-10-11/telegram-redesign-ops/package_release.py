from pathlib import Path
import subprocess
import tarfile
import hashlib
import json

root = Path(r'C:\Users\ACER\Documents\ChatGPT\Транскрибатор\nextcloud-server-46\telegram-release')
dest = Path(__file__).parent
files = subprocess.check_output(['git','ls-files','-z'],cwd=root).decode('utf-8').rstrip('\0').split('\0')
assert all(not (Path(n).name.startswith('.env') and not n.endswith('.env.example')) for n in files)
with tarfile.open(dest/'release-source.tar.gz','w:gz') as tf:
    for name in files:
        tf.add(root/name,arcname=name,recursive=False)
manifest = {n:hashlib.sha256((root/n).read_bytes()).hexdigest() for n in files}
(dest/'release-manifest.json').write_text(json.dumps(manifest,ensure_ascii=False),encoding='utf-8')
baseline = {}
with tarfile.open(dest/'server-source.tar.gz') as tf:
    for member in tf.getmembers():
        if member.isfile():
            baseline[member.name] = hashlib.sha256(tf.extractfile(member).read()).hexdigest()
(dest/'baseline-manifest.json').write_text(json.dumps(baseline,ensure_ascii=False),encoding='utf-8')
print(json.dumps({'files':len(files),'root_files':[str(root/n) for n in files if '/' not in n],
                 'bot_files':[str(root/n) for n in files if n.startswith('tgbot/')]},ensure_ascii=False))
