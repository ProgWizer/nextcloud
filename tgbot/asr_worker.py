"""One recording per process. Private result file; no Telegram, Nextcloud or GPT."""
from dataclasses import asdict
import json
import os
from pathlib import Path
import sys
import time
from media_limits import MediaProcessingError
from transcription import load_transcription_model,TranscriptionSettings,transcribe_file

def main():
    os.umask(0o077)
    source,result=map(Path,sys.argv[1:])
    started=time.monotonic()
    try:
        model=load_transcription_model(TranscriptionSettings.from_env())
        segments,info=transcribe_file(model,source)
        data={'segments':[asdict(item) for item in segments],'duration':info.duration,
              'seconds':time.monotonic()-started}
        code=0
    except Exception as error:
        stage=error.stage if isinstance(error,MediaProcessingError) else 'transcription'
        if isinstance(error,RuntimeError) and str(error)=='Audio conversion failed':stage='invalid_media'
        data={'error':stage}
        code=1
    with result.open('x',encoding='utf-8') as stream:json.dump(data,stream,ensure_ascii=False)
    raise SystemExit(code)

if __name__=='__main__':main()
