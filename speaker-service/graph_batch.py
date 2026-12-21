"""Read-only lab worker. A failed meeting never replaces a saved transcript."""
import sys, time, subprocess, resource, json, traceback
from pathlib import Path
import numpy as np
from graph_copy_run import cluster
import run_diarization_v4 as pipeline
from diarization_v4 import Turn
import graph_realign

def save(path,data):
    temp=path.with_suffix('.partial')
    temp.write_text(json.dumps(data,ensure_ascii=False),encoding='utf8')
    temp.replace(path)

def run(folder):
    start=time.monotonic()
    out=Path('/tmp')/folder.name
    out.mkdir(exist_ok=True)
    pipeline.OUT=out
    if (out/'words.json').exists():return
    subprocess.run(['ffmpeg','-nostdin','-v','error','-y','-threads','1','-i',str(folder/'source.webm'),'-vn','-ar','16000','-ac','1','-f','s16le','/tmp/audio.raw'],timeout=240,check=True)
    pcm=np.memmap('/tmp/audio.raw',dtype='<i2',mode='r')
    graph=out/'graph.json'
    if not graph.exists():
        units,overlaps,stats=pipeline.speech_units(pcm)
        if len(units)>3000:raise ValueError('graph size limit')
        vectors,units=pipeline.vectors_for(pcm,units)
        labels,values=cluster(vectors)
        for u,l in zip(units,labels):u['group']=int(l)
        from acoustic28 import acoustic
        save(graph,dict(acoustic28=acoustic(vectors,labels,units,overlaps),units=units,overlaps=overlaps,eigenvalues=values,seconds=time.monotonic()-start,peak_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss))
    d=json.loads(graph.read_text())
    turns=[Turn(u['start'],u['end'],'Голос '+str(1+u['group'])) for u in d['units']]
    segments=json.loads((folder/'input.json').read_text())['segments']
    graph_realign.OUT=out
    words,n=graph_realign.align_words(pcm,segments,turns,d['overlaps'])
    if [w['text'] for w in words]!=[t for s in segments for t in s['text'].split()]:raise ValueError('text mismatch')
    save(out/'words.json',dict(words=words,aligned=n,seconds=time.monotonic()-start,peak_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss))

if __name__=='__main__':
    failed=False
    for name in sys.argv[1:]:
        if not name.isalnum():raise ValueError('invalid id')
        try:run(Path('/input')/name)
        except Exception:
            failed=True
            traceback.print_exc()
    sys.exit(int(failed))
