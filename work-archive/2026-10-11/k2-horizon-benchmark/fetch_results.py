"""Fetch only benchmark artifacts through verified SSH; never save credentials."""
import getpass
import hashlib
from pathlib import Path
import paramiko

ROOT = Path(__file__).resolve().parent
REMOTE = "/root/k2-horizon-benchmark-20261009"
FILES = [
    "results/qwen.json", "results/k2.json", "results/comparison.json", "results/report.md",
    "results/qwen.schema-probe.json", "results/k2.schema-probe.json",
    "server-qwen.json", "server-k2.json", "asset-manifest-linux.json",
    "resource-qwen.txt", "resource-k2.txt", "machine.json", "health-after.json",
    "null-tokens-k2.json", "null-tokens-qwen.json",
    "results/k2-probe-diagnostics.json", "results/k2-probe-without-bias.json",
    "results/k2-probe-finite-bias.json", "results/k2-templated-diagnostics.json",
    "results/k2-templated-without-all-null-bias.json", "results/k2-native-all-null-bias.json",
    "results/initial-unconstrained/qwen.json", "results/initial-unconstrained/k2.json",
    "bot-source/moderation.py", "bot-source/moderation_policy.md",
]
client = paramiko.SSHClient()
client.load_system_host_keys()
client.set_missing_host_key_policy(paramiko.RejectPolicy())
password = getpass.getpass("SSH password: ")
client.connect("13.140.94.101", username="root", password=password,
               allow_agent=False, look_for_keys=False, timeout=15, banner_timeout=15)
del password
try:
    with client.open_sftp() as sftp:
        for name in FILES:
            local = ROOT / name
            local.parent.mkdir(parents=True, exist_ok=True)
            try:
                sftp.get(REMOTE + "/" + name, str(local))
            except FileNotFoundError:
                print("NOT_YET_AVAILABLE " + name, flush=True)
                continue
            print(f"FETCHED {name} SHA256={hashlib.sha256(local.read_bytes()).hexdigest()}", flush=True)
finally:
    client.close()
