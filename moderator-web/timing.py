"""Read-only, content-free stage durations and conservative recognition ETA."""
from contextlib import closing
import math,os,sqlite3,time
from pathlib import Path
LABELS={'recognition':'Распознаём речь','diarization':'Разделяем голоса','preparing':'Подготавливаем аудио'}
STAGES=[('recognition','Распознавание'),('diarization','Разделение голосов'),('checking','Проверка текста'),('saving','Сохранение файлов'),('protocol','Создание протокола')]

def read_all():
 path=Path(os.getenv('REVIEW_DB_PATH','/state/reviews.sqlite3')).parent/'asr-progress.sqlite3'
 out={}
 try:
  with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=1)) as db:
   db.row_factory=sqlite3.Row
   names={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
   if 'timing' in names:
    out={(r['user'],r['material']):dict(r) for r in db.execute('SELECT user,material,stage,started,stage_started,updated,total,done,fresh_audio,fresh_seconds,fresh_count,asr_seconds FROM timing')}
   if 'stage_metrics' in names:
    for row in db.execute('SELECT user,material,name,started,ended,state,seconds FROM stage_metrics'):
     key=(row['user'],row['material']);value=out.setdefault(key,{})
     value.setdefault('stages',{})[row['name']]=dict(row)
 except sqlite3.OperationalError:pass
 return out

def describe(item,job,row,now=None):
 if not row:return None
 now=time.time() if now is None else now
 total=row.get('total') or 0;raw_done=row.get('done') or 0
 if not all(isinstance(v,(int,float)) and math.isfinite(v) for v in [total,raw_done]):return None
 done=min(total,max(0,raw_done));started=row.get('started')
 end=now if job.get('state')=='running' else job.get('updated_at')
 base=max(0,end-started) if isinstance(started,(int,float)) and isinstance(end,(int,float)) else None
 stage_rows=[]
 for name,label in STAGES:
  saved=row.get('stages',{}).get(name,{})
  seconds=saved.get('seconds');state=saved.get('state','unknown')
  running=saved.get('state')=='running' and (job.get('state')=='running' or name=='protocol' and item.get('generation_state')=='generating')
  if running and saved.get('started') is not None:seconds=max(0,now-saved['started'])
  elif state=='running':state='interrupted'
  if name=='recognition' and seconds is None and row.get('asr_seconds') is not None:
   seconds=row['asr_seconds'];state='done'
  if name=='protocol' and not saved and not item.get('has_protocol'):state='not_started'
  stage_rows.append({'key':name,'label':label,'seconds':seconds,'state':state})
 protocol=stage_rows[-1]
 if base is not None and job.get('state')!='running' and protocol['seconds'] is not None:base+=protocol['seconds']
 result={'total_seconds':base,'stages':stage_rows,'restored_audio':max(0,done-(row.get('fresh_audio') or 0)),
         'kind':None,'audio_total':total,'audio_done':done,'percent':min(100,round(done/total*100)) if total else None,
         'asr_seconds':row.get('asr_seconds'),'label':None,'eta_low':None,'eta_high':None,'stage_elapsed':None}
 active=job.get('state')=='running' and job.get('phase')=='transcription'
 if active and row.get('stage') in LABELS:
  result['label']=LABELS[row['stage']];result['kind']=row['stage']
  result['stage_elapsed']=max(0,now-(row.get('stage_started') or now))
  if (row['stage']=='recognition' and row.get('fresh_count',0)>=3 and row.get('fresh_audio',0)>0 and row.get('fresh_seconds',0)>0 and now-row.get('updated',0)<120 and done<total):
   remaining=(total-done)*row['fresh_seconds']/row['fresh_audio']
   result['eta_low']=max(1,math.floor(remaining*.8));result['eta_high']=max(result['eta_low'],math.ceil(remaining*1.3))
 return result
