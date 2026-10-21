"""Cancelable ASR process group, including ffmpeg; sensitive env is not inherited."""
import json
import logging
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
from media_limits import MediaLimits,MediaProcessingError
from transcription import Segment,TranscriptionInfo,TranscriptionSettings

def worker_environment():
    names={'PATH','LANG','LC_ALL','TZ','SYSTEMROOT','PYTHONPATH','PYTHONDONTWRITEBYTECODE',
           'ASR_MODEL','ASR_MODEL_DIR','ASR_CPU_THREADS','ASR_MAX_SPEECH_SECONDS',
           'ASR_VAD_MIN_SILENCE_MS','OMP_NUM_THREADS','HF_HOME','HF_HUB_OFFLINE','XDG_CACHE_HOME',
           'MAX_MEDIA_DURATION_SECONDS','MEDIA_CONVERSION_TIMEOUT_SECONDS','ASR_TIMEOUT_SECONDS',
           'MEDIA_PROBE_TIMEOUT_SECONDS','MEDIA_TMP_RESERVE_MIB'}
    return {key:value for key,value in os.environ.items() if key.upper() in names}

class ASRProcess:
    def __init__(self):
        self.settings=TranscriptionSettings.from_env()
        self.limits=MediaLimits.from_env()
        self.lock=threading.RLock();self.process=None;self.closed=False
    def kill(self,process):
        try:
            if os.name=='posix':os.killpg(process.pid,signal.SIGKILL)
            elif getattr(process, 'worker_job', None) is not None:process.worker_job.terminate()
            elif process.poll() is None:process.kill()
        except ProcessLookupError:pass
        process.wait(timeout=5)
    def close(self):
        with self.lock:
            self.closed=True
            if self.process is not None:self.kill(self.process)
    def transcribe(self,source):
        with tempfile.TemporaryDirectory(prefix='asr-result-') as folder:
            result=Path(folder)/'result.json'
            with self.lock:
                if self.closed:raise MediaProcessingError('transcription')
                args=[sys.executable,str(Path(__file__).with_name('asr_worker.py')),str(source.resolve()),str(result)]
                environment=worker_environment();environment['TMPDIR']=folder
                if os.name == 'nt':
                    from windows_job import spawn
                    process = spawn(args, env=environment)
                else:
                    process=subprocess.Popen(args,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,env=environment,start_new_session=True)
                self.process=process
            try:
                try:code=process.wait(timeout=self.limits.processing_seconds)
                except subprocess.TimeoutExpired:
                    self.kill(process);raise MediaProcessingError('processing_timeout') from None
                if not result.is_file() or result.is_symlink() or result.stat().st_size>8*1024**2:
                    raise MediaProcessingError('transcription')
                data=json.loads(result.read_text(encoding='utf-8'))
                if code:raise MediaProcessingError(data.get('error','transcription'))
                duration=float(data['duration'])
                if not math.isfinite(duration) or not 0<=duration<=self.limits.duration_seconds:
                    raise MediaProcessingError('transcription')
                segments=[];previous=0.
                for item in data['segments']:
                    start,end=float(item['start']),float(item['end']);text=item['text']
                    if not (isinstance(text,str) and math.isfinite(start) and math.isfinite(end)
                            and previous<=start<=end<=duration+0.1):raise MediaProcessingError('transcription')
                    previous=start;segments.append(Segment(start,min(end,duration),text))
                logging.info('ASR process completed: audio_seconds=%.1f seconds=%.1f chunks=%d',
                             duration,float(data['seconds']),len(segments))
                return segments,TranscriptionInfo(duration)
            finally:
                with self.lock:
                    self.kill(process)
                    if self.process is process:self.process=None

def transcribe_managed(process,source):
    return process.transcribe(source)
