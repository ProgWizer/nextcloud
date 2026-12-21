"""Offline-only graph clustering, no identities or target speaker counts as inputs."""
import time,resource,json,subprocess
from pathlib import Path
import numpy as np
from run_diarization_v4 import speech_units,vectors_for

def cluster(vectors):
    n=len(vectors)
    if n<4: raise ValueError('Too few segments')
    x=np.concatenate([np.stack(a) for a in zip(*vectors)],axis=1)
    similarity=(x@x.T)/2
    np.fill_diagonal(similarity,-1)
    k=min(n-1,max(5,round(n**.5)))
    graph=np.zeros_like(similarity)
    index=np.argsort(-similarity)[:,:k]
    graph[np.arange(n)[:,None],index]=1
    graph=(graph+graph.T)/2
    scale=graph.sum(1)**-.5
    values,axes=np.linalg.eigh(np.eye(n)-scale[:,None]*graph*scale)
    count=int(np.argmax(np.diff(values[:21])))+1
    z=axes[:,:count]
    z/=np.maximum(np.linalg.norm(z,axis=1,keepdims=True),1e-10)
    best=np.inf
    for first in np.random.default_rng(42).permutation(n)[:12]:
        centers=[z[first]]
        for _ in range(1,count):centers.append(z[np.argmin((z@np.array(centers).T).max(1))])
        for _ in range(30):
            labels=np.argmax(z@np.array(centers).T,axis=1)
            new=np.stack([z[labels==j].mean(0) if np.any(labels==j) else centers[j] for j in range(count)])
            new/=np.maximum(np.linalg.norm(new,axis=1,keepdims=True),1e-10)
            if np.allclose(new,centers):break
            centers=new
        loss=np.sum((z-np.asarray(centers)[labels])**2)
        if loss<best:result=labels.copy();best=loss
    return result,values[:10].round(4).tolist()

if __name__=='__main__':
    t=time.monotonic()
    subprocess.run(['ffmpeg','-loglevel','error','-threads','1','-i','/input/source.webm','-vn','-ar','16000','-ac','1','-f','s16le','/tmp/audio.raw'],check=True)
    pcm=np.memmap('/tmp/audio.raw',dtype='<i2',mode='r')
    units,overlaps,stats=speech_units(pcm)
    vectors,units=vectors_for(pcm,units)
    labels,values=cluster(vectors)
    for u,l in zip(units,labels):u['group']=int(l)
    result=dict(units=units,eigenvalues=values,seconds=time.monotonic()-t,peak_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    Path('/results/graph.json').write_text(json.dumps(result))
    print(np.bincount(labels),values,result['seconds'])
