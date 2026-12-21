"""Bounded CTC Viterbi alignment; original words are never rewritten."""
import re
import numpy as np

def normalized_word(text):
    text=text.lower().replace('ё','е')
    if re.search(r'[a-z0-9]',text):return None
    result=''.join(re.findall('[а-я]',text))
    return result or None

def align(log_probs,tokens,blank):
    frames,classes=log_probs.shape;tokens=np.asarray(tokens,dtype=int)
    if not len(tokens) or np.any(tokens==blank) or np.any(tokens<0) or np.any(tokens>=classes):raise ValueError('Invalid transcript tokens')
    minimum=len(tokens)+int(np.sum(tokens[1:]==tokens[:-1]))
    if frames<minimum:raise ValueError('Too few frames for transcript')
    states=np.full(2*len(tokens)+1,blank,dtype=int);states[1::2]=tokens
    skip=np.zeros(len(states),dtype=bool);skip[2:]=(states[2:]!=blank)&(states[2:]!=states[:-2])
    previous=np.full(len(states),-np.inf,dtype=np.float64)
    previous[0]=log_probs[0,blank];previous[1]=log_probs[0,tokens[0]]
    back=np.zeros((frames,len(states)),dtype=np.uint8)
    for t in range(1,frames):
        one=np.r_[-np.inf,previous[:-1]];two=np.r_[-np.inf,-np.inf,previous[:-2]];two[~skip]=-np.inf
        choices=np.stack([previous,one,two]);steps=choices.argmax(axis=0)
        previous=choices[steps,np.arange(len(states))]+log_probs[t,states];back[t]=steps
    state=len(states)-1 if previous[-1]>=previous[-2] else len(states)-2
    if not np.isfinite(previous[state]):raise ValueError('No complete alignment path')
    path=np.empty(frames,dtype=int)
    for t in range(frames-1,-1,-1):path[t]=state;state-=int(back[t,state])
    result=[]
    for i,token in enumerate(tokens):
        positions=np.flatnonzero(path==2*i+1)
        if not len(positions):raise ValueError('Transcript token was not aligned')
        result.append({'start_frame':int(positions[0]),'end_frame':int(positions[-1]+1),'peak':float(np.exp(log_probs[positions,token].max()))})
    return result
