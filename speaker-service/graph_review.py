"""Conservative copy-only attribution. No voice profiles cross meeting boundaries."""
from collections import Counter, defaultdict
import numpy as np

def caption_votes(frames, samples, templates):
    # Manual reading of selected display captions is required per recording.
    # Position is never an ID. Compare only simultaneous caption pixels.
    x=np.unpackbits(samples,axis=1).astype('f')
    norm=x.sum(1)
    names=list(templates)
    if len(names)<2:return {}
    scores=[]
    for name in names:
        indices=templates[name]
        denom=norm[:,None]+norm[indices]
        scores.append((2*(x@x[indices].T)/np.maximum(denom,1)).max(1))
    s=np.stack(scores,axis=1)
    votes={}
    for i,(frame,_,active) in enumerate(frames):
        if active!=1 or norm[i]<18 or norm[i]>285:continue
        a,b=np.argsort(s[i])[-2:]
        if s[i,b]>=.78 and s[i,b]-s[i,a]>=.15:votes[int(frame)]=names[b]
    return votes

def anchors(units,votes,offset=0):
    durations=defaultdict(Counter)
    examples=defaultdict(Counter)
    for u in units:
        # Keep interior samples only, drop simultaneous and unknown borders.
        ticks=range(int(u['start']*2),int(u['end']*2)+1)
        audible=[j for j in ticks if u['start']+.25<=j*.5+.25<=u['end']-.25]
        hits=Counter(votes[j+offset] for j in audible if j+offset in votes)
        if len(hits)!=1 or sum(hits.values())<max(2,len(audible)*.6):continue
        key='Голос '+str(u['group']+1)
        name,count=hits.most_common(1)[0]
        durations[key][name]+=count/2
        examples[key][name]+=1
    chosen={}
    for key,c in durations.items():
        name,sec=c.most_common(1)[0]
        if sec>=6 and examples[key][name]>=3 and sec>=.85*sum(c.values()):
            chosen[key]=name
    return {k:v for k,v in chosen.items() if list(chosen.values()).count(v)==1},dict(durations)

def suggest(units,votes):
    views=[anchors(units,votes,offset) for offset in (-1,0,1)]
    return {k:v for k,v in views[1][0].items() if all(view[0].get(k)==v for view in views)},views[1][1]

def refine(words,units,overlap):
    result=[dict(w) for w in words]
    # No interpolation across source utterances, speaker changes or overlap.
    for i,w in enumerate(words):
        if i==0 or i+1==len(words) or w['speaker']:continue
        left,right=words[i-1],words[i+1]
        if not (left['speaker'] or '').startswith('Голос ') or left['speaker']!=right['speaker']:continue
        if not (left['aligned'] and right['aligned']):continue
        a,b=left['end'],right['start']
        if not (0<b-a<=.65 and a<=w['start']<w['end']<=b):continue
        if any(x<b and y>a for x,y in overlap):continue
        if not any(u['start']<=a and u['end']>=b and 'Голос '+str(1+u['group'])==left['speaker'] for u in units):continue
        result[i].update(speaker=left['speaker'],inferred=True)
    return result

def consensus(words, units, overlaps, votes, names, segments):
    """Recover holes only inside one source segment with supporting video/audio."""
    out=[]
    offset=0
    for seg in segments:
        end=offset+len(seg['text'].split())
        out.extend(refine(words[offset:end],units,overlaps))
        start=offset
        while start<end:
            if words[start]['speaker']:
                start+=1
                continue
            stop=start+1
            while stop<end and not words[stop]['speaker']:stop+=1
            left=words[start-1] if start>offset else None
            right=words[stop] if stop<end else None
            a=left['end'] if left else seg['start']
            b=right['start'] if right else seg['end']
            start0=start;start=stop
            if b<=a or b-a>35 or any(x<b and y>a for x,y in overlaps):continue
            sources={w['speaker'] for w in (left,right) if w}
            for u in units:
                if min(b,u['end'])-max(a,u['start'])>.04:
                    sources.add('Голос '+str(1+u['group']))
            if len(sources)!=1:continue
            voice=next(iter(sources))
            if voice not in names:continue
            if left and left['speaker']!=voice or right and right['speaker']!=voice:continue
            # Only a single matching tile across the gap, no different name nearby.
            ticks=[j for j in range(int(2*a)-1,int(2*b)+2) if a-.25<=j*.5+.25<=b+.25]
            observed=[votes[j] for j in ticks if j in votes]
            if set(observed)!={names[voice]} or len(observed)<max(2,.7*len(ticks)):continue
            duration=sum(max(0,min(b,u['end'])-max(a,u['start'])) for u in units)
            if duration<.7*(b-a) and not (left and right and b-a<=.8):continue
            for w in out[start0:stop]:
                if not w['speaker']:w.update(speaker=voice,inferred=True)
        offset=end
    if offset!=len(out):raise ValueError('word boundary mismatch')
    return out

def synchronize(votes,clock):
    """Use decoded sample time -> source packet time, never tune to predicted names."""
    marks=np.asarray(clock['marks'],dtype=float)
    if marks.ndim!=2 or len(marks)<2 or marks.shape[1]!=2 or not np.isfinite(marks).all() or (np.diff(marks,axis=0)<=0).any():
        raise ValueError('invalid audio clock')
    ticks=np.arange(int(2*clock['duration']))
    delta=marks[:,1]-marks[:,0]
    mapped=ticks+np.rint(2*np.interp(ticks*.5+.25,marks[:,0],delta)).astype(int)
    return {int(i):votes[j] for i,j in enumerate(mapped) if j in votes}
