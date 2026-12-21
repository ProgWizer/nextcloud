"""Anonymous acoustic intervals, NOT a count of people or global speaker IDs."""
import numpy as np

def boundary_events(times,labels,window_id,min_stable=.20):
    step=float(np.median(np.diff(times)));runs=[];start=0
    for i in range(1,len(labels)+1):
        if i==len(labels) or labels[i]!=labels[start]:
            a=times[start]-step/2;b=times[i-1]+step/2;runs.append((a,b,int(labels[start])));start=i
    events=[];previous=None
    for a,b,label in runs:
        if (label==0 and b-a>=.35) or (label>=4 and b-a>=.10):
            events += [(t,window_id) for t in (a,b) if times[0]+.5<=t<=times[-1]-.5]
        if 1<=label<=3 and b-a>=min_stable:
            if previous and previous[2]!=label:
                t=(previous[1]+a)/2
                if times[0]+.5<=t<=times[-1]-.5:events.append((t,window_id))
            previous=(a,b,label)
    return events

def consensus_boundaries(events,tolerance=.30):
    clusters=[]
    for t,window in sorted(events):
        if clusters and t-clusters[-1][0][0]<=tolerance:clusters[-1].append((t,window))
        else:clusters.append([(t,window)])
    out=[]
    for cluster in clusters:
        if len({w for _,w in cluster})<2:continue
        t=float(np.median([t for t,_ in cluster]))
        if out and t-out[-1]<.25:out[-1]=(out[-1]+t)/2
        else:out.append(t)
    return out

def speech_interiors(a,b,windows):
    times=np.arange(a,b,.02);single=np.zeros(len(times),dtype=int);overlap=np.zeros(len(times),dtype=int)
    for frame_times,_,labels in windows:
        mask=(times>=frame_times[0]+.10)&(times<=frame_times[-1]-.10)
        indices=np.searchsorted(frame_times,times[mask]);indices=np.minimum(indices,len(labels)-1)
        chosen=labels[indices];single[mask]+=(chosen>=1)&(chosen<=3);overlap[mask]+=(chosen>=4)
    good=(single>=2)&(overlap==0);out=[];start=None
    for i,value in enumerate(np.r_[good,False]):
        if value and start is None:start=i
        elif not value and start is not None:
            if (i-start)*.02>=1:out.append((float(times[start]),float(times[i-1]+.02)))
            start=None
    return out
