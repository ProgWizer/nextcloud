"""Copy-only speaker attribution. Sequential voices are not overlapping speech."""
from collections import defaultdict
from dataclasses import dataclass
import math

@dataclass(frozen=True)
class Turn:
    start: float
    end: float
    speaker: str

def evidence(start,end,turns):
    """Union durations per voice; separately measure simultaneous distinct voices."""
    events=[]
    for t in turns:
        a,b=max(start,t.start),min(end,t.end)
        if b>a:events.extend([(a,1,t.speaker),(b,-1,t.speaker)])
    active=defaultdict(int);coverage=defaultdict(float);overlap=voiced=0.;last=start
    for at,kind,person in sorted(events):
        dt=at-last;people=[p for p,n in active.items() if n>0]
        if people:voiced+=dt
        if len(people)>1:overlap+=dt
        for p in people:coverage[p]+=dt
        active[person]+=kind;last=at
    return dict(coverage),voiced,overlap

def owner(start,end,turns,min_coverage=.65):
    if not(math.isfinite(start) and math.isfinite(end) and end>start):return None
    coverage,voiced,overlap=evidence(start,end,turns)
    if not coverage or voiced/(end-start)<min_coverage:return None
    if overlap/(end-start)>=.20:return 'Несколько спикеров'
    ranked=sorted(coverage,key=coverage.get,reverse=True)
    # A whole fragment spanning two consecutive speakers cannot get one owner.
    if len(ranked)>1 and coverage[ranked[1]]>voiced*.10:return None
    return ranked[0] if coverage[ranked[0]]>=voiced*.90 else None

def paragraphs(words,gap=1.5,max_words=75):
    """Keep every token, join a stable voice into readable utterances."""
    out=[];row=[]
    for w in words:
        if row and (row[-1]['speaker']!=w['speaker'] or w['start']-row[-1]['end']>gap or
                    len(row)>=max_words and row[-1]['text'].endswith(('.', '!', '?'))):
            out.append(row);row=[]
        row.append(w)
    if row:out.append(row)
    return [{'start':r[0]['start'],'end':max(w['end'] for w in r),
             'speaker':r[0]['speaker'] or 'Спикер не определён',
             'text':' '.join(w['text'] for w in r),'words':len(r)} for r in out]

def group_vectors(vectors,intervals,threshold=.48):
    """Two independent embedding spaces; average-link, fixed threshold, no headcount."""
    import numpy as np
    if len(vectors)<2:return [],{'groups':0,'unassigned':len(vectors)}
    matrices=[]
    for model in range(2):
        a=np.stack([v[model] for v in vectors]);a/=np.linalg.norm(a,axis=1,keepdims=True)
        matrices.append(a@a.T)
    # A join must be supported by both models, not just their average.
    distance=np.clip(1-np.minimum(*matrices),0,2);np.fill_diagonal(distance,np.inf)
    members={i:[i] for i in range(len(vectors))}
    while len(members)>1:
        i,j=np.unravel_index(np.argmin(distance),distance.shape)
        if distance[i,j]>threshold:break
        ni,nj=len(members[i]),len(members[j])
        merged=(distance[i].copy()*ni+distance[j].copy()*nj)/(ni+nj)
        members[i].extend(members.pop(j));distance[i]=merged;distance[:,i]=merged
        distance[j,:]=np.inf;distance[:,j]=np.inf;distance[i,i]=np.inf
    groups=[]
    for ids in members.values():
        if len(ids)>=3 and sum(intervals[i]['end']-intervals[i]['start'] for i in ids)>=5:
            groups.append(ids)
    groups.sort(key=lambda ids:min(intervals[i]['start'] for i in ids))
    return groups,{'groups':len(groups),'unassigned':len(vectors)-sum(map(len,groups)),
                  'threshold':threshold,'quality_rejected':len(groups)>20}

def quality(original,paragraphs_,group_count,unknown_words):
    before=' '.join(s['text'] for s in original).split()
    after=' '.join(s['text'] for s in paragraphs_).split()
    reasons=[]
    if before!=after:reasons.append('text_changed')
    if group_count>20:reasons.append('too_many_voice_groups')
    if before and unknown_words/len(before)>.50:reasons.append('low_attribution_coverage')
    if any(not(0<=s['start']<=s['end'] and math.isfinite(s['end'])) for s in paragraphs_):reasons.append('invalid_times')
    if any(a['start']>b['start'] for a,b in zip(paragraphs_,paragraphs_[1:])):reasons.append('time_reversal')
    return {'accepted_for_review':not reasons,'reasons':reasons,'words':len(before),
            'text_preserved':before==after,'accuracy_measured':False}

def extend_groups(vectors,groups,minimum=(.40,.35),margin=.12):
    """Frozen clean cores may label another unit; new labels never update prototypes."""
    import numpy as np
    result=[list(g) for g in groups]
    if not groups:return result,0
    prototypes=[]
    for model in range(2):
        rows=[]
        for g in groups:
            v=np.mean([vectors[i][model] for i in g],axis=0);rows.append(v/np.linalg.norm(v))
        prototypes.append(np.stack(rows))
    seeded={i for g in groups for i in g};accepted=0
    for i,vector in enumerate(vectors):
        if i in seeded:continue
        chosen=[]
        for model in range(2):
            scores=prototypes[model]@vector[model];rank=np.argsort(scores)[::-1]
            second=float(scores[rank[1]]) if len(rank)>1 else -1.
            if scores[rank[0]]<minimum[model] or scores[rank[0]]-second<margin:break
            chosen.append(int(rank[0]))
        if len(chosen)==2 and chosen[0]==chosen[1]:result[chosen[0]].append(i);accepted+=1
    return result,accepted
