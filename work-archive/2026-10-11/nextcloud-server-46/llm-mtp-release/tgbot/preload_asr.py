"""Fetch public, pinned model weights before starting the bot; no user data."""

import logging
import os
from pathlib import Path

from huggingface_hub import hf_hub_download

from asr_models import MODEL_FILES, PARAKEET_REPO, PARAKEET_REVISION, check_models


def main() -> None:
    root = Path(os.getenv("ASR_MODEL_DIR", "/asr-models"))
    try:
        check_models(root, verify_hashes=True)
    except RuntimeError:
        for name in MODEL_FILES:
            folder, filename = name.split("/", 1)
            repo, revision = (PARAKEET_REPO, PARAKEET_REVISION) if folder == "parakeet" else (
                "istupakov/silero-vad-onnx", "b3e3ee3cce4c11ceb63b1a0b229d916069c1ddf6")
            hf_hub_download(repo, filename, revision=revision, local_dir=root / folder)
        check_models(root, verify_hashes=True)
    logging.info("Parakeet TDT 0.6B v3 int8 and Silero VAD weights verified")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
