"""Private spool with atomic handoff, bounded backlog and no model access to production DB."""
import hashlib,json,os,re,shutil,tempfile,time
from pathlib import Path
ROOT=Path('/voice')
def key(ident):
    if not re.fullmatch('[a-zA-Z0-9_-]{1,96}',ident):raise ValueError('bad material ID')
    return hashlib.sha256(ident.encode()).hexdigest()

def digest(text):return hashlib.sha256(text.encode()).hexdigest()

def write(path,payload):
    fd,tmp=tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd,'w',encoding='utf8') as f:json.dump(payload,f,ensure_ascii=False)
        os.replace(tmp,path)
    finally:Path(tmp).unlink(missing_ok=True)

def observations(ident):
    try:
        import telemost_jobs,workflow_store
        from telemost_bridge import directory
        with workflow_store._connect() as db:
            row=db.execute("SELECT id FROM telemost_jobs WHERE material_id=? AND state='done'",(ident,)).fetchone()
        if not row:return []
        path=directory(telemost_jobs.spool(),row[0])/'speaker-events.jsonl'
        if path.is_symlink() or not path.is_file() or path.stat().st_size>8*1024**2:return []
        events=[]
        for line in path.read_text(encoding='utf8').splitlines():
            tick,name=json.loads(line)
            if type(tick)==int and 0<=tick<=30000 and isinstance(name,str) and 0<len(name)<=80 and name.isprintable():
                events.append([tick,name])
        return events[:30001]
    except Exception:return []

def enqueue(ident,source,segments,raw):
    k=key(ident)
    q=ROOT/'jobs';results=ROOT/'results'
    job=q/k;result=results/(k+'.json')
    if job.exists():return
    if sum(1 for _ in q.iterdir())>=12 or source.stat().st_size>2*1024**3 or shutil.disk_usage(q).free<source.stat().st_size+8*1024**3:
        write(result,dict(state='capacity',sha=digest(raw)));return
    tmp=Path(tempfile.mkdtemp(dir=q,prefix='.enqueue-'))
    try:
        shutil.copyfile(source,tmp/'source.webm')
        write(tmp/'input.json',dict(segments=segments,sha=digest(raw),events=observations(ident)))
        for p in tmp.iterdir():p.chmod(0o600);os.chown(p,1000,1000)
        tmp.chmod(0o770);os.chown(tmp,1000,0)
        result.unlink(missing_ok=True)
        write(result,dict(state='queued',sha=digest(raw)))
        result.chmod(0o640)
        tmp.rename(job)
    finally:
        if tmp.exists():shutil.rmtree(tmp)

def purge(ident):
    k=key(ident)
    from voice_worker import locked
    with locked():_remove(k)

def _remove(k):
    job=ROOT/'jobs'/k
    if job.is_dir():shutil.rmtree(job)
    (ROOT/'results'/(k+'.json')).unlink(missing_ok=True)

def view(ident,raw):
    k=key(ident);p=ROOT/'results'/(k+'.json')
    try:
        if not raw or not p.is_file() or p.stat().st_size>4*1024**2:return None
        payload=json.loads(p.read_bytes())
        if payload['sha']!=digest(raw):return None
        if payload['state']=='running' and time.time()-p.stat().st_mtime>3700:return {'state':'interrupted'}
        if payload['state']!='ready':return {'state':payload['state']}
        # Read words only from the authorized transcript. Results contain counts, never text.
        lines=re.findall(r'^- \*\*\d+:\d+:\d+[–—-]\d+:\d+:\d+\*\* (.*)$',raw,re.M)
        if payload.get('legacy_speakers') is True:
            prefix=re.compile(r'^(?:Спикер (?:[0-9]+|не определён)|Несколько спикеров):\s+')
            if not lines or not all(prefix.match(line) for line in lines):return {'state':'mismatch'}
            lines=[prefix.sub('',line,count=1) for line in lines]
        words=' '.join(lines).split()
        if digest(' '.join(words))!=payload['word_hash']:return {'state':'mismatch'}
        pos=0
        for row in payload['rows']:
            n=row['words']
            if type(n)!=int or n<=0:return None
            row['text']=' '.join(words[pos:pos+n]);pos+=n
        if pos!=len(words):return None
        return payload
    except (OSError,ValueError,TypeError,KeyError):return None
