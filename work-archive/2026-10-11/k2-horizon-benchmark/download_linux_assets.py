"""Pinned Linux CPU runtime and official K2 weights for an isolated benchmark."""
from pathlib import Path
import hashlib
import json
import socket
import tarfile
import time
import urllib.request

ROOT = Path(__file__).resolve().parent
# This host has working IPv4 but stalled IPv6 routes to the weight CDN.
original_getaddrinfo = socket.getaddrinfo
def ipv4_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    return original_getaddrinfo(host, port, socket.AF_INET if family == socket.AF_UNSPEC else family, type, proto, flags)
socket.getaddrinfo = ipv4_getaddrinfo
ASSETS = [
    {"url":"https://github.com/ggml-org/llama.cpp/releases/download/b11503/llama-b11503-bin-ubuntu-x64.tar.gz",
     "path":"tools/llama-b11503-bin-ubuntu-x64.tar.gz", "size":17788305,
     "sha256":"9a9164c3aa0c2a6202adbd53bc7acf4d48e69ad99f92e360c8b9ba32fd6850d2"},
    {"url":"https://huggingface.co/IFM/K2-Horizon-3.7B-GGUF/resolve/1751cb49e31823f4401fc1d195db8a2c61a79783/K2-Horizon-4B-Q4_K_M.gguf?download=true",
     "path":"models/K2-Horizon-4B-Q4_K_M.gguf", "size":3156598144,
     "sha256":"07773aed93890d4f5d08b421430000d5c8d73cefc74fbdc32e67d820f23207b2"},
]

def digest(path):
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(8*1024*1024), b""):
            sha.update(block)
    return sha.hexdigest()

for asset in ASSETS:
    target = ROOT / asset["path"]
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        partial = target.with_suffix(target.suffix + ".part")
        offset = partial.stat().st_size if partial.exists() else 0
        headers = {"User-Agent":"Codex-K2-local-benchmark"}
        if offset:
            headers["Range"] = f"bytes={offset}-"
        print("DOWNLOADING " + target.name, flush=True)
        with urllib.request.urlopen(urllib.request.Request(asset["url"], headers=headers), timeout=60) as response:
            if response.status != 206:
                offset = 0
            total, last = offset, time.monotonic()
            with partial.open("ab" if offset else "wb") as out:
                for block in iter(lambda: response.read(1024*1024), b""):
                    out.write(block)
                    total += len(block)
                    if time.monotonic() - last >= 10:
                        print(f"PROGRESS {target.name} {100*total/asset['size']:.1f}%", flush=True)
                        last = time.monotonic()
        if partial.stat().st_size != asset["size"] or digest(partial) != asset["sha256"]:
            raise RuntimeError("SHA-256 verification failed: " + target.name)
        partial.rename(target)
    if target.stat().st_size != asset["size"] or digest(target) != asset["sha256"]:
        raise RuntimeError("SHA-256 verification failed: " + target.name)
    print("VERIFIED " + target.name, flush=True)
    if target.name.endswith(".tar.gz"):
        destination = ROOT / "tools" / "llama-b11503"
        destination.mkdir(parents=True, exist_ok=True)
        with tarfile.open(target) as archive:
            archive.extractall(destination, filter="data")

(ROOT / "asset-manifest-linux.json").write_text(json.dumps(ASSETS, indent=2), encoding="utf-8")
print("ASSETS_READY", flush=True)
