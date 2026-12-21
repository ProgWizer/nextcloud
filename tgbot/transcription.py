"""Local GigaAM v3 E2E RNNT int8 inference with bounded VAD chunks."""

import logging
import math
import os
import subprocess
import tempfile
import time
import wave
from dataclasses import dataclass
from pathlib import Path

import onnx_asr
import onnxruntime as ort

from asr_models import MODEL_NAME, check_models
from media_limits import MediaLimits,MediaProcessingError


def _positive_int(name: str, default: int) -> int:
    value = int(os.getenv(name, str(default)))
    if value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


@dataclass(frozen=True)
class TranscriptionSettings:
    model_name: str
    model_dir: Path
    cpu_threads: int
    max_speech_seconds: int
    min_silence_ms: int

    @classmethod
    def from_env(cls):
        model = os.getenv("ASR_MODEL", MODEL_NAME)
        if model != MODEL_NAME:
            raise ValueError(f"ASR_MODEL must be {MODEL_NAME}")
        chunk = _positive_int("ASR_MAX_SPEECH_SECONDS", 25)
        if chunk > 25:
            raise ValueError("ASR_MAX_SPEECH_SECONDS must not exceed 25")
        return cls(model, Path(os.getenv("ASR_MODEL_DIR", "/asr-models")),
                   _positive_int("ASR_CPU_THREADS", 1), chunk,
                   _positive_int("ASR_VAD_MIN_SILENCE_MS", 500))


@dataclass(frozen=True)
class Segment:
    start: float
    end: float
    text: str
    speaker: str = ""


@dataclass(frozen=True)
class TranscriptionInfo:
    duration: float
    # GigaAM v3 recognizes Russian and does not return language confidence.
    language_probability: None = None
    warning: str = ""


def load_transcription_model(settings: TranscriptionSettings):
    check_models(settings.model_dir, verify_hashes=True)
    options = ort.SessionOptions()
    options.intra_op_num_threads = settings.cpu_threads
    options.inter_op_num_threads = 1
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    manager = onnx_asr.loader.Manager(sess_options=options, providers=["CPUExecutionProvider"])
    model = manager.create_asr(settings.model_name, settings.model_dir / "gigaam",
                               quantization="int8", offline=True)
    vad = manager.create_vad("silero", settings.model_dir / "vad", offline=True)
    return model.with_vad(vad, max_speech_duration_s=settings.max_speech_seconds,
                          min_silence_duration_ms=settings.min_silence_ms,
                          speech_pad_ms=200, batch_size=1).with_timestamps()


def transcribe_file(model_instance, source: Path, *, diarize=False):
    settings = TranscriptionSettings.from_env()
    started = time.monotonic()
    limits=MediaLimits.from_env()
    # ffmpeg preserves support for Telegram voice, audio and video formats. Its
    # stderr can include private filenames; errors deliberately omit that output.
    with tempfile.TemporaryDirectory(prefix="gigaam-audio-") as temporary:
        wav = Path(temporary) / "audio.wav"
        limit,reason=limits.decode_limit(Path(temporary))
        try:
            result = subprocess.run([
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
            "-protocol_whitelist", "file,pipe",
            "-threads", "1", "-i", str(source.resolve()), "-map", "0:a:0", "-vn",
            "-threads", "1", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
            "-t", str(limit+1), str(wav),
            ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
                timeout=limits.conversion_seconds)
        except subprocess.TimeoutExpired:
            raise MediaProcessingError('conversion_timeout') from None
        if result.returncode:
            raise RuntimeError("Audio conversion failed")
        with wave.open(str(wav), "rb") as audio:
            duration = audio.getnframes() / audio.getframerate()
        if duration>limit:raise MediaProcessingError(reason)
        segments = []
        previous_start = 0.0
        for item in model_instance.recognize(str(wav)):
            start, end = float(item.start), float(item.end)
            if not (math.isfinite(start) and math.isfinite(end) and
                    0 <= start <= end <= duration + 0.1 and start >= previous_start):
                raise RuntimeError("ASR returned invalid timestamps")
            previous_start = start
            text = item.text.strip()
            if text:
                segments.append(Segment(start, min(end, duration), text))
        if diarize and segments:
            from speaker_diarization import labels_for_segments, run
            try:
                labels = labels_for_segments(segments, run(wav, duration))
            except Exception as exc:
                logging.warning("Diarization unavailable (%s)", type(exc).__name__)
                raise MediaProcessingError('diarization') from None
            segments = [Segment(segment.start, segment.end, segment.text, label)
                        for segment, label in zip(segments, labels)]
    elapsed = time.monotonic() - started
    logging.info("ASR completed: model=%s runtime=onnx-int8 threads=%d chunks=%d "
                 "audio_seconds=%.1f seconds=%.1f real_time_factor=%.3f",
                 settings.model_name, settings.cpu_threads, len(segments), duration,
                 elapsed, elapsed / duration if duration > 0 else 0)
    return segments, TranscriptionInfo(duration)
