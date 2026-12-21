"""Private command spool shared with the web panel; no bot credentials in web."""
import json
import os
from pathlib import Path
import secrets
import sqlite3
import time

def root():
    return Path(os.environ.get('WEB_STATE_PATH', '/web-state'))

def connect():
    db = sqlite3.connect(root() / 'commands.sqlite3', timeout=10)
    db.row_factory = sqlite3.Row
    return db

def initialize():
    root().mkdir(mode=0o700, parents=True, exist_ok=True)
    (root()/'uploads').mkdir(mode=0o700, exist_ok=True)
    with connect() as db:
        db.executescript('''
        CREATE TABLE IF NOT EXISTS commands(id TEXT PRIMARY KEY, action TEXT NOT NULL, payload TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'queued', result TEXT, created INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS versions(id INTEGER PRIMARY KEY, material_id TEXT NOT NULL,
            content TEXT NOT NULL, digest TEXT NOT NULL, created INTEGER NOT NULL, actor TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS previews(id TEXT PRIMARY KEY, material_id TEXT NOT NULL,
            fingerprint TEXT NOT NULL, payload TEXT NOT NULL, created INTEGER NOT NULL, used INTEGER DEFAULT 0);
        ''')
    import web_access
    web_access.initialize()

def enqueue(ident, action, payload, principal=None):
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        existing=db.execute('SELECT action,payload FROM commands WHERE id=?',(ident,)).fetchone()
        if existing:
            if principal is not None:
                owner=db.execute('SELECT user_id FROM web_command_owners WHERE command_id=?',(ident,)).fetchone()
                if not owner or owner[0]!=principal['id']:
                    raise ValueError('Этот запрос принадлежит другой сессии.')
            if existing['action']!=action or json.loads(existing['payload'])!=payload:
                raise ValueError('Этот запрос уже использован для другого действия.')
            return ident
        if action=='regenerate':
            running=db.execute("SELECT id,payload FROM commands WHERE action='regenerate' AND state IN ('queued','running') AND json_extract(payload,'$.material_id')=? LIMIT 1",(payload.get('material_id'),)).fetchone()
            if running:
                owner=db.execute('SELECT user_id FROM web_command_owners WHERE command_id=?',(running['id'],)).fetchone()
                same_owner=principal is None or (owner and owner[0]==principal['id'])
                if same_owner and json.loads(running['payload'])==payload:return running['id']
                raise ValueError('Суммаризация этой встречи уже запущена. Дождитесь результата.')

        db.execute('INSERT OR IGNORE INTO commands(id,action,payload,created) VALUES(?,?,?,?)',
                   (ident, action, json.dumps(payload, ensure_ascii=False), int(time.time())))
        row = dict(db.execute('SELECT * FROM commands WHERE id=?', (ident,)).fetchone())
        if principal is not None:
            db.execute('INSERT OR IGNORE INTO web_command_owners VALUES(?,?,?)',(ident,principal['token_hash'],principal['id']))
    if row['action'] != action or json.loads(row['payload']) != payload:
        raise ValueError('Этот запрос уже использован для другого действия.')
    return ident

def result(ident):
    with connect() as db:
        row = db.execute('SELECT id,state,result FROM commands WHERE id=?', (ident,)).fetchone()
    return dict(row) | {'result': json.loads(row['result']) if row['result'] else None} if row else None

def worker_filter(worker):
    if worker=='all':return '1=1'
    if worker=='commands':return "action!='regenerate'"
    if worker=='summary':return "action='regenerate'"
    raise ValueError('Unknown command worker')


def recover(worker='all'):
    # The role lock excludes another consumer of this partition. Never replay
    # running external effects, and never touch the other partition or purge.
    condition=worker_filter(worker)
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        rows=[dict(r) for r in db.execute("SELECT id,action,payload,result FROM commands WHERE state='running' AND "+condition)]
        for row in rows:
            value={'error':'Действие прервано перезапуском. Проверьте результат перед повтором.'}
            progress=json.loads(row['result'] or '{}').get('progress')
            if progress:value['progress']=progress
            db.execute("UPDATE commands SET state='error',result=? WHERE id=? AND state='running'",
                (json.dumps(value),row['id']))
    return rows


def claim(worker='all'):
    condition=worker_filter(worker)
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute("SELECT * FROM commands WHERE state='queued' AND "+condition+" ORDER BY created,rowid LIMIT 1").fetchone()
        if row:
            db.execute("UPDATE commands SET state='running' WHERE id=?", (row['id'],))
    return dict(row) if row else None

def finish(ident, state, value):
    with connect() as db:
        previous=db.execute('SELECT result FROM commands WHERE id=?',(ident,)).fetchone()
        if state=='error' and previous:
            progress=json.loads(previous['result'] or '{}').get('progress')
            if progress:value=dict(value,progress=progress)
        db.execute('UPDATE commands SET state=?,result=? WHERE id=?',
                   (state, json.dumps(value, ensure_ascii=False), ident))


def progress(ident,stage):
    if not ident:return
    with connect() as db:
        row=db.execute("SELECT result,created FROM commands WHERE id=? AND state='running'",(ident,)).fetchone()
        if not row:return
        previous=json.loads(row['result'] or '{}').get('progress',{})
        now=int(time.time())
        value={'progress':{'stage':stage,'started':previous.get('started',row['created']),'stage_started':now}}
        db.execute("UPDATE commands SET result=? WHERE id=? AND state='running'",(json.dumps(value),ident))
