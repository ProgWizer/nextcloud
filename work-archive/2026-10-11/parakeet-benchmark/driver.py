"""Sequential, network-disabled ASR benchmark using identical CPU and RAM limits."""
import datetime,json,subprocess,time,os
from pathlib import Path
ROOT=Path('/root/parakeet-benchmark-20261010')
config=json.loads((ROOT/'configuration.json').read_text())
def status(value):
    value['utc']=datetime.datetime.now(datetime.timezone.utc).isoformat()
    (ROOT/'driver-status.json').write_text(json.dumps(value,indent=2))
    print(json.dumps(value),flush=True)
status({'stage':'starting'})
for model,runs in [('parakeet',2),('whisper',1)]:
    name='parakeet-bench-'+model+'-20261010'
    args=['docker','run','-d','--name',name,'--network','none','--cpus','1','--memory','4g',
        '--pids-limit','256','--cap-drop','ALL','--security-opt','no-new-privileges:true',
        '--mount','type=bind,source='+str(ROOT)+',target=/bench',
        '--mount','type=volume,source=tgbot_whisper_models,target=/models,readonly',
        '--env','HF_HOME=/bench/cache','--env','HF_HUB_CACHE=/models/huggingface/hub',
        '--env','HF_HUB_OFFLINE=1','--env','OMP_NUM_THREADS=1','--env','OPENBLAS_NUM_THREADS=1',
        '--env','MKL_NUM_THREADS=1','--env','PYTHONUNBUFFERED=1','--entrypoint','/bench/venv/bin/python',
        config['bot_image'],'/bench/asr_worker.py','--model',model,'--runs',str(runs)]
    status({'stage':'running','model':model,'container':name})
    subprocess.run(args,check=True,capture_output=True)
    begun=time.monotonic()
    monitor=[]
    while True:
        state=json.loads(subprocess.check_output(['docker','inspect','--format','{{json .State}}',name],text=True))
        if not state['Running']: break
        monitor.append({'utc':datetime.datetime.now(datetime.timezone.utc).isoformat(),'host_load':os.getloadavg()})
        (ROOT/'results'/('resources-'+model+'.json')).write_text(json.dumps(monitor,indent=2))
        if time.monotonic()-begun>1800:
            subprocess.run(['docker','stop','--time','10',name],check=True,capture_output=True)
            raise RuntimeError('ASR benchmark exceeded 30-minute run limit')
        time.sleep(10)
    logs=subprocess.run(['docker','logs',name],capture_output=True,text=True)
    (ROOT/'results'/('runtime-'+model+'.log')).write_text(logs.stdout+logs.stderr)
    if state['ExitCode']!=0:
        status({'stage':'failed','model':model,'exit_code':state['ExitCode'],'oom_killed':state.get('OOMKilled')})
        raise SystemExit(1)
status({'stage':'completed'})

