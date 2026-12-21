"""Single consumer. Decode in a disposable subprocess, bounded retries after restart."""
import os,sys,json,subprocess,time,shutil,re,signal,fcntl,contextlib
from pathlib import Path
from voice_spool import ROOT,write
@contextlib.contextmanager
def locked():
    fd=os.open(ROOT/'jobs',os.O_RDONLY)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX);yield
    finally:os.close(fd)

def process(folder):
    k=folder.name
    dest=ROOT/'results'/(k+'.json')
    meta=json.loads((folder/'input.json').read_text())
    def publish(data):
        with locked():
            if folder.exists():
                if meta.get('rebuild'):
                    old=json.loads(dest.read_bytes())
                    if old.get('rebuild')!=meta['rebuild']:return
                    if data['state']=='ready' and data.get('word_hash')!=meta['word_hash']:
                        data={'state':'mismatch'}
                    if data['state']=='ready':
                        data.update(legacy_speakers=meta['legacy_speakers'],completed=meta['rebuild'])
                    elif old.get('state')=='ready':
                        data=dict(old,retry=data['state'])
                    if data['state'] in ('running','queued'):data['rebuild']=meta['rebuild']
                write(dest,dict(data,sha=meta['sha']))
                dest.chmod(0o640)
    if dest.exists():
        saved=json.loads(dest.read_bytes())
        if saved.get('state')=='ready' and (not meta.get('rebuild') or saved.get('completed')==meta.get('rebuild')):
            shutil.rmtree(folder);return
    if (folder/'attempt').exists() and (folder/'attempt').read_text()=='2':
        publish(dict(state='interrupted'));shutil.rmtree(folder);return
    (folder/'attempt').write_text('2' if (folder/'attempt').exists() else '1')
    publish(dict(state='running'))
    final=Path('/tmp/final.json')
    final.unlink(missing_ok=True)
    shutil.rmtree(Path('/tmp')/k,ignore_errors=True)
    p=subprocess.Popen([sys.executable,'/voice-code/voice_job.py',str(folder)],start_new_session=True,stderr=subprocess.DEVNULL)
    deadline=time.monotonic()+3600
    while p.poll() is None:
        if not folder.exists() or time.monotonic()>deadline:
            try:os.killpg(p.pid,signal.SIGKILL)
            except ProcessLookupError:pass
            p.wait();break
        time.sleep(1)
    if p.returncode==0 and final.is_file():publish(json.loads(final.read_text()))
    else:publish(dict(state='timeout' if time.monotonic()>deadline else 'failed'))
    shutil.rmtree(folder,ignore_errors=True)
    shutil.rmtree(Path('/tmp')/k,ignore_errors=True)
    for path in (final,Path('/tmp/audio.raw'),Path('/tmp')/(k+'.npz')):path.unlink(missing_ok=True)

if __name__=='__main__':
    while True:
        try:
            q=ROOT/'jobs'
            for folder in sorted(q.iterdir(),key=lambda f:f.stat().st_mtime):
                if re.fullmatch('[a-f0-9]{64}',folder.name) and folder.is_dir() and not folder.is_symlink():process(folder)
                elif folder.name.startswith('.enqueue-') and time.time()-folder.stat().st_mtime>7200:shutil.rmtree(folder)
        except Exception as exc:print('Queue error',type(exc).__name__,flush=True)
        time.sleep(4)
