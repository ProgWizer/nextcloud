def refine(result,peak,protected=()):
    data=result.get('acoustic28',{})
    groups=data.get('groups',[])
    if not groups:return
    turns=data['turns']
    scores=data['scores']
    def key(i):return 'Голос '+str(i+1)
    hints=result.get('confidence',{})
    names=result.get('names',{})
    rows=result['rows']
    replace={}
    # A headcount is supporting evidence, never a hard cap.
    for a,i in enumerate(groups):
        for b in range(a+1,len(groups)):
            j=groups[b]
            x,y=key(i),key(j)
            if {x,y}.intersection(protected) or x in replace or y in replace or x in replace.values():continue
            u,v=hints.get(x,{}),hints.get(y,{})
            if not u.get('name') or u['name']!=v.get('name') or len(u['name'].split())<2:continue
            if min(u.get('seconds',0),v.get('seconds',0))<6:continue
            if min(sum(t[2]==g for t in turns) for g in (i,j))<3:continue
            if len(scores)!=2 or min(m[a][b] for m in scores)<(.68 if peak and len(groups)>peak else .8):continue
            if any(m[a][b]-max(m[c][k] for c in (a,b) for k in range(len(groups)) if k not in (a,b))<.15 for m in scores) if len(groups)>2 else False:continue
            if any(max(l[0],r[0])<min(l[1],r[1]) for l in turns if l[2]==i for r in turns if r[2]==j):continue
            replace[y]=x
            hints.pop(y,None)
            names.pop(y,None)
    for r in rows:r['speaker']=replace.get(r['speaker'],r['speaker'])
    # Never infer through overlap or across a change of speaker.
    before=[r['speaker'] for r in rows]
    for n,r in enumerate(rows):
        if r['speaker']!='Спикер не определён' or r['words']>2:continue
        s,e=r['start'],r['end']
        if e-s>.5 or any(max(s,l)<min(e,h) for l,h in data['overlaps']):continue
        nearby={replace.get(key(k),key(k)) for l,h,k in turns if l<=e+.22 and h>=s-.22}
        if len(nearby)!=1:continue
        who=nearby.pop()
        if who in protected or who not in hints:continue
        adjacent={before[t] for t in (n-1,n+1) if 0<=t<len(rows) and max(rows[t]['start'],s)-min(rows[t]['end'],e)<=.45}
        if adjacent!={who}:continue
        r.update(speaker=who,approx=True)
        result['unknown']=max(0,result['unknown']-r['words'])
