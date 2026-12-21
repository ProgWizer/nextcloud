"""Rebuild speaker labels from existing timestamps and the stored recording."""
import asyncio, json, os, re, shutil, tempfile, uuid
from pathlib import Path
import voice_spool as spool

def parse(raw):
    segments=[]
    legacy=set()
    def seconds(s):
        h,m,t=map(int,s.split(':'))
        return h*3600+m*60+t
    for a,b,line in re.findall(r'^- \*\*(\d+:\d+:\d+)[–—-](\d+:\d+:\d+)\*\* (.*)$',raw,re.M):
        text,count=re.subn(r'^(?:Спикер (?:[0-9]+|не определён)|Несколько спикеров):\s+','',line,count=1)
        legacy.add(bool(count))
        if not text.strip() or seconds(b)<seconds(a):raise ValueError('Некорректные таймкоды.')
        segments.append(dict(start=seconds(a),end=seconds(b),text=text.strip()))
    if len(legacy)!=1 or len(raw)>500000:raise ValueError('Не удалось сопоставить таймкоды расшифровки.')
    return segments,legacy.pop()

def submit(tmp,item,segments,legacy):
    import meeting_trash
    from voice_worker import locked
    ident=item['id']
    k=spool.key(ident)
    sha=spool.digest(item['raw_text'])
    token=uuid.uuid4().hex
    meta=dict(sha=sha,segments=segments,legacy_speakers=legacy,rebuild=token,
              word_hash=spool.digest(' '.join(' '.join(s['text'] for s in segments).split())))
    meta['events']=spool.observations(ident)
    previous_path=spool.ROOT/'results'/(k+'.json')
    if not meta['events'] and previous_path.exists():
        previous=json.loads(previous_path.read_bytes())
        if previous.get('sha')==sha:meta['live_cache']=previous.get('live_cache',{})
    spool.write(tmp/'input.json',meta)
    for p in tmp.iterdir():
        p.chmod(0o600)
        os.chown(p,1000,1000)
    tmp.chmod(0o770)
    os.chown(tmp,1000,0)
    with locked():
        meeting_trash.require_available(ident)
        job=tmp.parent/k
        if job.exists():raise ValueError('Определение спикеров уже запущено.')
        dest=spool.ROOT/'results'/(k+'.json')
        previous=json.loads(dest.read_bytes()) if dest.exists() else {}
        ready=previous.get('state')=='ready' and previous.get('sha')==sha
        status=dict(previous,retry='queued') if ready else dict(state='queued',sha=sha)
        status['rebuild']=token
        spool.write(dest,status)
        dest.chmod(0o640)
        try:tmp.rename(job)
        except Exception:
            if previous:
                spool.write(dest,previous)
                dest.chmod(0o640)
            else:dest.unlink(missing_ok=True)
            raise

async def restart(item):
    import workflow_store,meeting_trash,meeting_storage,identity,nextcloud_objects
    ident=item['id']
    with workflow_store._connect() as db:meeting_trash.assert_idle(db,ident)
    name=item.get('recording_name')
    if not name or not item.get('raw_text'):raise ValueError('Нужны сохранённая запись и расшифровка.')
    segments,legacy=parse(item['raw_text'])
    q=spool.ROOT/'jobs'
    if (q/spool.key(ident)).exists():raise ValueError('Определение спикеров уже запущено.')
    if len(list(q.iterdir()))>=12 or shutil.disk_usage(q).free<10*1024**3:
        raise ValueError('Недостаточно места в очереди спикеров. Попробуйте позже.')
    tmp=Path(tempfile.mkdtemp(dir=q,prefix='.enqueue-'))
    try:
        path=tmp/'source.webm'
        if item['storage_folder']:
            meeting_storage.require_service_account()
            with identity.service_scope():
                await nextcloud_objects.download_recording(name,path,folder=meeting_storage.artifact_folder(item['storage_folder'],name))
        else:await nextcloud_objects.download_recording(name,path)
        if not 0<path.stat().st_size<=2*1024**3:raise ValueError('Проверьте размер записи.')
        submit(tmp,item,segments,legacy)
        return {'message':'Запись передана на определение спикеров.'}
    finally:
        if tmp.exists():shutil.rmtree(tmp)
