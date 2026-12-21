"""Replay only. Retain active borders and tiny caption masks, never faces."""
import subprocess,json,time
from pathlib import Path
import numpy as np

def boxes():
    for xs,ys,w,h in [([120,220,320,420,520],[48],96,54),
                      ([116,320,524],[73,190],200,113),([218,422],[190],200,113),
                      ([198,442],[50,190],240,136),([320],[190],240,136),
                      ([162,478],[100],312,176)]:
        for x in xs:
            for y in ys:yield (x,y,w,h)
BOX=list(boxes())
def detect(frame):
    r,g,b=frame.transpose(2,0,1)
    green=(g>125)&(r<120)&(g>b*1.22)&(g>r*1.28)
    active=[]
    for i,(x,y,w,h) in enumerate(BOX):
        a,c=x-w//2,x+w//2
        end=y+h
        if not green[y-2:y+4,x-25:x+25].any():continue
        sides=[green[y-2:y+4,a+6:c-6],green[end-4:end+2,a+6:c-6],
               green[y+6:end-6,a-2:a+4],green[y+6:end-6,c-4:c+2]]
        if all(s.mean()>.10 for s in sides):active.append(i)
    return active

def caption(frame,i):
    x,y,w,h=BOX[i]
    rgb=frame[y+h-14:y+h-3,x-44:x+44].astype(np.int16)
    return (rgb.min(2)>150)&(rgb.max(2)-rgb.min(2)<45)

def replay(p):
    t=time.monotonic()
    proc=subprocess.Popen(['ffmpeg','-nostdin','-v','error','-threads','1','-i',str(p),'-an','-filter_threads','1','-vf','fps=2,scale=640:360:flags=neighbor','-f','rawvideo','-pix_fmt','rgb24','pipe:1'],stdout=subprocess.PIPE)
    frames=[];samples=[];n=0
    while True:
        buf=proc.stdout.read(640*360*3)
        if not buf:break
        frame=np.frombuffer(buf,np.uint8).reshape(360,640,3)
        active=detect(frame)
        if active:
            for i in active:
                frames.append([n,i,len(active)])
                samples.append(np.packbits(caption(frame,i)))
        n+=1
    if proc.wait()!=0:raise RuntimeError('video decode failed')
    name=p.parent.name
    np.savez('/tmp/'+name+'.npz',frames=np.asarray(frames),samples=np.asarray(samples),count=n)
    print(name,n,len(frames),round(time.monotonic()-t,1),flush=True)
if __name__=='__main__':
    for p in sorted(Path('/input').glob('*/source.webm'),key=lambda p:p.stat().st_size):replay(p)
