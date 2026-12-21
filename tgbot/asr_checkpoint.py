"""Encrypted, recording-scoped checkpoints for completed ASR fragments."""
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib,json,os,sqlite3
from pathlib import Path
from stage_metrics import best_effort
_scope=ContextVar('asr_checkpoint_scope',default=None)
REVISION='asr-fragments-v1'
@contextmanager
def scope(user,material):
 token=_scope.set((str(user),str(material)))
 try:yield
 finally:_scope.reset(token)
def key(payload):return hashlib.sha256((REVISION+json.dumps(payload,ensure_ascii=False,sort_keys=True)).encode()).hexdigest()
@contextmanager
def connect():
 root=Path(os.environ.get('REVIEW_DB_PATH','/state/reviews.sqlite3')).parent
 root.mkdir(parents=True,exist_ok=True)
 path=root/'asr-progress.sqlite3'
 fd=os.open(path,os.O_CREAT|os.O_RDWR,0o600);os.close(fd);path.chmod(0o600)
 db=sqlite3.connect(path,timeout=10)
 db.execute('CREATE TABLE IF NOT EXISTS fragments(user TEXT,material TEXT,digest TEXT,sealed TEXT NOT NULL,PRIMARY KEY(user,material,digest))')
 try:
  with db:yield db
 finally:db.close()
def load(digest):
 current=_scope.get()
 if current is None:return None
 import identity
 with connect() as db:row=db.execute('SELECT sealed FROM fragments WHERE user=? AND material=? AND digest=?',(*current,digest)).fetchone()
 if row is None:return None
 try:return identity.unseal(int(current[0]),'asr-fragment:'+digest,row[0])
 except Exception:return None

def save(digest,result):
 current=_scope.get()
 if current is None:return
 import identity
 sealed=identity.seal(int(current[0]),'asr-fragment:'+digest,result)
 with connect() as db:db.execute('INSERT OR REPLACE INTO fragments VALUES(?,?,?,?)',(*current,digest,sealed))

@best_effort
def progress(**fields):
    """Public timing only; transcript text stays in the sealed fragment table."""
    current = _scope.get()
    if current is None:
        return
    allowed = {'stage','started','stage_started','updated','total','done',
               'fresh_audio','fresh_seconds','fresh_count','asr_seconds'}
    if set(fields)-allowed:
        raise ValueError('Unknown ASR timing field')
    with connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS timing(
            user TEXT, material TEXT, stage TEXT, started REAL, stage_started REAL,
            updated REAL, total REAL DEFAULT 0, done REAL DEFAULT 0,
            fresh_audio REAL DEFAULT 0, fresh_seconds REAL DEFAULT 0,
            fresh_count INTEGER DEFAULT 0, asr_seconds REAL,
            PRIMARY KEY(user,material))""")
        db.execute('INSERT OR IGNORE INTO timing(user,material) VALUES(?,?)',current)
        if fields:
            db.execute('UPDATE timing SET '+','.join(k+'=?' for k in fields)
                       +' WHERE user=? AND material=?',(*fields.values(),*current))

def stage_begin(name, reset=False):
 current=_scope.get()
 if current:
  import stage_metrics
  if reset:stage_metrics.reset(*current)
  stage_metrics.begin(*current,name)

def stage_end(name,state='done'):
 current=_scope.get()
 if current:
  import stage_metrics
  stage_metrics.end(*current,name,state)

def stages_fail():
 current=_scope.get()
 if current:
  import stage_metrics
  stage_metrics.fail(*current)
