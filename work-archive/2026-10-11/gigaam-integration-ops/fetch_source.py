import hashlib, json, subprocess, zipfile
from pathlib import Path

root=Path('/root/nextcloud')
ops=Path('/root/gigaam-integration-20261010')
ops.mkdir(mode=0o700, exist_ok=True)
names=['AGENTS.md','README.md','docker-compose.yml']
names += [str(p.relative_to(root)) for p in sorted((root/'tgbot').iterdir()) if p.is_file() and (p.suffix in {'.py','.md','.yml'} or p.name in {'Dockerfile','requirements.txt','.env.example','.dockerignore'})]
manifest={name:hashlib.sha256((root/name).read_bytes()).hexdigest() for name in names}
with zipfile.ZipFile(ops/'source.zip','w',zipfile.ZIP_DEFLATED) as archive:
    for name in names: archive.write(root/name,name)
    archive.writestr('source-manifest.json',json.dumps(manifest,indent=2))
data=json.loads(subprocess.check_output(['docker','inspect','nextcloud-tgbot']))[0]
env=dict(item.split('=',1) for item in data['Config']['Env'])
keys=['ASR_MODEL','ASR_MODEL_DIR','ASR_CPU_THREADS','ASR_MAX_SPEECH_SECONDS','ASR_VAD_MIN_SILENCE_MS','HF_HUB_OFFLINE','OLLAMA_MODEL','OLLAMA_DRAFT_NUM_PREDICT']
runtime={'image':data['Image'],'tag':data['Config']['Image'],'settings':{k:env.get(k) for k in keys},'mounts':data['Mounts'],'started':data['State']['StartedAt']}
(ops/'runtime.json').write_text(json.dumps(runtime,indent=2))
code='import hashlib,json,pathlib; names='+repr([Path(n).name for n in names if n.startswith('tgbot/')])+"; print(json.dumps({n:hashlib.sha256((pathlib.Path('/app')/n).read_bytes()).hexdigest() for n in names if (pathlib.Path('/app')/n).is_file()}))"
live=json.loads(subprocess.check_output(['docker','exec','nextcloud-tgbot','python','-c',code]))
print('SOURCE_IMAGE_DIFFERENCES',json.dumps([n for n in names if n.startswith('tgbot/') and Path(n).name in live and manifest[n]!=live[Path(n).name]]))
print('FILES',json.dumps(names,ensure_ascii=False))
print('ROOT_INSTRUCTIONS_MIDDLE')
print('\n'.join((root/'AGENTS.md').read_text().splitlines()[65:145]))
