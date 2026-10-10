"""Fast local transcription with one bounded batch at a time."""

import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path

from faster_whisper import BatchedInferencePipeline, WhisperModel


def _positive_int(name: str, default: int) -> int:
    value = int(os.getenv(name, str(default)))
    if value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


@dataclass(frozen=True)
class TranscriptionSettings:
    model_name: str
    cpu_threads: int
    beam_size: int
    batch_size: int
    min_silence_ms: int

    @classmethod
    def from_env(cls):
        return cls(
            model_name=os.getenv("WHISPER_MODEL", "turbo"),
            cpu_threads=_positive_int("WHISPER_CPU_THREADS", 4),
            beam_size=_positive_int("WHISPER_BEAM_SIZE", 1),
            batch_size=_positive_int("WHISPER_BATCH_SIZE", 4),
            min_silence_ms=_positive_int("WHISPER_VAD_MIN_SILENCE_MS", 500),
        )


def transcribe_file(model_instance: WhisperModel, source: Path):
    settings = TranscriptionSettings.from_env()
    options = dict(
        language="ru",
        beam_size=settings.beam_size,
        best_of=1,
        temperature=0.0,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": settings.min_silence_ms},
        condition_on_previous_text=False,
        without_timestamps=False,
    )
    started = time.monotonic()
    if settings.batch_size > 1:
        pipeline = BatchedInferencePipeline(model=model_instance)
        segments, info = pipeline.transcribe(
            str(source), batch_size=settings.batch_size, **options
        )
    else:
        # A low-memory fallback using the same Russian decoding settings.
        segments, info = model_instance.transcribe(str(source), **options)
    segments = list(segments)  # faster-whisper runs inference lazily.
    elapsed = time.monotonic() - started
    duration = info.duration
    logging.info(
        "Whisper completed: model=%s batch=%d beam=%d audio_seconds=%.1f "
        "seconds=%.1f real_time_factor=%.3f",
        settings.model_name, settings.batch_size, settings.beam_size,
        duration, elapsed, elapsed / duration if duration > 0 else 0,
    )
    return segments, info
