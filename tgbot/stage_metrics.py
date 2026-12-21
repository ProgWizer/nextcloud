"""Content-free timings for the latest run of each processing stage."""
from contextlib import contextmanager,closing
import os,sqlite3,time,logging
from functools import wraps
from pathlib import Path
import workflow_store as store

NAMES={'recognition','diarization','checking','saving','protocol'}
def best_effort(function):
 @wraps(function)
 def wrapped(*args,**kwargs):
  try:return function(*args,**kwargs)
  except (OSError,sqlite3.Error) as error:
   logging.warning('Processing timing unavailable: %s',type(error).__name__)
 return wrapped

@contextmanager
def connect():
 path=store.database_path().parent/'asr-progress.sqlite3'
 path.parent.mkdir(parents=True,exist_ok=True)
 fd=os.open(path,os.O_CREAT|os.O_RDWR,0o600);os.close(fd);path.chmod(0o600)
 with closing(sqlite3.connect(path,timeout=10)) as db:
  db.execute('CREATE TABLE IF NOT EXISTS stage_metrics(user TEXT,material TEXT,name TEXT,started REAL,ended REAL,state TEXT,seconds REAL,PRIMARY KEY(user,material,name))')
  with db:yield db

@best_effort
def reset(user,material):
 with connect() as db:db.execute('DELETE FROM stage_metrics WHERE user=? AND material=?',(str(user),str(material)))

@best_effort
def begin(user,material,name):
 if name not in NAMES:raise ValueError('Unknown processing stage')
 with connect() as db:db.execute("INSERT OR REPLACE INTO stage_metrics VALUES(?,?,?,?,NULL,'running',NULL)",(str(user),str(material),name,time.time()))

@best_effort
def end(user,material,name,state='done'):
 now=time.time()
 with connect() as db:db.execute('UPDATE stage_metrics SET ended=?,seconds=max(0,?-started),state=? WHERE user=? AND material=? AND name=?',(now,now,state,str(user),str(material),name))

@best_effort
def fail(user,material):
 with connect() as db:
  names=[r[0] for r in db.execute("SELECT name FROM stage_metrics WHERE user=? AND material=? AND state='running'",(str(user),str(material)))]
 for name in names:end(user,material,name,'error')

@contextmanager
def measure(user,material,name):
 begin(user,material,name)
 try:yield
 except BaseException:
  end(user,material,name,'error');raise
 else:end(user,material,name)
