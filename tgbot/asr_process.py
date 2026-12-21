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
import time
from media_limits import MediaLimits,MediaProcessingError
from transcription import Segment,TranscriptionInfo,TranscriptionSettings

def worker_environment():
    names={'PATH','LANG','LC_ALL','TZ','SYSTEMROOT','PYTHONPATH','PYTHONDONTWRITEBYTECODE',
           'ASR_MODEL','ASR_MODEL_DIR','ASR_CPU_THREADS','ASR_MAX_SPEECH_SECONDS',
           'ASR_VAD_MIN_SILENCE_MS','OMP_NUM_THREADS','HF_HOME','HF_HUB_OFFLINE','XDG_CACHE_HOME',
           'MAX_MEDIA_DURATION_SECONDS','MEDIA_CONVERSION_TIMEOUT_SECONDS','ASR_TIMEOUT_SECONDS',
           'MEDIA_PROBE_TIMEOUT_SECONDS','MEDIA_TMP_RESERVE_MIB',
           'BITRIX_DIARIZATION_MODEL','BITRIX_DIARIZATION_PYTHON',
           'DIARIZATION_SPEAKERS','DIARIZATION_THRESHOLD','DIARIZATION_CPU_THREADS'}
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
    def _transcribe_single(self,source,*,diarize=False,labels=None,timeout=None):
        from processing_failure import oom_kills, worker_failure
        memory_before = oom_kills()
        with tempfile.TemporaryDirectory(prefix='asr-result-') as folder:
            result=Path(folder)/'result.json'
            with self.lock:
                if self.closed:raise MediaProcessingError('transcription')
                args=[sys.executable,str(Path(__file__).with_name('asr_worker.py')),str(source.resolve()),str(result)]
                if labels is not None:
                    label_file=Path(folder)/'segments.json'
                    label_file.write_text(json.dumps(labels),encoding='utf-8')
                    args.extend(['--labels',str(label_file)])
                elif diarize:
                    args.append('--diarize')
                environment=worker_environment();environment['TMPDIR']=folder
                if os.name == 'nt':
                    from windows_job import spawn
                    process = spawn(args, env=environment)
                else:
                    process=subprocess.Popen(args,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,env=environment,start_new_session=True)
                self.process=process
            try:
                try:code=self.wait_bounded(process, timeout or self.limits.processing_seconds)
                except subprocess.TimeoutExpired:
                    self.kill(process);raise MediaProcessingError('processing_timeout') from None
                failure = worker_failure(code, memory_before, oom_kills())
                if code and failure == 'memory':
                    raise MediaProcessingError('memory')
                if not result.is_file() or result.is_symlink() or result.stat().st_size>8*1024**2:
                    raise MediaProcessingError(failure)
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
                    speaker = item.get('speaker', '')
                    if not isinstance(speaker, str):
                        raise MediaProcessingError('transcription')
                    previous=start;segments.append(Segment(start,min(end,duration),text,speaker))
                logging.info('ASR process completed: audio_seconds=%.1f seconds=%.1f chunks=%d',
                             duration,float(data['seconds']),len(segments))
                return segments,TranscriptionInfo(duration)
            finally:
                with self.lock:
                    self.kill(process)
                    if self.process is process:self.process=None


    def wait_bounded(self, process, seconds):
        from asr_resources import group_rss, memory_ceiling_reached
        deadline = time.monotonic() + seconds
        peak = 0
        while process.poll() is None:
            rss = group_rss(process.pid)
            peak = max(peak, rss)
            if memory_ceiling_reached(rss):
                self.kill(process)
                logging.warning('ASR worker stopped before memory ceiling: peak_mib=%d', peak // 1024**2)
                raise MediaProcessingError('memory')
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired('local ASR worker', seconds)
            time.sleep(.2)
        logging.info('ASR worker peak_mib=%d', peak // 1024**2)
        return process.returncode

    def convert(self, source, wav, seconds):
        from bounded_asr import conversion_arguments
        with self.lock:
            if self.closed:raise MediaProcessingError('worker_stopped')
            args=conversion_arguments(source,wav,seconds)
            if os.name == 'nt':
                from windows_job import spawn
                process=spawn(args,env=worker_environment())
            else:
                process=subprocess.Popen(args,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,env=worker_environment(),start_new_session=True)
            self.process=process
        try:
            try:code=self.wait_bounded(process,self.limits.conversion_seconds)
            except subprocess.TimeoutExpired:
                raise MediaProcessingError('conversion_timeout') from None
            if code:raise MediaProcessingError('invalid_media')
        finally:
            with self.lock:
                self.kill(process)
                if self.process is process:self.process=None

    def transcribe(self, source, *, diarize=False):
        from bounded_asr import transcribe
        try:return transcribe(self, source, diarize=diarize)
        except BaseException:
            import asr_checkpoint
            asr_checkpoint.stages_fail()
            raise


def transcribe_managed(process,source,*,diarize=False):
    if diarize:
        return process.transcribe(source,diarize=True)
    return process.transcribe(source)
