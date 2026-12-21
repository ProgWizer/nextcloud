"""Limits for local media work; input is rejected rather than silently truncated."""
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
from processing_failure import MODERATION_FAILURES

PERMANENT_MEDIA_FAILURES={'size','duration','no_speech','invalid_media'}
MEDIA_FAILURES=PERMANENT_MEDIA_FAILURES|MODERATION_FAILURES|{'space','conversion_timeout','processing_timeout','transcription','memory','worker_stopped','diarization'}


def safe_filename(filename: str) -> str:
    """Turn uploaded names into a bounded basename safe for /tmp and WebDAV."""
    basename = str(filename).replace("\\", "/").rsplit("/", 1)[-1]
    basename = re.sub(r"[\x00-\x1f\x7f]", "_", basename)
    basename = re.sub(r"[^\w.-]+", "_", basename, flags=re.UNICODE).strip("._")
    basename = basename or 'meeting-recording'
    suffix = Path(basename).suffix
    stem = basename[:-len(suffix)] if suffix else basename
    # Leave space for the persisted timestamp in Linux's byte-based name limit.
    stem = stem[:max(1,160-len(suffix))].encode('utf-8')[:max(1,224-len(suffix.encode('utf-8')))].decode('utf-8',errors='ignore')
    return (stem or 'recording') + suffix

class MediaProcessingError(RuntimeError):
    def __init__(self,stage):
        if stage not in MEDIA_FAILURES:stage='transcription'
        self.stage=stage
        super().__init__('Local media processing failed: '+stage)

def positive(name,default):
    value=int(os.getenv(name,str(default)))
    if value<1:raise ValueError(name+' must be positive')
    return value

@dataclass(frozen=True)
class MediaLimits:
    duration_seconds:int
    conversion_seconds:int
    processing_seconds:int
    probe_seconds:int
    reserve_bytes:int
    @classmethod
    def from_env(cls):
        import app_settings
        positive('MAX_MEDIA_DURATION_SECONDS',14400)
        maximum=app_settings.read()['processing']['max_seconds']
        if type(maximum) is not int or maximum<1:raise ValueError('Некорректный предел длительности обработки.')
        return cls(maximum,
                   positive('MEDIA_CONVERSION_TIMEOUT_SECONDS',1800),
                   positive('ASR_TIMEOUT_SECONDS',7200),
                   positive('MEDIA_PROBE_TIMEOUT_SECONDS',15),
                   positive('MEDIA_TMP_RESERVE_MIB',64)*1024**2)
    def decode_limit(self,directory):
        # WAV: 16 kHz, mono, signed 16-bit. Keep a one-second sentinel plus header
        # and reserve so a capped conversion is always rejected before inference.
        free=shutil.disk_usage(directory).free
        seconds=(free-self.reserve_bytes-65536)//32000-1
        if seconds<1:raise MediaProcessingError('space')
        return min(self.duration_seconds,seconds), ('duration' if seconds>=self.duration_seconds else 'space')
