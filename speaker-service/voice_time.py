"""Group overlapping timestamps in one visible interval. Never reorder or retime words."""
import math
def display_groups(rows):
    groups=[]
    for row in rows:
        a,b=row['start'],row['end']
        if not (math.isfinite(a) and math.isfinite(b) and 0<=a<=b):raise ValueError('invalid timing')
        group=dict(start=a,end=b,parts=[row])
        while groups and groups[-1]['end']>group['start']:
            previous=groups.pop()
            group=dict(start=min(previous['start'],group['start']),end=max(previous['end'],group['end']),parts=previous['parts']+group['parts'])
        groups.append(group)
    return groups
