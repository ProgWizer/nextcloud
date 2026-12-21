"""Read only captions inside active Telemost tiles. No enrollment across calls."""
import subprocess,re,collections
import numpy as np
from graph_rings import BOX

def read_caption(path,frame,box):
    x,y,_,h=BOX[box]
    vf=f'crop=iw*0.15:ih*0.045:iw*{x-48}/640:ih*{y+h-16}/360,scale=384:64:flags=lanczos,format=gray,negate'
    raw=subprocess.check_output(['ffmpeg','-nostdin','-v','error','-ss',str(frame*.5+.25),'-threads','1','-i',str(path),'-frames:v','1','-vf',vf,'-f','image2pipe','-vcodec','pgm','pipe:1'],timeout=12,stderr=subprocess.DEVNULL)
    if not raw:return ''
    s=subprocess.check_output(['tesseract','stdin','stdout','-l','rus','--psm','7'],input=raw,timeout=6,stderr=subprocess.DEVNULL).decode()
    text=' '.join(s.strip(' |\n—').split())
    if not re.fullmatch(r'[А-ЯЁ][а-яё-]{1,24} [А-ЯЁ](?:\.|[а-яё-]{1,28})',text):return ''
    return text

def templates(path,frames,samples):
    if not len(frames):return {}
    x=np.unpackbits(samples,axis=1).astype('f')
    n=x.sum(1);centers=[]
    for i in np.random.default_rng(42).permutation(len(x))[:5000]:
        if n[i]<18 or n[i]>285:continue
        if centers and (2*(x[centers]*x[i]).sum(1)/(n[centers]+n[i])).max()>.74:continue
        centers.append(i)
        if len(centers)==80:break
    if not centers:return {}
    index=np.asarray(centers)
    scores=2*(x@x[index].T)/(n[index]+n[:,None])
    ids=scores.argmax(1)
    result=collections.defaultdict(list)
    for j in np.argsort(-np.bincount(ids))[:22]:
        pool=np.flatnonzero((ids==j)&(scores[:,j]>.78))
        if len(pool)<5:continue
        readings=collections.defaultdict(list)
        used=[]
        for i in pool[np.argsort(-scores[pool,j])]:
            frame,box,_=frames[i]
            if any(abs(t-frame)<4 for t in used):continue
            used.append(frame)
            try:name=read_caption(path,frame,box)
            except subprocess.SubprocessError:continue
            if name:readings[name].append(int(i))
            if len(used)>=3:break
        if len(readings)==1:
            name,indices=next(iter(readings.items()))
            if len(indices)>=2:result[name].extend(indices)
    return dict(result)
