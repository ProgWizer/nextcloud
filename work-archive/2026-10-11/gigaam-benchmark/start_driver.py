"""Start the sequential benchmark in the background."""
import json,os,subprocess
from pathlib import Path
ROOT=Path("/root/gigaam-benchmark-20261010")
out=open(ROOT/"driver.log","w")
p=subprocess.Popen(["python3","-u",str(ROOT/"driver.py")],stdout=out,stderr=subprocess.STDOUT,start_new_session=True)
(ROOT/"driver.pid").write_text(str(p.pid))
print(json.dumps({"driver_pid":p.pid}))

