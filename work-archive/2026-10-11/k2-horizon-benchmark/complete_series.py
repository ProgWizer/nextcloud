"""Finish the two isolated series and release only resources owned by this test."""
import json
from pathlib import Path
import subprocess
import time

ROOT = Path(__file__).resolve().parent
def run(command, check=True):
    return subprocess.run(command, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=check).stdout.strip()

try:
    print(run(["python3",str(ROOT/"rotate_to_k2.py"),"--from-model","k2","--to-model","qwen"]),flush=True)
    deadline = time.monotonic()+2400
    driver = "k2bench-qwen-driver-20261009"
    while run(["docker","inspect",driver,"--format","{{.State.Status}}"])=="running":
        if time.monotonic()>deadline:
            raise TimeoutError("Qwen series did not finish")
        time.sleep(5)
    if run(["docker","inspect",driver,"--format","{{.State.ExitCode}}"])!="0":
        raise RuntimeError("Qwen driver failed")
    print(run(["python3",str(ROOT/"summarize.py")]),flush=True)
    print("SERIES_COMPLETE",flush=True)
finally:
    for model in ["k2","qwen"]:
        unit = f"k2-benchmark-{model}-20261009.service"
        if run(["systemctl","is-active",unit],False)=="active":
            (ROOT/f"resource-{model}.txt").write_text(run(["systemctl","show",unit,"-p","MemoryPeak","-p","MemoryCurrent","-p","CPUQuotaPerSecUSec","-p","CPUUsageNSec","-p","MemoryMax"],False))
            run(["systemctl","stop",unit],False)
        (ROOT/f"server-{model}-run.log").write_text(run(["journalctl","-u",unit,"--no-pager","-n","300"],False))
    for name in ["k2bench-k2-driver-20261009","k2bench-qwen-driver-20261009","k2bench-k2-pilot-20261010"]:
        state = run(["docker","inspect",name,"--format","{{.State.Status}}"],False)
        if state in {"running","created","restarting"}:
            run(["docker","stop",name],False)
        if state in {"running","created","restarting","exited","dead"}:
            (ROOT/(name+".log")).write_text(run(["docker","logs",name],False))
            run(["docker","rm",name],False)
    statuses = run(["docker","ps","--format","{{json .}}"])
    occ = run(["docker","exec","-u","www-data","nextcloud-app","php","occ","status","--output=json"],False)
    health = {"created_utc":time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime()),"containers":[json.loads(x) for x in statuses.splitlines()],"nextcloud_occ":occ,"production_git_after":run(["git","-C","/root/nextcloud","status","--porcelain=v1"],False),"benchmark_units_stopped":True}
    (ROOT/"health-after.json").write_text(json.dumps(health,ensure_ascii=False,indent=2))
    print("TEST_RESOURCES_RELEASED",flush=True)
