"""Meeting-local evidence only. Weak matches never change acoustic assignments."""
from graph_review import suggest,anchors
from collections import Counter

def assess(units,ocr,live):
    levels={}
    for source,votes in [('screen',ocr),('telemost',live)]:
        if not votes:continue
        strong,durations=suggest(units,votes)
        shifted=[anchors(units,votes,i)[1] for i in (-1,1)]
        for group,counts in durations.items():
            name,secs=counts.most_common(1)[0]
            ratio=secs/sum(counts.values())
            stable=all(group in d and d[group].most_common(1)[0][0]==name for d in shifted)
            if secs<2 or ratio<.55:continue
            tier='high' if group in strong else 'medium' if stable and secs>5 and ratio>=.75 else 'low'
            prev=levels.get(group)
            def compatible(first,second):
                a,b=first.casefold().split(),second.casefold().split()
                return len(a)==len(b)==2 and a[0]==b[0] and (a[1]==b[1] or
                        (a[1].endswith('.') or b[1].endswith('.')) and a[1][0]==b[1][0])
            if prev and prev['name']!=name and not compatible(prev['name'],name):
                # A conflict may indicate two people merged in the same cluster.
                if tier=='low' and prev['tier']=='high':continue
                if prev['tier']!='low' or tier!='high':tier='low'
            elif prev and prev['tier']=='high' and tier!='high':continue
            levels[group]=dict(name=name,tier=tier,source=source,seconds=secs)
    repetitions=Counter(v['name'] for v in levels.values())
    for item in levels.values():
        if repetitions[item['name']]>1:item['tier']='low'
    return levels
