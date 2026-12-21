"""Encrypted, recording-scoped checkpoints for completed moderation responses."""
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib,json,os,sqlite3
from pathlib import Path
_scope=ContextVar('moderation_checkpoint_scope',default=None)
REVISION='moderation-fragments-v1'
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
 path=root/'moderation-progress.sqlite3'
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
 try:return identity.unseal(int(current[0]),'moderation-fragment:'+digest,row[0])
 except Exception:return None

def save(digest,result):
 current=_scope.get()
 if current is None:return
 import identity
 sealed=identity.seal(int(current[0]),'moderation-fragment:'+digest,result)
 with connect() as db:db.execute('INSERT OR REPLACE INTO fragments VALUES(?,?,?,?)',(*current,digest,sealed))
