"""Start one temporary, resource-limited local inference server on Linux."""
import argparse
import json
import os
from pathlib import Path
import subprocess
from null_tokens import null_token_ids

ROOT = Path(__file__).resolve().parent
parser = argparse.ArgumentParser()
parser.add_argument("model", choices=["k2", "qwen"])
args = parser.parse_args()
if args.model == "k2":
    model = ROOT / "models/K2-Horizon-4B-Q4_K_M.gguf"
else:
    store = Path("/var/lib/docker/volumes/nextcloud_moderation_models/_data/models")
    manifest = json.loads((store / "manifests/registry.ollama.ai/library/qwen3.5/4b-q4_K_M").read_text())
    layer = next(x for x in manifest["layers"] if x["mediaType"] == "application/vnd.ollama.image.model")
    model = store / "blobs" / layer["digest"].replace(":", "-")
if not model.is_file():
    raise FileNotFoundError(model)
null_config = {"model_path":str(model), "token_ids":null_token_ids(model)}
(ROOT / "active-null-tokens.json").write_text(json.dumps(null_config))
(ROOT / f"null-tokens-{args.model}.json").write_text(json.dumps(null_config))
unit = f"k2-benchmark-{args.model}-20261009"
command = [
    "systemd-run", f"--unit={unit}", "--collect", "--quiet",
    "--property=CPUQuota=250%", "--property=MemoryMax=5G",
    "--property=Nice=10", "--property=RuntimeMaxSec=30min",
    f"--setenv=LD_LIBRARY_PATH={ROOT}/tools/libgomp/usr/lib/x86_64-linux-gnu",
    str(ROOT / "tools/llama-b11503/llama-b11503/llama-server"),
    "-m", str(model), "-c", "8192", "-t", "4", "-tb", "4", "-np", "1",
    "--host", "127.0.0.1", "--port", "18080",
    "--reasoning-budget", "0", "--reasoning-format", "deepseek",
    "--cache-ram", "0", "--ctx-checkpoints", "0", "--offline",
]
print(json.dumps({"unit":unit, "command":command, "model_bytes":model.stat().st_size}), flush=True)
subprocess.run(command, check=True)
(ROOT / f"server-{args.model}.json").write_text(json.dumps({"unit":unit, "command":command, "model_bytes":model.stat().st_size}, indent=2))
