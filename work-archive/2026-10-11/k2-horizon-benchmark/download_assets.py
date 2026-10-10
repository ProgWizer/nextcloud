"""Download pinned public inference assets and verify publisher SHA-256 hashes."""
from pathlib import Path
import hashlib
import json
import time
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parent
ASSETS = [
    {
        "url": "https://github.com/ggml-org/llama.cpp/releases/download/b11503/llama-b11503-bin-win-cpu-x64.zip",
        "path": "tools/llama-b11503-bin-win-cpu-x64.zip",
        "sha256": "1f96923cab15cbcf07d3c1f8c59e75c24a14b703ff1d3da14ff866fddd97d775",
        "size": 19483533,
    },
    {
        "url": "https://huggingface.co/IFM/K2-Horizon-3.7B-GGUF/resolve/1751cb49e31823f4401fc1d195db8a2c61a79783/K2-Horizon-4B-Q4_K_M.gguf?download=true",
        "path": "models/K2-Horizon-4B-Q4_K_M.gguf",
        "sha256": "07773aed93890d4f5d08b421430000d5c8d73cefc74fbdc32e67d820f23207b2",
        "size": 3156598144,
    },
]


def digest(path):
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()


for asset in ASSETS:
    target = ROOT / asset["path"]
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if target.stat().st_size != asset["size"] or digest(target) != asset["sha256"]:
            raise RuntimeError(f"Existing asset failed verification: {target.name}")
        print(f"Verified cached asset: {target.name}", flush=True)
    else:
        partial = target.with_suffix(target.suffix + ".part")
        offset = partial.stat().st_size if partial.exists() else 0
        headers = {"User-Agent": "Codex-K2-local-benchmark"}
        if offset:
            headers["Range"] = f"bytes={offset}-"
        request = urllib.request.Request(asset["url"], headers=headers)
        print(f"Downloading {target.name} ({asset['size'] / 1e9:.2f} GB)", flush=True)
        with urllib.request.urlopen(request, timeout=60) as response:
            if response.status != 206:
                offset = 0
            last = time.monotonic()
            downloaded = offset
            with partial.open("ab" if offset else "wb") as out:
                for block in iter(lambda: response.read(1024 * 1024), b""):
                    out.write(block)
                    downloaded += len(block)
                    if time.monotonic() - last >= 10:
                        print(f"{target.name}: {100 * downloaded / asset['size']:.1f}%", flush=True)
                        last = time.monotonic()
        if partial.stat().st_size != asset["size"] or digest(partial) != asset["sha256"]:
            raise RuntimeError(f"Downloaded asset failed verification: {target.name}")
        partial.rename(target)
        print(f"SHA-256 verified: {target.name}", flush=True)
    if target.suffix == ".zip":
        destination = (ROOT / "tools" / "llama-b11503").resolve()
        with zipfile.ZipFile(target) as archive:
            for entry in archive.infolist():
                resolved = (destination / entry.filename).resolve()
                if not resolved.is_relative_to(destination):
                    raise RuntimeError("Archive path escapes destination")
            archive.extractall(destination)

(ROOT / "asset-manifest.json").write_text(json.dumps(ASSETS, indent=2), encoding="utf-8")
print("All assets ready", flush=True)
