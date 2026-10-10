import hashlib,json,subprocess,wave
from pathlib import Path
ops=Path('/root/parakeet-integration-20261010')
manifest=json.loads((ops/'release-manifest.json').read_text())
for name,record in manifest.items():
    target=Path('/root/nextcloud')/name
    assert (hashlib.sha256(target.read_bytes()).hexdigest() if target.exists() else None)==record['after'],name
container=json.loads(subprocess.check_output(['docker','inspect','nextcloud-tgbot']))[0]
environment=dict(item.split('=',1) for item in container['Config']['Env'])
assert environment['ASR_MODEL']=='nemo-parakeet-tdt-0.6b-v3'
assert environment['HF_HUB_OFFLINE']=='1'
assert container['State']['Health']['Status']=='healthy'
old=json.loads((ops/'before-deploy.json').read_text())
assert container['Image']!=old['image']
source=ops/'authorized-excerpt.wav'
with wave.open('/root/parakeet-benchmark-20261010/input.wav','rb') as input_audio:
    with wave.open(str(source),'wb') as output_audio:
        output_audio.setparams(input_audio.getparams())
        output_audio.writeframes(input_audio.readframes(30*input_audio.getframerate()))
source.chmod(0o600)
# Copy into the live tmpfs via stdin; never export meeting content.
copy_code="import sys; from pathlib import Path; Path('/tmp/parakeet-deploy-smoke.wav').write_bytes(sys.stdin.buffer.read())"
subprocess.run(['docker','exec','-i','nextcloud-tgbot','python','-c',copy_code],input=source.read_bytes(),check=True)
code='''import asyncio,json,os,sqlite3,tempfile,time
from pathlib import Path
import bot
async def main():
    started=time.monotonic()
    try:
        model=await bot.get_model()
        segments,info=await asyncio.to_thread(bot.transcribe_file,model,Path('/tmp/parakeet-deploy-smoke.wav'))
        assert segments and 29.9<info.duration<30.1
        assert info.language_probability is None
        assert any(any('а'<=ch.lower()<='я' for ch in segment.text) for segment in segments)
        with tempfile.TemporaryDirectory() as temporary:
            output=Path(temporary)/'sample.md'
            bot.write_transcript('authorized-excerpt.wav',segments,None,output)
            assert 'Parakeet TDT 0.6B v3' in output.read_text(encoding='utf-8')
        del model
        await bot.unload_model()
        assert bot.model is None
        path=os.getenv('REVIEW_DB_PATH','/state/reviews.sqlite3')
        with sqlite3.connect('file:'+path+'?mode=ro',uri=True) as database:
            counts={'materials':database.execute('SELECT count(*) FROM materials').fetchone()[0],
                    'drafts':database.execute('SELECT count(*) FROM drafts').fetchone()[0]}
        print(json.dumps({'installed_asr_ok':True,'duration':info.duration,'segments':len(segments),
                          'seconds_with_load':time.monotonic()-started,'counts':counts}))
    finally:
        Path('/tmp/parakeet-deploy-smoke.wav').unlink(missing_ok=True)
asyncio.run(main())
'''
result=subprocess.run(['docker','exec','nextcloud-tgbot','python','-c',code],capture_output=True,text=True)
if result.returncode:
    print('DEPLOYED_ASR_SMOKE_FAILED')
    print(result.stderr[-2000:])
    raise SystemExit(result.returncode)
smoke=json.loads(result.stdout.strip().splitlines()[-1])
assert smoke['counts']=={'materials':old['counts']['materials'],'drafts':old['counts']['drafts']}
report={'healthy':True,'image':container['Image'],'merge_sha':old['release']['merge_sha'],
        'release_files_verified':len(manifest),'model':environment['ASR_MODEL'],
        'cpu_threads':environment['ASR_CPU_THREADS'],'smoke':smoke}
(ops/'deployed-verification.json').write_text(json.dumps(report,indent=2))
print(json.dumps(report))
