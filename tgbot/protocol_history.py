"""Content-bound generation provenance. Selected next template is not provenance."""
import hashlib,json,re,time
import web_commands as commands

def digest(text):return hashlib.sha256(text.strip().encode()).hexdigest()
def initialize():
    with commands.connect() as db:
        db.execute('CREATE TABLE IF NOT EXISTS protocol_origins(material_id TEXT NOT NULL,digest TEXT NOT NULL,value TEXT NOT NULL,PRIMARY KEY(material_id,digest))')

def stamp(text, metadata):
    if not metadata:return text
    name=metadata['name']
    return '> Шаблон протокола: '+name+'\n\n'+text

def record(material_id,text,metadata):
    initialize()
    with commands.connect() as db:
        db.execute('INSERT OR IGNORE INTO protocol_origins VALUES(?,?,?)',(material_id,digest(text),json.dumps(metadata,ensure_ascii=False)))

def origin(material_id,text):
    initialize()
    with commands.connect() as db:
        row=db.execute('SELECT value FROM protocol_origins WHERE material_id=? AND digest=?',(material_id,digest(text))).fetchone()
    if row:return json.loads(row[0])
    match=re.search(r'(?m)^> Шаблон протокола: ([^\r\n]{1,60})$',text)
    return {'name':match[1],'generated_at':None,'manual':False} if match else None

def inherit(material_id,before,after):
    if origin(material_id,after):return
    value=origin(material_id,before)
    if value:record(material_id,after,value|{'manual':True})

def history(material_id,current_text,rows):
    result=[];seen={digest(current_text)}
    for row in rows:
        key=digest(row['content'])
        if key in seen:continue
        seen.add(key)
        result.append({k:row[k] for k in ('id','created','digest')}|{'origin':origin(material_id,row['content'])})
    return result
