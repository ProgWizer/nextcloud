"""Versioned, verified local model files. No downloads during transcription."""

import hashlib
from pathlib import Path

PARAKEET_REPO = "istupakov/parakeet-tdt-0.6b-v3-onnx"
PARAKEET_REVISION = "8f23f0c03c8761650bdb5b40aaf3e40d2c15f1ce"
# Checksums identify the int8 conversion actually tested, including Silero VAD.
MODEL_FILES = {
    "parakeet/config.json": (97, "666903c76b9798caf2c210afd4f6cd60b08a8dbf9800ec8d7a3bc0d2148ac466"),
    "parakeet/decoder_joint-model.int8.onnx": (18202004, "eea7483ee3d1a30375daedc8ed83e3960c91b098812127a0d99d1c8977667a70"),
    "parakeet/encoder-model.int8.onnx": (652183999, "6139d2fa7e1b086097b277c7149725edbab89cc7c7ae64b23c741be4055aff09"),
    "parakeet/vocab.txt": (93939, "d58544679ea4bc6ac563d1f545eb7d474bd6cfa467f0a6e2c1dc1c7d37e3c35d"),
    "vad/config.json": (30, "1094039d370c82889582ba739a3d1caac5754c8b3a17a66a534200c9f72086e2"),
    "vad/silero_vad.onnx": (2327524, "1a153a22f4509e292a94e67d6f9b85e8deb25b4988682b7e174c65279d8788e3"),
}


def check_models(root: Path, *, verify_hashes: bool = False) -> None:
    for name, (size, digest) in MODEL_FILES.items():
        path = root / name
        if not path.is_file() or path.stat().st_size != size:
            raise RuntimeError("ASR model files missing; run python preload_asr.py")
        if verify_hashes:
            with path.open("rb") as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
            if actual != digest:
                raise RuntimeError("ASR model checksum mismatch")
