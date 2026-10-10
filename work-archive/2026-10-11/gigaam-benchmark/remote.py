"""Run read-only commands and isolated benchmark setup using the existing SSH worker."""
import argparse,json,subprocess,sys
from pathlib import Path
p=argparse.ArgumentParser()
p.add_argument("--command")
p.add_argument("--script")
p.add_argument("--upload",nargs=2)
p.add_argument("--download",nargs=2)
p.add_argument("--timeout",type=int,default=60)
args=p.parse_args()
root=Path(__file__).resolve().parents[1]
if args.script:
 code=Path(args.script).read_text(encoding="utf-8")
 request={"op":"run","command":"python3 -c '"+code.replace("'","'\\''")+"'","timeout":args.timeout}
elif args.command:request={"op":"run","command":args.command,"timeout":args.timeout}
elif args.upload:request={"op":"upload","local":str(Path(args.upload[0]).resolve()),"remote":args.upload[1]}
elif args.download:request={"op":"download","remote":args.download[0],"local":str(Path(args.download[1]).resolve())}
else:raise SystemExit("Provide a command, script or transfer")
data=json.dumps(request)+"\n"+json.dumps({"op":"close"})+"\n"
proc=subprocess.run([sys.executable,"-u",str(root/"telegram-redesign-ops/worker.py")],input=data,capture_output=True,text=True,encoding="utf-8",timeout=args.timeout+35)
print(proc.stdout,end="")
if proc.stderr:print(proc.stderr,file=sys.stderr,end="")
if proc.returncode or "WORKER_ERROR" in proc.stdout or ("REMOTE_EXIT=" in proc.stdout and "REMOTE_EXIT=0" not in proc.stdout):
 raise SystemExit(1)

