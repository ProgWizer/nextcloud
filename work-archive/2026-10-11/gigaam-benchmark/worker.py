"""Benchmark GigaAM and Parakeet; private meeting text never goes to logs."""
import argparse,datetime,hashlib,importlib.metadata,json,logging,os,re,resource,sys,time,wave
from pathlib import Path
import numpy as np
import onnx_asr,onnxruntime as ort
logging.basicConfig(level=logging.WARNING)
ROOT=Path("/bench")
PREVIOUS=Path("/previous")
sys.path.insert(0,str(ROOT/"tts-deps"))
from num2words import num2words
p=argparse.ArgumentParser()
p.add_argument("--model",choices=["gigaam-int8","gigaam-fp32","parakeet"],required=True)
p.add_argument("--runs",type=int,default=1)
args=p.parse_args();MODEL=args.model
def save(path,data):
 path.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding="utf-8");os.chmod(path,0o600)
def progress(stage,**extra):
 value={"model":MODEL,"stage":stage,"utc":datetime.datetime.now(datetime.timezone.utc).isoformat(),**extra}
 save(ROOT/"results"/("progress-"+MODEL+".json"),value)
 print(json.dumps(value),flush=True)
def normalize(text):
 text=text.lower().replace("ё","е")
 text=re.sub(r"\d+",lambda m:num2words(int(m.group()),lang="ru"),text)
 return re.findall(r"[a-zа-я]+",text)
def distance(ref,hyp):
 a,b=normalize(ref),normalize(hyp)
 prev=list(range(len(b)+1))
 for i,x in enumerate(a,1):
  cur=[i]+[0]*len(b)
  for j,y in enumerate(b,1):cur[j]=min(prev[j]+1,cur[j-1]+1,prev[j-1]+(x!=y))
  prev=cur
 edits=prev[-1]
 return {"reference_words":len(a),"hypothesis_words":len(b),"edit_count":edits,"rate":edits/len(a) if a else (0 if not b else None)}
def recognize(file,report=False):
 rows=[]
 for result in recognizer.recognize(file):
  row={"start":float(result.start),"end":float(result.end),"text":result.text,
       "tokens":result.tokens,"token_times":[float(x) for x in (result.timestamps or [])]}
  rows.append(row)
  if report and len(rows)%5==0:progress("recognizing",segments=len(rows),audio_end=round(row["end"],2))
 return rows
opts=ort.SessionOptions()
opts.intra_op_num_threads=1;opts.inter_op_num_threads=1
opts.add_session_config_entry("session.intra_op.allow_spinning","0")
started=time.monotonic()
if MODEL=="parakeet":
 base=onnx_asr.load_model("nemo-parakeet-tdt-0.6b-v3",PREVIOUS/"models/parakeet",quantization="int8",sess_options=opts,providers=["CPUExecutionProvider"])
else:
 base=onnx_asr.load_model("gigaam-v3-e2e-rnnt",ROOT/"models/gigaam",quantization="int8" if MODEL.endswith("int8") else None,sess_options=opts,providers=["CPUExecutionProvider"])
vad=onnx_asr.load_vad("silero",PREVIOUS/"models/vad",sess_options=opts,providers=["CPUExecutionProvider"])
recognizer=base.with_vad(vad,max_speech_duration_s=25,min_silence_duration_ms=500,speech_pad_ms=200,batch_size=1).with_timestamps()
load_seconds=time.monotonic()-started
progress("loaded",load_seconds=round(load_seconds,3))
audio=Path("/input/recording.wav")
with wave.open(str(audio)) as source:
 duration=source.getnframes()/source.getframerate()
 warm=np.frombuffer(source.readframes(3*16000),dtype=np.int16).astype(np.float32)/32768
started=time.monotonic();recognize(warm);warm_seconds=time.monotonic()-started
summary={"model":MODEL,"model_name":"Parakeet TDT 0.6B v3" if MODEL=="parakeet" else "GigaAM v3 E2E RNNT",
 "precision":"int8" if MODEL!="gigaam-fp32" else "fp32","load_seconds":load_seconds,"warm_seconds":warm_seconds,
 "cpu_limit":1,"threads":1,"memory_limit_gib":4,"vad_max_seconds":25,"runs":[],"synthetic":[],"complete":False}
for run in range(1,args.runs+1):
 progress("run_started",run=run)
 before=resource.getrusage(resource.RUSAGE_SELF);started=time.monotonic()
 rows=recognize(str(audio),report=True)
 elapsed=time.monotonic()-started;after=resource.getrusage(resource.RUSAGE_SELF)
 text=" ".join(row["text"] for row in rows)
 errors=[];previous=-1
 for row in rows:
  if not 0<=row["start"]<=row["end"]<=duration+0.1:errors.append("segment bounds")
  if row["start"]<previous:errors.append("segment order")
  previous=row["start"]
  times=row["token_times"]
  if any(a>b for a,b in zip(times,times[1:])):errors.append("token order")
  if times and not 0<=times[0]<=times[-1]<=row["end"]-row["start"]+0.2:errors.append("token bounds")
 row={"run":run,"seconds":elapsed,"audio_seconds":duration,"speed_times_realtime":duration/elapsed,
      "cpu_seconds":after.ru_utime+after.ru_stime-before.ru_utime-before.ru_stime,
      "peak_rss_mib":after.ru_maxrss/1024,"segments":len(rows),"characters":len(text),
      "first_speech_start":rows[0]["start"] if rows else None,"last_speech_end":rows[-1]["end"] if rows else None,
      "timestamp_errors":errors,"text_sha256":hashlib.sha256(text.encode()).hexdigest()}
 baseline=json.loads((PREVIOUS/"private/whisper-run-1.json").read_text())["text"]
 row["disagreement_vs_whisper"]=distance(baseline,text)
 save(ROOT/"private"/(MODEL+"-run-"+str(run)+".json"),{"summary":row,"text":text,"segments":rows})
 summary["runs"].append(row)
 save(ROOT/"results"/(MODEL+".json"),summary)
 progress("run_completed",**row)
fixtures=json.loads((ROOT/"synthetic/cases.json").read_text())
for case in fixtures["cases"]:
 started=time.monotonic();rows=recognize(str(ROOT/"synthetic"/case["file"]));elapsed=time.monotonic()-started
 text=" ".join(x["text"] for x in rows)
 normal=" ".join(normalize(text))
 entities=[{"entity":entity,"found":" ".join(normalize(entity)) in normal} for entity in case["entities"]]
 quality=distance(case["text"],text)
 quality["wer"]=quality.pop("rate")
 result={"id":case["id"],"seconds":elapsed,"audio_seconds":case["duration"],"hypothesis":text,"reference":case["text"],"quality":quality,"entities":entities,
         "segments":len(rows),"silence_ok":not text.strip() if case["id"]=="silence" else None}
 summary["synthetic"].append(result)
 save(ROOT/"results"/(MODEL+".json"),summary)
 progress("synthetic_completed",case=case["id"],wer=quality["wer"])
summary["peak_rss_mib"]=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024
summary["repeat_identical"]=len(set(r["text_sha256"] for r in summary["runs"]))==1
summary["complete"]=True
save(ROOT/"results"/(MODEL+".json"),summary)
progress("completed",peak_rss_mib=summary["peak_rss_mib"])

