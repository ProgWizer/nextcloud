"""Wait for the baseline to finish, release it, then launch K2 and its driver."""
from pathlib import Path
import argparse
import json
import subprocess
import time
import urllib.request

ROOT = Path(__file__).resolve().parent
parser = argparse.ArgumentParser()
parser.add_argument("--from-model", choices=["qwen", "k2"], default="qwen")
parser.add_argument("--to-model", choices=["qwen", "k2"], default="k2")
args = parser.parse_args()
source, target = args.from_model, args.to_model
if source == target:
    raise ValueError("Choose different source and target models")
QWEN_DRIVER = f"k2bench-{source}-driver-20261009"
K2_DRIVER = f"k2bench-{target}-driver-20261009"
unit = f"k2-benchmark-{source}-20261009.service"

def output(args):
    return subprocess.check_output(args, text=True).strip()

print("WAITING_FOR_" + source.upper(), flush=True)
deadline = time.monotonic() + 2400
while output(["docker", "inspect", QWEN_DRIVER, "--format", "{{.State.Status}}"] ) == "running":
    if time.monotonic() >= deadline:
        raise TimeoutError("Baseline driver did not finish")
    time.sleep(2)
report = json.loads((ROOT / f"results/{source}.json").read_text())
if len(report["cases"]) != 10 or not report.get("schema_enforcement_verified"):
    raise RuntimeError("Baseline has incomplete cases")
print(source.upper() + "_FINISHED " + json.dumps(report["summary"]), flush=True)
(ROOT / f"resource-{source}.txt").write_text(output(["systemctl", "show", unit, "-p", "MemoryPeak", "-p", "MemoryCurrent", "-p", "CPUQuotaPerSecUSec", "-p", "CPUUsageNSec", "-p", "MemoryMax"]))
(ROOT / f"{source}-run.log").write_text(output(["docker", "logs", QWEN_DRIVER]))
image = output(["docker", "inspect", QWEN_DRIVER, "--format", "{{.Image}}"])
machine_path = ROOT / "machine.json"
machine = json.loads(machine_path.read_text())
machine["runner_image"] = image
machine_path.write_text(json.dumps(machine, indent=2))
subprocess.run(["systemctl", "stop", unit], check=True)
print(source.upper() + "_RELEASED", flush=True)
subprocess.run(["python3", str(ROOT / "start_server.py"), target], check=True)
deadline = time.monotonic() + 90
while True:
    try:
        with urllib.request.urlopen("http://127.0.0.1:18080/health", timeout=3) as response:
            ready = json.loads(response.read())["status"] == "ok"
        if ready:
            break
    except Exception:
        pass
    if time.monotonic() >= deadline:
        raise TimeoutError("K2 server failed readiness check")
    time.sleep(2)
print(target.upper() + "_READY", flush=True)
command = [
    "docker", "run", "-d", "--name", K2_DRIVER, "--network", "host",
    "--memory", "512m", "--cpus", "0.5", "--entrypoint", "python",
    "-v", f"{ROOT}:/bench",
    "-v", f"{ROOT}/bot-source:/bot:ro",
    image, "-u", "/bench/benchmark.py", "--bot-dir", "/bot",
    "--model", "K2-Horizon-3.7B-Q4_K_M" if target == "k2" else "Qwen3.5-4B-Q4_K_M", "--out", f"/bench/results/{target}.json",
]
subprocess.run(command, check=True)
print(target.upper() + "_DRIVER_STARTED", flush=True)
