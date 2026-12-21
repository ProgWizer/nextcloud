"""Offline replay on private copies, with frozen policies and bounded resources."""
import difflib,json,re,resource,subprocess,time
from pathlib import Path
import numpy as np
import onnxruntime as ort
from diarization_v4 import Turn,owner

OUT=Path('/results');ROOT=Path('/opt/meetingbot-speaker-v2');RATE=16000
OPTIONS=ort.SessionOptions();OPTIONS.intra_op_num_threads=1;OPTIONS.inter_op_num_threads=1
OPTIONS.enable_cpu_mem_arena=False;OPTIONS.enable_mem_pattern=False
def progress(**value):(OUT/'progress.json').write_text(json.dumps(value))
def align_words(pcm,segments,turns,overlaps):
    import onnx_asr
    from ctc_word_alignment import align,normalized_word
    adapter=None;words=[];aligned=0
    def label(a,b):
        if b>a and sum(max(0,min(b,y)-max(a,x)) for x,y in overlaps)/(b-a)>=.20:return 'Несколько спикеров'
        return owner(a,b,turns)
    for index,s in enumerate(segments):
        texts=s['text'].split();n=len(texts)
        if not n:continue
        a,b=float(s['start']),max(float(s['end']),s['start']+.05)
        whole=label(a,b)
        if whole=='Несколько спикеров':whole=None
        row=[dict(text=text,start=a+(b-a)*i/n,end=a+(b-a)*(i+1)/n,aligned=False,speaker=whole) for i,text in enumerate(texts)]
        # No alignment inference is necessary when the whole source is one clean voice.
        if whole is None and b-a<=35:
            normalized=[normalized_word(t) for t in texts]
            if all(normalized):
                if adapter is None:adapter=onnx_asr.load_model('gigaam-v3-ctc',path=str(ROOT/'ctc'),quantization='int8',sess_options=OPTIONS,providers=['CPUExecutionProvider'])
                asr=adapter.asr;vocab=asr._vocab;dictionary={v:k for k,v in vocab.items()}
                lo=max(0,a-.35);hi=min(len(pcm)/RATE,b+.65)
                audio=np.asarray(pcm[round(lo*RATE):round(hi*RATE)],dtype=np.float32)/32768
                features,lengths=asr._preprocessor(audio[None,:],np.array([len(audio)],dtype=np.int64));emission,count=asr._encode(features,lengths)
                p=emission[0,:int(count[0])].astype(np.float64);p-=p.max(-1,keepdims=True);p-=np.log(np.exp(p).sum(-1,keepdims=True))
                target=' '.join(normalized);ids=p.argmax(-1);greedy=''.join(vocab[int(x)] for k,x in enumerate(ids) if x!=asr._blank_idx and (k==0 or x!=ids[k-1]))
                matcher=difflib.SequenceMatcher(None,target,greedy,autojunk=False);support=np.zeros(len(target),dtype=bool)
                for block in matcher.get_matching_blocks():support[block.a:block.a+block.size]=True
                try:tokens=align(p,[dictionary[c] for c in target],asr._blank_idx)
                except ValueError:tokens=None
                if tokens and matcher.ratio()>=.70:
                    offset=0
                    for w,text in zip(row,normalized):
                        chars=tokens[offset:offset+len(text)];peaks=[t['peak'] for t in chars]
                        start=lo+chars[0]['start_frame']*.04;end=min(hi,lo+chars[-1]['end_frame']*.04)
                        score=float(np.exp(np.log(np.maximum(peaks,1e-12)).mean()))
                        if score>=.45 and min(peaks)>=.05 and support[offset:offset+len(text)].mean()>=.8 and .039<=end-start<=2.5:
                            w.update(start=start,end=end,aligned=True,speaker=label(start,end));aligned+=1
                        offset+=len(text)+1
                        # Keep the actual CTC path for weak tokens, without assigning a voice.
                        if not w['aligned'] and end>start:
                            w.update(start=start,end=end,weak_path=True)
                if any(x['start']>y['start'] for x,y in zip(row,row[1:])):
                    raise ValueError('inconsistent path within one utterance')
        words.extend(row)
        progress(stage='alignment',segment=index,total=len(segments),words=len(words),aligned=aligned)
    return words,sum(w["aligned"] for w in words)


def replay(key):
    from run_diarization_v4 import parse
    global OUT
    root=Path('/input')
    OUT=Path('/results')/key
    OUT.mkdir(exist_ok=True)
    t=time.monotonic()
    graph=json.loads((root/'graphfive1'/key/'graph.json').read_text())
    old=json.loads((root/'graphfive1'/key/'words.json').read_text())['words']
    segments=parse(json.loads((root/key/'input.json').read_text())['raw_text'])
    turns=[Turn(u['start'],u['end'],'Голос '+str(1+u['group'])) for u in graph['units']]
    subprocess.run(['ffmpeg','-nostdin','-v','error','-y','-threads','1','-i',str(root/key/'source.webm'),'-vn','-ar','16000','-ac','1','-f','s16le','/tmp/audio.raw'],timeout=240,check=True)
    pcm=np.memmap('/tmp/audio.raw',dtype='<i2',mode='r')
    todo=[];spans=[];offset=0
    for s in segments:
        end=offset+len(s['text'].split())
        if all(not w['speaker'] and not w['aligned'] for w in old[offset:end]):
            todo.append(s);spans.append((offset,end))
        offset=end
    words,_=align_words(pcm,todo,turns,graph['overlaps'])
    offset=0
    for a,b in spans:
        old[a:b]=words[offset:offset+b-a];offset+=b-a
    if [w['text'] for w in old]!=[word for s in segments for word in s['text'].split()]:raise ValueError('text mismatch')
    result=dict(words=old,aligned=sum(w['aligned'] for w in old),seconds=time.monotonic()-t,peak_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    (OUT/'realigned.json').write_text(json.dumps(result))
    print(key,len(todo),result['aligned'],result['seconds'],flush=True)

if __name__=='__main__':
    import sys
    for key in sys.argv[1:]:
        if not key.isalnum():raise ValueError('invalid identifier')
        replay(key)
