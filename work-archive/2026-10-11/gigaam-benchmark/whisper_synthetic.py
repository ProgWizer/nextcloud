"""Compare Whisper turbo on the same synthetic corpus, using its preserved local cache."""
import hashlib,json,logging,os,re,resource,sys,time,wave
from pathlib import Path
import numpy as np
from faster_whisper import WhisperModel,BatchedInferencePipeline
ROOT=Path("/bench")
sys.path.insert(0,str(ROOT/"tts-deps"))
from num2words import num2words
logging.basicConfig(level=logging.WARNING)
def normalize(text):
 text=text.lower().replace("ё","е")
 text=re.sub(r"\d+",lambda m:num2words(int(m.group()),lang="ru"),text)
 return re.findall(r"[a-zа-я]+",text)
def quality(reference,hypothesis):
 a,b=normalize(reference),normalize(hypothesis);prev=list(range(len(b)+1))
 for i,x in enumerate(a,1):
  cur=[i]+[0]*len(b)
  for j,y in enumerate(b,1):cur[j]=min(prev[j]+1,cur[j-1]+1,prev[j-1]+(x!=y))
  prev=cur
 return {"reference_words":len(a),"hypothesis_words":len(b),"edit_count":prev[-1],"wer":prev[-1]/len(a) if a else (0 if not b else None)}
started=time.monotonic()
model=WhisperModel("turbo",device="cpu",compute_type="int8",cpu_threads=1,num_workers=1,download_root="/models",local_files_only=True)
pipeline=BatchedInferencePipeline(model=model)
result={"model":"whisper","load_seconds":time.monotonic()-started,"synthetic":[]}
fixtures=json.loads((ROOT/"synthetic/cases.json").read_text())
def recognize(path):
 segments,info=pipeline.transcribe(str(path),language="ru",beam_size=1,best_of=1,temperature=0.0,batch_size=4,
  vad_filter=True,vad_parameters={"min_silence_duration_ms":500},condition_on_previous_text=False,without_timestamps=False)
 return list(segments)
recognize(ROOT/"synthetic"/fixtures["cases"][0]["file"])
for case in fixtures["cases"]:
 started=time.monotonic();rows=recognize(ROOT/"synthetic"/case["file"]);elapsed=time.monotonic()-started
 text=" ".join(x.text.strip() for x in rows);normal=" ".join(normalize(text))
 entry={"id":case["id"],"seconds":elapsed,"audio_seconds":case["duration"],"hypothesis":text,"reference":case["text"],
        "quality":quality(case["text"],text),"entities":[{"entity":x,"found":" ".join(normalize(x)) in normal} for x in case["entities"]],
        "segments":len(rows),"silence_ok":not text.strip() if case["id"]=="silence" else None}
 result["synthetic"].append(entry)
 print(json.dumps({"stage":"synthetic_completed","case":case["id"],"wer":entry["quality"]["wer"]}),flush=True)
result["peak_rss_mib"]=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024
result["complete"]=True
(ROOT/"results/whisper-synthetic.json").write_text(json.dumps(result,ensure_ascii=False,indent=2))
print("COMPLETE",flush=True)

