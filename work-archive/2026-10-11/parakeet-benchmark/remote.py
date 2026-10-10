"""Use the existing verified SSH worker without printing or saving credentials."""
import argparse,json,re,shlex,subprocess,sys
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
p=argparse.ArgumentParser()
p.add_argument('operation',choices=['run','upload','download'])
p.add_argument('--script')
p.add_argument('--command')
p.add_argument('--local')
p.add_argument('--remote')
p.add_argument('--upload-dir')
p.add_argument('--download-dir')
p.add_argument('--timeout',type=int,default=60)
args=p.parse_args()
if args.operation=='run':
    command=args.command or ('python3 -c '+shlex.quote(Path(args.script).read_text(encoding='utf-8')))
    request={'op':'run','command':command,'timeout':args.timeout}
else:
    request={'op':args.operation,'local':str(Path(args.local).resolve()),'remote':args.remote}
operations=[]
if args.upload_dir:
    operations=[{'op':'upload','local':str(f.resolve()),'remote':args.remote.rstrip('/')+'/'+f.name}
                for f in sorted(Path(args.upload_dir).glob('*.py'))]
operations.append(request)
if args.download_dir:
    output=Path(args.download_dir)
    output.mkdir(parents=True,exist_ok=True)
    for name in ['results/report.txt','results/summary.json','results/parakeet.json','results/whisper.json',
                 'model-manifest.json','results/resources-parakeet.json','results/resources-whisper.json','results/verification.json']:
        operations.append({'op':'download','remote':args.remote.rstrip('/')+'/'+name,
                           'local':str((output/Path(name).name).resolve())})
operations.append({'op':'close'})
requests=''.join(json.dumps(item)+'\n' for item in operations)
proc=subprocess.run([sys.executable,'-u',str(ROOT/'telegram-redesign-ops/worker.py')],
    input=requests,capture_output=True,text=True,encoding='utf-8',timeout=args.timeout+25)
print(proc.stdout,end='')
if proc.stderr: print(proc.stderr,end='',file=sys.stderr)
if proc.returncode: raise SystemExit(proc.returncode)
if 'WORKER_ERROR' in proc.stdout or any(code!='0' for code in re.findall(r'REMOTE_EXIT=(\d+)',proc.stdout)):
    raise SystemExit(1)

