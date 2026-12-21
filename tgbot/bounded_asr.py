"""Disk-backed decoding, bounded ASR children, durable encrypted fragment results."""
from array import array
from dataclasses import asdict
import hashlib
import logging
import math
import os
from pathlib import Path
import tempfile
import time
import wave

import asr_checkpoint
from asr_models import GIGAAM_REVISION
from media_limits import MediaProcessingError
from transcription import Segment, TranscriptionInfo

RATE = 16000
REVISION = 'bounded-asr-v1'


def conversion_arguments(source, wav, seconds):
    return ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-y',
            '-protocol_whitelist', 'file,pipe', '-threads', '1',
            '-i', str(source.resolve()), '-map', '0:a:0', '-vn', '-threads', '1',
            '-ac', '1', '-ar', str(RATE), '-c:a', 'pcm_s16le',
            '-t', str(seconds+1), str(wav)]


def chunk_ranges(audio, seconds):
    """Prefer a quiet 300ms boundary within the last eight seconds of a window."""
    frames = audio.getnframes()
    start = 0
    while start < frames:
        end = min(frames, start + seconds*RATE)
        if end < frames:
            scan = max(start, end - 8*RATE)
            audio.setpos(scan)
            samples = array('h', audio.readframes(end-scan))
            if os.sys.byteorder != 'little':
                samples.byteswap()
            step = RATE*3//10
            for offset in range(len(samples)-step, -1, -step):
                block = samples[offset:offset+step]
                if sum(abs(v) for v in block) / len(block) < 120:
                    end = scan+offset+step//2
                    break
        yield start, end
        start = end


def valid_cached(value, duration):
    if not isinstance(value, dict) or not isinstance(value.get('segments'), list):
        return None
    result = []
    previous = 0.
    try:
        for item in value['segments']:
            start, end = float(item['start']), float(item['end'])
            text = item['text']
            if not (math.isfinite(start) and math.isfinite(end)
                    and previous <= start <= end <= duration+.1 and isinstance(text, str)):
                return None
            previous = start
            result.append(Segment(start, min(end, duration), text))
    except (KeyError, TypeError, ValueError):
        return None
    return result


