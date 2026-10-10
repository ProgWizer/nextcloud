import hashlib,json,subprocess,tarfile
from pathlib import Path
root=Path(__file__).resolve().parents[1]/'parakeet-integration'
ops=Path(__file__).parent
tracked=set(subprocess.check_output(['git','diff','--name-only','HEAD'],cwd=root,text=True).splitlines())
new=set(subprocess.check_output(['git','ls-files','--others','--exclude-standard'],cwd=root,text=True).splitlines())
allowed={'AGENTS.md','README.md','scripts/deploy.sh','tgbot/.env.example','tgbot/AGENTS.md',
         'tgbot/README.md','tgbot/bot.py','tgbot/compose.fast.yml','tgbot/compose.yml',
         'tgbot/healthcheck.py','tgbot/intake.py','tgbot/requirements.txt',
         'tgbot/test_media_pipeline.py','tgbot/test_transcription.py','tgbot/transcription.py',
         'tgbot/asr_models.py','tgbot/preload_asr.py','tgbot/test_transcription_parakeet.py'}
assert tracked|new==allowed, (tracked|new)-allowed
baseline=json.loads((ops/'baseline.json').read_text())
manifest={}
with tarfile.open(ops/'release.tar.gz','w:gz') as archive:
    for name in sorted(allowed):
        path=root/name
        data=path.read_bytes() if path.exists() else None
        manifest[name]={'before':baseline.get(name),
                        'after':hashlib.sha256(data).hexdigest() if data is not None else None}
        if data is not None:
            archive.add(path,arcname=name)
(ops/'release-manifest.json').write_text(json.dumps(manifest,indent=2))
print(json.dumps({'release_files':len(manifest)}))
