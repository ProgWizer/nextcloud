"""Sequential network-disabled ASR tests with fixed limits and private recordings."""
import datetime,json,os,subprocess,time,traceback
from pathlib import Path
ROOT=Path("/root/gigaam-benchmark-20261010")
c=json.loads((ROOT/"configuration.json").read_text())
def status(stage,**extra):
 data={"stage":stage,"utc":datetime.datetime.now(datetime.timezone.utc).isoformat(),**extra}
 (ROOT/"driver-status.json").write_text(json.dumps(data,indent=2))
 print(json.dumps(data),flush=True)
def execute(name,script,args=None,whisper=False):
 command=["docker","run","-d","--name",name,"--network","none","--cpus","1","--cpu-shares","128","--memory","4g","--pids-limit","256",
  "--cap-drop","ALL","--security-opt","no-new-privileges:true",
  "--mount","type=bind,source="+str(ROOT)+",target=/bench",
  "--mount","type=bind,source="+c["previous_venv"]+",target=/runtime,readonly",
  "--mount","type=bind,source="+c["previous_root"]+",target=/previous,readonly",
  "--mount","type=bind,source="+c["previous_root"]+"/input.wav,target=/input/recording.wav,readonly",
  "--env","HF_HUB_OFFLINE=1","--env","HF_HUB_DISABLE_XET=1","--env","OMP_NUM_THREADS=1","--env","OPENBLAS_NUM_THREADS=1","--env","MKL_NUM_THREADS=1",
  "--entrypoint","python" if whisper else "/runtime/bin/python"]
 if whisper:
  command += ["--mount","type=volume,source=tgbot_whisper_models,target=/models,readonly",
              "--env","HF_HUB_CACHE=/models/huggingface/hub"]
 command += ["nextcloud-telegram-redesign:candidate" if whisper else c["image"],"-u","/bench/"+script]
 command+=args or []
 subprocess.run(command,check=True,capture_output=True)
 samples=[];started=time.monotonic()
 while True:
  state=json.loads(subprocess.check_output(["docker","inspect","--format","{{json .State}}",name],text=True))
  if not state["Running"]:break
  samples.append({"utc":datetime.datetime.now(datetime.timezone.utc).isoformat(),"host_load":os.getloadavg()})
  (ROOT/"results"/("resources-"+name+".json")).write_text(json.dumps(samples,indent=2))
  if time.monotonic()-started>1200:
   subprocess.run(["docker","stop","--time","10",name],capture_output=True)
   raise RuntimeError("Benchmark exceeded twenty-minute limit")
  time.sleep(8)
 logs=subprocess.run(["docker","logs",name],capture_output=True,text=True)
 (ROOT/"results"/("runtime-"+name+".log")).write_text(logs.stdout+logs.stderr)
 if state["ExitCode"]:
  status("failed",container=name,exit_code=state["ExitCode"],oom_killed=state.get("OOMKilled"))
  raise RuntimeError("Benchmark process failed; inspect its isolated runtime log")
 # Remove only this task's stopped container; data remains in its benchmark directory.
 subprocess.run(["docker","rm",name],capture_output=True,check=True)
try:
 status("generating_synthetic")
 execute("gigaam-tts-20261010","synthetic.py")
 for model,runs in [("gigaam-int8",2),("gigaam-fp32",1),("parakeet",1)]:
  status("running",model=model)
  execute("gigaam-bench-"+model+"-20261010","worker.py",["--model",model,"--runs",str(runs)])
 status("running",model="whisper-synthetic")
 execute("gigaam-whisper-synthetic-20261010","whisper_synthetic.py",whisper=True)
 status("completed")
except Exception as exc:
 status("failed",error=type(exc).__name__,detail=str(exc))
 raise

