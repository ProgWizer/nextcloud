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
    source,result=map(Path,sys.argv[1:3])
    started=time.monotonic()
    try:
        from asr_resources import apply_address_limit
        apply_address_limit()
        if sys.argv[3:4] == ['--labels']:
            import wave
            from transcription import Segment, TranscriptionInfo
            from speaker_diarization import labels_for_segments, run
            items=json.loads(Path(sys.argv[4]).read_text(encoding='utf-8'))
            segments=[Segment(**item) for item in items]
            with wave.open(str(source),'rb') as audio:
                duration=audio.getnframes()/audio.getframerate()
            labels=labels_for_segments(segments,run(source,duration))
            segments=[Segment(s.start,s.end,s.text,label) for s,label in zip(segments,labels,strict=True)]
            info=TranscriptionInfo(duration)
        else:
            model=load_transcription_model(TranscriptionSettings.from_env())
            segments,info=transcribe_file(model,source,diarize=sys.argv[3:]==['--diarize'])
        data={'segments':[asdict(item) for item in segments],'duration':info.duration,
              'seconds':time.monotonic()-started}
        code=0
    except Exception as error:
        stage=error.stage if isinstance(error,MediaProcessingError) else 'memory' if isinstance(error,MemoryError) else 'transcription'
        if isinstance(error,RuntimeError) and str(error)=='Audio conversion failed':stage='invalid_media'
        data={'error':stage}
        code=1
    with result.open('x',encoding='utf-8') as stream:json.dump(data,stream,ensure_ascii=False)
    raise SystemExit(code)

if __name__=='__main__':main()
