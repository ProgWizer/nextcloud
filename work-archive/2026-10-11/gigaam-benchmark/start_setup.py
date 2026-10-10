"""Launch setup in a dedicated container with bounded resources."""
import json,subprocess
from pathlib import Path
ROOT=Path("/root/gigaam-benchmark-20261010")
c=json.loads((ROOT/"configuration.json").read_text())
name="gigaam-setup-20261010"
args=["docker","run","-d","--name",name,"--cpus","1","--memory","4g","--pids-limit","256",
 "--cap-drop","ALL","--security-opt","no-new-privileges:true",
 "--mount","type=bind,source="+str(ROOT)+",target=/bench",
 "--mount","type=bind,source="+c["previous_venv"]+",target=/runtime,readonly",
 "--env","HF_HUB_DISABLE_XET=1","--env","OMP_NUM_THREADS=1","--env","OPENBLAS_NUM_THREADS=1",
 "--entrypoint","/runtime/bin/python",c["image"],"-u","/bench/download.py"]
print(subprocess.check_output(args,text=True).strip())

