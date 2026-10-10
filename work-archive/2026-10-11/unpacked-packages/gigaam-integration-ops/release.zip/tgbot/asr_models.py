"""Versioned, verified local model files. No downloads during transcription."""

import hashlib
from pathlib import Path

MODEL_NAME = "gigaam-v3-e2e-rnnt"
GIGAAM_REPO = "istupakov/gigaam-v3-onnx"
GIGAAM_REVISION = "322c3b29492673eb7d0b434bfa9dfb8653e34d02"
# Checksums identify the int8 conversion actually tested, including Silero VAD.
MODEL_FILES = {
    "gigaam/config.json": (135, "0641fcf73f4af791c73f05083e38a658ff5dcbee3534a0c61396c10f4b97f0fe"),
    "gigaam/v3_e2e_rnnt.yaml": (1041, "d23270a1f327e365ebc4554b7ceee69ac12898e21092c18085151516aa58f91b"),
    "gigaam/v3_e2e_rnnt_encoder.int8.onnx": (224570477, "4e0e076a6076cd110277e529b8ac8f32cd5297f7fbebad5341ae8ddb7d00817b"),
    "gigaam/v3_e2e_rnnt_decoder.int8.onnx": (1159170, "89014e134865615b91e037157e46e389b1271e6072460efc010ea08e61e23146"),
    "gigaam/v3_e2e_rnnt_joint.int8.onnx": (687791, "ade116563dbf66e503b0994efab6b5861412743e52bf31c39fc3fffa3783d5d1"),
    "gigaam/v3_e2e_rnnt_vocab.txt": (13354, "39abae20e692998290c574e606f11a9edef2902a1995463fcff63d1490cf22b7"),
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
