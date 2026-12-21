"""Run one private voice job. No network, publication or credentials."""
import json,subprocess,sys,resource,time
from pathlib import Path
import numpy as np
from graph_rings import replay
from graph_review import caption_votes,consensus,suggest,synchronize
from voice_ocr import templates
from voice_time import display_groups
from voice_spool import digest,write
from graph_batch import run
from diarization_v4 import paragraphs

def clock(path):
    cmd=['ffprobe','-v','error','-select_streams','a:0','-show_entries','stream=sample_rate:frame=pts_time,nb_samples','-of','json',str(path)]
    data=json.loads(subprocess.check_output(cmd,timeout=240))
    rate=int(data['streams'][0]['sample_rate'])
    samples=0;marks=[];last=-1
    for frame in data['frames']:
        t=samples/rate
        if t>=last+1:
            marks.append([t,float(frame['pts_time'])]);last=t
        samples+=frame['nb_samples']
    return dict(marks=marks,duration=samples/rate)

def finish(segments,words,graph,votes):
    names,_=suggest(graph['units'],votes)
    words=consensus(words,graph['units'],graph['overlaps'],votes,names,segments)
    for w in words:
        who=names.get(w['speaker'])
        j=int(w['start']+w['end'])
        if who and votes.get(j) and votes[j]!=who and votes.get(j-1)==votes[j]==votes.get(j+1):
            w.update(speaker=None,inferred=False)
    rows=paragraphs(words)
    text=' '.join(s['text'] for s in segments).split()
    if not text or text!=' '.join(r['text'] for r in rows).split():raise ValueError('text mismatch')
    pos=0
    for row in rows:
        stop=pos+row['words']
        row['start']=min(w['start'] for w in words[pos:stop])
        row['approx']=any(w.get('inferred') or not w['aligned'] for w in words[pos:stop])
        pos=stop
        del row['text']
    groups=display_groups(rows)
    flat=[]
    for i,group in enumerate(groups):
        for row in group['parts']:
            flat.append(dict(row,start=group['start'],end=group['end'],block=i))
    return dict(state='ready',word_hash=digest(' '.join(text)),names=names,rows=flat,
                unknown=sum(not w['speaker'] for w in words),total=len(words))

if __name__=='__main__':
    folder=Path(sys.argv[1])
    payload=json.loads((folder/'input.json').read_text())
    root=Path('/tmp')/folder.name
    run(folder)
    g=json.loads((root/'graph.json').read_text())
    words=json.loads((root/'words.json').read_text())['words']
    path=folder/'source.webm'
    votes={}
    try:
        replay(path)
        with np.load(Path('/tmp')/(folder.name+'.npz'),allow_pickle=False) as a:
            frames,samples=a['frames'],a['samples']
            votes=synchronize(caption_votes(frames,samples,templates(path,frames,samples)),clock(path))
    except Exception as e:
        print('Video unavailable',type(e).__name__,flush=True)
    data=finish(payload['segments'],words,g,votes)
    try:
        from voice_confidence import assess
        cache=payload.get('live_cache') or {}
        events=payload.get('events') or []
        if events:
            labels=list(dict.fromkeys(n for _,n in events))[:250]
            ids={n:i for i,n in enumerate(labels)}
            cache=dict(labels=labels,ticks=[[t,ids[n]] for t,n in events if n in ids])
        live={}
        if cache:
            live=synchronize({t:cache['labels'][i] for t,i in cache['ticks']},clock(path))
            if len(json.dumps(cache))<600000:data['live_cache']=cache
        levels=assess(g['units'],votes,live)
        data['confidence']=levels
        data['names']={key:r['name'] for key,r in levels.items() if r['tier']!='low'}
    except Exception as exc:
        print('Optional speaker evidence unavailable',type(exc).__name__,flush=True)
    data.update(acoustic28=g.get("acoustic28",{}),sha=payload['sha'],peak_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    write(Path('/tmp/final.json'),data)
