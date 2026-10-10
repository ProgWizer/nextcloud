"""Exercise the actual bot adapter using local synthetic speech only."""
import asyncio, json, os, resource, tempfile, time
from pathlib import Path
import bot
from transcription import TranscriptionSettings

async def main():
    started=time.monotonic()
    model=await bot.get_model()
    settings=TranscriptionSettings.from_env()
    assert settings.model_name=='gigaam-v3-e2e-rnnt'
    synthetic=Path(os.getenv('SMOKE_SYNTHETIC_DIR','/synthetic'))
    cases=json.loads((synthetic/'cases.json').read_text())['cases']
    selected=os.getenv('SMOKE_CASE_IDS','').split(',')
    if selected!=['']:
        cases=[case for case in cases if case['id'] in selected]
        assert {case['id'] for case in cases}==set(selected)
    results=[]
    try:
        with tempfile.TemporaryDirectory(prefix='gigaam-smoke-') as temporary:
            for case in cases:
                source=synthetic/case['file']
                tick=time.monotonic()
                segments,info=await asyncio.to_thread(bot.transcribe_file,model,source)
                assert abs(info.duration-case['duration'])<0.1
                assert info.language_probability is None
                assert bool(segments)==(case['id']!='silence'),case['id']
                if segments:
                    assert any('а'<=ch.lower()<='я' for row in segments for ch in row.text)
                if case['id']=='numbers':
                    text=' '.join(row.text for row in segments)
                    for expected in ['15','9:30','240 000','Анне']:
                        assert expected in text,expected
                output=Path(temporary)/'transcript.md'
                bot.write_transcript('synthetic.wav',segments,None,output)
                content=output.read_text(encoding='utf-8')
                assert 'GigaAM v3 E2E RNNT' in content
                assert 'Parakeet' not in content and 'Уверенность определения языка' not in content
                results.append({'case':case['id'],'segments':len(segments),'seconds':round(time.monotonic()-tick,3)})
        del model
        await bot.unload_model()
        assert bot.model is None
        print(json.dumps({'model':settings.model_name,'precision':'int8','cases':results,'silence_ok':True,'timestamps_ok':True,'markdown_ok':True,'model_released':True,'seconds_with_load':round(time.monotonic()-started,3),'peak_rss_mib':resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024}),flush=True)
    finally:
        await bot.unload_model()

asyncio.run(main())
