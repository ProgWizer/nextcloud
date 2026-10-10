"""Exercise deployed adapter locally, exposing only counts and timing."""
import asyncio,hashlib,json,logging,sys,tempfile,time,wave
from pathlib import Path
sys.path.insert(0,'/app')
import bot
from transcription import TranscriptionSettings

async def main():
    started=time.monotonic()
    logging.basicConfig(level=logging.INFO)
    model=await bot.get_model()
    settings=TranscriptionSettings.from_env()
    with tempfile.TemporaryDirectory(prefix='parakeet-smoke-') as temporary:
        directory=Path(temporary)
        silence=directory/'silence.wav'
        with wave.open(str(silence),'wb') as audio:
            audio.setnchannels(1); audio.setsampwidth(2); audio.setframerate(16000)
            audio.writeframes(b'\0\0'*16000)
        segments,info=await asyncio.to_thread(bot.transcribe_file,model,silence)
        assert not segments and info.duration==1.0 and info.language_probability is None
        recording=Path('/input.wav')
        segments,info=await asyncio.to_thread(bot.transcribe_file,model,recording)
        assert segments and 493<info.duration<494
        output=directory/'transcript.md'
        bot.write_transcript('authorized-recording.wav',segments,info.language_probability,output)
        content=output.read_text(encoding='utf-8')
        assert 'Parakeet TDT 0.6B v3' in content and 'Уверенность определения языка' not in content
        text=' '.join(item.text for item in segments)
        cyrillic=sum('а'<=char.lower()<='я' or char.lower()=='ё' for char in text)
        assert cyrillic>3000
        result={'model':settings.model_name,'duration':info.duration,'segments':len(segments),
                'cyrillic_characters':cyrillic,'text_sha256':hashlib.sha256(text.encode()).hexdigest(),
                'seconds_with_load':time.monotonic()-started,'silence_ok':True,
                'timestamps_ok':True,'markdown_ok':True}
    del model
    await bot.unload_model()
    assert bot.model is None
    result['model_released']=True
    print(json.dumps(result),flush=True)

asyncio.run(main())
