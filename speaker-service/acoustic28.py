"""Only aggregate cosine scores leave the offline worker."""
def acoustic(vectors,labels,units,overlaps):
    import numpy as np
    y=np.asarray(labels)
    groups=sorted(set(map(int,y)))
    if len(groups)>32:return {}
    scores=[]
    for matrix in map(np.stack,zip(*vectors)):
        centers=np.stack([matrix[y==i].mean(0) for i in groups])
        centers/=np.maximum(np.linalg.norm(centers,axis=1,keepdims=True),1e-8)
        scores.append((centers@centers.T).round(4).tolist())
    return dict(groups=groups,scores=scores,turns=[[u['start'],u['end'],int(i)] for u,i in zip(units,y)],overlaps=overlaps)