def transcribe(controller, source, *, diarize=False):
    started = time.monotonic()
    wall_started=time.time()
    asr_checkpoint.stage_begin('recognition',reset=True)
    asr_checkpoint.progress(stage='preparing',started=wall_started,stage_started=wall_started,updated=wall_started,total=0,done=0,fresh_audio=0,fresh_seconds=0,fresh_count=0,asr_seconds=None)
    deadline = started + controller.limits.processing_seconds
    seconds = int(os.getenv('ASR_CHUNK_SECONDS', '60'))
    if not 15 <= seconds <= 120:
        raise ValueError('ASR_CHUNK_SECONDS must be between 15 and 120')
    with tempfile.TemporaryDirectory(prefix='bounded-asr-') as folder:
        root = Path(folder)
        wav = root/'audio.wav'
        limit, reason = controller.limits.decode_limit(root)
        controller.convert(source, wav, limit)
        with wave.open(str(wav), 'rb') as audio:
            duration = audio.getnframes()/RATE
            if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, RATE):
                raise MediaProcessingError('invalid_media')
            if duration > limit:
                raise MediaProcessingError(reason)
            digest = hashlib.sha256()
            while block := audio.readframes(RATE*10):
                digest.update(block)
            source_digest = digest.hexdigest()
            ranges = list(chunk_ranges(audio, seconds))
            completed = 0
            done_audio=fresh_audio=fresh_seconds=0.
            fresh_count=0
            asr_checkpoint.progress(stage='recognition',total=duration,stage_started=time.time(),updated=time.time())

            def infer(start, end):
                nonlocal completed,done_audio,fresh_audio,fresh_seconds,fresh_count
                if controller.closed:
                    raise MediaProcessingError('worker_stopped')
                remaining = deadline-time.monotonic()
                if remaining <= 0:
                    raise MediaProcessingError('processing_timeout')
                key = asr_checkpoint.key({
                    'pipeline': REVISION, 'source': source_digest,
                    'start': start, 'end': end, 'model_revision': GIGAAM_REVISION,
                    'settings': {k: str(v) for k,v in asdict(controller.settings).items()},
                })
                length = (end-start)/RATE
                cached = asr_checkpoint.load(key)
                if isinstance(cached, dict) and cached.get('split') is True:
                    middle = (start+end)//2
                    return infer(start,middle)+infer(middle,end)
                segments = valid_cached(cached, length)
                if segments is None:
                    chunk = root/'chunk.wav'
                    audio.setpos(start)
                    with wave.open(str(chunk), 'wb') as part:
                        part.setnchannels(1);part.setsampwidth(2);part.setframerate(RATE)
                        part.writeframes(audio.readframes(end-start))
                    chunk_started=time.monotonic()
                    try:
                        segments, _ = controller._transcribe_single(
                            chunk, timeout=min(300,remaining))
                    except MediaProcessingError as error:
                        # Only one smaller request tree; completed siblings remain durable.
                        if error.stage not in {'memory','processing_timeout'} or end-start <= 15*RATE:
                            raise
                        asr_checkpoint.save(key, {'split': True})
                        logging.warning('ASR fragment subdivided: seconds=%.1f cause=%s',length,error.stage)
                        middle = (start+end)//2
                        return infer(start,middle)+infer(middle,end)
                    fresh_seconds+=time.monotonic()-chunk_started
                    fresh_audio+=length
                    fresh_count+=1
                    asr_checkpoint.save(key, {'segments': [asdict(s) for s in segments]})
                else:
                    logging.info('ASR fragment restored from checkpoint: seconds=%.1f',length)
                completed += 1
                done_audio+=length
                asr_checkpoint.progress(done=done_audio,fresh_audio=fresh_audio,fresh_seconds=fresh_seconds,fresh_count=fresh_count,updated=time.time())
                logging.info('ASR fragment complete: completed=%d seconds=%.1f',completed,length)
                return [Segment(s.start+start/RATE,s.end+start/RATE,s.text) for s in segments]

            segments = []
            for start,end in ranges:
                segments.extend(infer(start,end))

        asr_checkpoint.stage_end('recognition')
        asr_seconds=time.monotonic()-started
        asr_checkpoint.progress(asr_seconds=asr_seconds,updated=time.time())
        warning = ''
        if diarize and segments:
            asr_checkpoint.stage_begin('diarization')
            asr_checkpoint.progress(stage='diarization',stage_started=time.time(),updated=time.time())
            try:
                from speaker_diarization import processing_budget
                # Diarization is a separate stage, not whatever remains of ASR's clock.
                budget = processing_budget(duration, controller.limits.processing_seconds)
                logging.info('Diarization started: audio_seconds=%.1f budget_seconds=%d', duration, budget)
                labelled, _ = controller._transcribe_single(
                    wav, labels=[asdict(s) for s in segments], timeout=budget)
                if len(labelled) != len(segments) or any(
                    (a.start,a.end,a.text) != (b.start,b.end,b.text)
                    for a,b in zip(segments,labelled,strict=True)):
                    raise MediaProcessingError('diarization')
                segments = labelled
                asr_checkpoint.stage_end('diarization')
            except MediaProcessingError as error:
                asr_checkpoint.stage_end('diarization','timeout' if error.stage=='processing_timeout' else 'error')
                logging.warning('Diarization did not complete: cause=%s; ASR text retained',error.stage)
                explanations = {
                    'memory': 'достигнут безопасный предел памяти',
                    'processing_timeout': 'превышено время обработки',
                }
                warning = ('Разделение по голосам не завершено: '
                           +explanations.get(error.stage,'ошибка сервиса разделения голосов')
                           +'. Текст распознан; говорящие не определены.')
                segments = [Segment(s.start,s.end,s.text,'Спикер не определён') for s in segments]
        logging.info('Bounded ASR complete: audio_seconds=%.1f fragments=%d seconds=%.1f',
                     duration,completed,time.monotonic()-started)
        asr_checkpoint.progress(stage='done',updated=time.time())
        return segments, TranscriptionInfo(duration,warning=warning)
