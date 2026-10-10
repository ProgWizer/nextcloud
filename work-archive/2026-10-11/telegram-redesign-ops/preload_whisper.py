"""Populate the existing local model cache and test the installed decoder."""
import asyncio
import json
import logging
import os
from pathlib import Path
import tempfile
import time
import wave

import bot
from transcription import transcribe_file

logging.basicConfig(level=logging.ERROR)

async def main():
    started = time.monotonic()
    try:
        model = await bot.get_model()
        with tempfile.TemporaryDirectory(prefix='whisper-synthetic-') as directory:
            source = Path(directory) / 'silence.wav'
            with wave.open(str(source), 'wb') as output:
                output.setnchannels(1)
                output.setsampwidth(2)
                output.setframerate(16000)
                output.writeframes(b'\x00\x00' * 32000)
            segments, info = await asyncio.to_thread(transcribe_file, model, source)
            assert info.duration > 0
            assert not segments, 'Silence produced a hallucinated segment'
        del model
        await bot.unload_model()
        print(json.dumps({'model': os.environ.get('WHISPER_MODEL'),
                          'cache_ready': True, 'decoder_smoke_test': 'passed',
                          'test_audio': 'synthetic silence',
                          'elapsed_seconds': round(time.monotonic()-started, 1)}))
    except Exception as error:
        print(json.dumps({'cache_ready': False, 'error_type': type(error).__name__}))
        raise SystemExit(1) from None

asyncio.run(main())
