"""ASR comparison worker. Recognized meeting text is written only to private server files."""
import argparse,datetime,hashlib,json,logging,os,resource,time,wave
from pathlib import Path
logging.basicConfig(level=logging.WARNING)
p=argparse.ArgumentParser()
p.add_argument('--model',choices=['parakeet','whisper'],required=True)
p.add_argument('--runs',type=int,default=1)
args=p.parse_args()
ROOT=Path('/bench')
MODEL=args.model
def stamp(): return datetime.datetime.now(datetime.timezone.utc).isoformat()
def progress(stage,**extra):
    value={'model':MODEL,'stage':stage,'utc':stamp(),**extra}
    target=ROOT/'results'/('progress-'+MODEL+'.json')
    target.write_text(json.dumps(value))
    print(json.dumps(value),flush=True)
def save(name,value,private=False):
    target=ROOT/('private' if private else 'results')/name
    target.write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding='utf-8')
    os.chmod(target,0o600)
with wave.open(str(ROOT/'input.wav')) as audio:
    duration=audio.getnframes()/audio.getframerate()
    assert audio.getframerate()==16000 and audio.getnchannels()==1
    first=audio.readframes(16000*3)
import numpy as np
warm_wave=np.frombuffer(first,dtype=np.int16).astype(np.float32)/32768.0
progress('loading')
started=time.monotonic()
if MODEL=='parakeet':
    import onnx_asr,onnxruntime as ort
    opts=ort.SessionOptions()
    opts.intra_op_num_threads=1
    opts.inter_op_num_threads=1
    opts.add_session_config_entry('session.intra_op.allow_spinning','0')
    base=onnx_asr.load_model('nemo-parakeet-tdt-0.6b-v3',ROOT/'models/parakeet',quantization='int8',
        sess_options=opts,providers=['CPUExecutionProvider'])
    vad=onnx_asr.load_vad('silero',ROOT/'models/vad',sess_options=opts,providers=['CPUExecutionProvider'])
    recognizer=base.with_vad(vad,max_speech_duration_s=25,min_silence_duration_ms=500,speech_pad_ms=200,batch_size=1).with_timestamps()
    def recognize(audio,report=False):
        segments=[]
        for result in recognizer.recognize(audio):
            row={'start':float(result.start),'end':float(result.end),'text':result.text,
                 'tokens':result.tokens,'token_times':[float(x) for x in (result.timestamps or [])]}
            segments.append(row)
            if report:
                progress('recognizing',completed_segments=len(segments),audio_end=round(row['end'],2))
        return segments
    settings={'model':'parakeet-tdt-0.6b-v3','runtime':'onnx-asr','precision':'int8','threads':1,'batch_size':1,
              'vad':'Silero','vad_max_seconds':25,'vad_min_silence_ms':500,'vad_pad_ms':200,'timestamps':'token and segment','language':'automatic, Russian supported'}
else:
    from faster_whisper import WhisperModel,BatchedInferencePipeline
    base=WhisperModel('turbo',device='cpu',compute_type='int8',cpu_threads=1,num_workers=1,
        download_root='/models',local_files_only=True)
    pipeline=BatchedInferencePipeline(model=base)
    def recognize(audio,report=False):
        segments,info=pipeline.transcribe(audio,language='ru',beam_size=1,best_of=1,temperature=0.0,
            batch_size=4,vad_filter=True,vad_parameters={'min_silence_duration_ms':500},
            condition_on_previous_text=False,without_timestamps=False)
        rows=[]
        for result in segments:
            rows.append({'start':float(result.start),'end':float(result.end),'text':result.text.strip()})
            if report: progress('recognizing',completed_segments=len(rows),audio_end=round(result.end,2))
        return rows
    settings={'model':'Whisper large-v3-turbo','runtime':'faster-whisper','precision':'int8','threads':1,
              'batch_size':4,'beam_size':1,'vad_min_silence_ms':500,'timestamps':'segment','language':'ru'}
load_seconds=time.monotonic()-started
progress('warming',load_seconds=round(load_seconds,3))
warm_started=time.monotonic()
recognize(warm_wave)
warm_seconds=time.monotonic()-warm_started
runs=[]
for run in range(1,args.runs+1):
    progress('run_started',run=run)
    before=resource.getrusage(resource.RUSAGE_SELF)
    started=time.monotonic()
    rows=recognize(str(ROOT/'input.wav'),report=True)
    elapsed=time.monotonic()-started
    after=resource.getrusage(resource.RUSAGE_SELF)
    text=' '.join(row['text'] for row in rows if row['text'].strip())
    timestamp_errors=[]
    previous_start=-1
    for row in rows:
        if not (0<=row['start']<=row['end']<=duration+0.1): timestamp_errors.append('segment bounds')
        if row['start']<previous_start: timestamp_errors.append('segment order')
        previous_start=row['start']
        times=row.get('token_times',[])
        if any(a>b for a,b in zip(times,times[1:])): timestamp_errors.append('token order')
        if times and not (0<=times[0] and times[-1]<=row['end']-row['start']+0.2): timestamp_errors.append('token bounds')
    row={'run':run,'seconds':elapsed,'audio_seconds':duration,'real_time_factor':elapsed/duration,
        'speed_times_realtime':duration/elapsed,'cpu_seconds':after.ru_utime+after.ru_stime-before.ru_utime-before.ru_stime,
        'peak_rss_mib':after.ru_maxrss/1024,'segments':len(rows),'characters':len(text),
        'first_speech_start':rows[0]['start'] if rows else None,'last_speech_end':rows[-1]['end'] if rows else None,
        'timestamp_errors':timestamp_errors,'text_sha256':hashlib.sha256(text.encode()).hexdigest()}
    save(MODEL+'-run-'+str(run)+'.json',{'summary':row,'text':text,'segments':rows},private=True)
    runs.append(row)
    save(MODEL+'.json',{'model':MODEL,'load_seconds':load_seconds,'warm_seconds':warm_seconds,'settings':settings,'runs':runs,'complete':run==args.runs})
    progress('run_completed',**row)
progress('completed')

