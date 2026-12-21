"""Reversible website trash. Source recordings and external publications are untouched."""
import json,time
import web_commands as commands

def initialize():
 with commands.connect() as db:
  db.execute('CREATE TABLE IF NOT EXISTS web_meeting_trash(material_id TEXT PRIMARY KEY,title TEXT NOT NULL,deleted_at INTEGER NOT NULL,actor TEXT NOT NULL)')

def deleted_ids():
 with commands.connect() as db:
  if not db.execute("SELECT 1 FROM sqlite_master WHERE name='web_meeting_trash'").fetchone():return set()
  ids={r[0] for r in db.execute('SELECT material_id FROM web_meeting_trash')}
  if db.execute("SELECT 1 FROM sqlite_master WHERE name='web_meeting_purged'").fetchone():
   ids.update(r[0] for r in db.execute('SELECT material_id FROM web_meeting_purged'))
  return ids

def require_available(ident):
 if str(ident) in deleted_ids():raise ValueError('Встреча находится в корзине. Сначала восстановите её.')

def assert_idle(db,ident):
 row=db.execute('SELECT status,generation_state FROM materials WHERE id=? AND kind=?',(ident,'meeting')).fetchone()
 if not row:raise ValueError('Встреча не найдена.')
 if row['status'] in {'queued','transcribing','checking'} or row['generation_state']=='generating':raise ValueError('Дождитесь завершения записи и обработки встречи.')
 tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
 for table,states in [('telemost_jobs',('queued','submitted')),('media_jobs',('queued','running'))]:
  if table in tables and db.execute('SELECT 1 FROM '+table+' WHERE material_id=? AND state IN (?,?)',(ident,*states)).fetchone():raise ValueError('Дождитесь завершения записи и обработки встречи.')

def change(ident,title,actor,*,restore=False):
 initialize()
 with commands.connect() as db:
  db.execute('BEGIN IMMEDIATE')
  if not restore:
   for r in db.execute("SELECT payload FROM commands WHERE state IN ('queued','running')"):
    if json.loads(r[0]).get('material_id')==ident:raise ValueError('По этой встрече есть незавершённое действие. Дождитесь его окончания.')
   db.execute('INSERT OR IGNORE INTO web_meeting_trash VALUES(?,?,?,?)',(ident,title,int(time.time()),actor))
  else:
   if db.execute("SELECT 1 FROM sqlite_master WHERE name='meeting_purge_plans'").fetchone() and db.execute("SELECT 1 FROM meeting_purge_plans WHERE material_id=? AND state IN ('deleting','remote_done','done')",(ident,)).fetchone():
    raise ValueError('Начато окончательное удаление. Сначала завершите его проверку в корзине.')
   db.execute('DELETE FROM web_meeting_trash WHERE material_id=?',(ident,))
  db.execute('INSERT INTO web_access_audit(created,actor,target,kind,value) VALUES(?,?,?,?,?)',(int(time.time()),actor,ident,'meeting_restore' if restore else 'meeting_trash','{}'))
