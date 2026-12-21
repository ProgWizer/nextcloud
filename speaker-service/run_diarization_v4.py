"""Offline replay on private copies, with frozen policies and bounded resources."""
import collections,difflib,hashlib,json,math,re,resource,subprocess,time,wave
from pathlib import Path
import numpy as np
import onnxruntime as ort
import sherpa_onnx
from diarization_v4 import Turn,owner,paragraphs,quality,group_vectors,extend_groups
from acoustic_turn_units import boundary_events,consensus_boundaries

OUT=Path('/results');ROOT=Path('/opt/meetingbot-speaker-v2');RATE=16000
OPTIONS=ort.SessionOptions();OPTIONS.intra_op_num_threads=1;OPTIONS.inter_op_num_threads=1
OPTIONS.enable_cpu_mem_arena=False;OPTIONS.enable_mem_pattern=False
def progress(**value):(OUT/'progress.json').write_text(json.dumps(value))
def parse(text):
    result=[]
    def clock(s):return sum(int(v)*m for v,m in zip(s.split(':'),(3600,60,1)))
    for line in text.splitlines():
        m=re.match(r'^- \*\*(\d+:\d+:\d+)[–—-](\d+:\d+:\d+)\*\* (.*)$',line)
        if m:
            label,_,body=m[3].partition(':')
            result.append(dict(start=clock(m[1]),end=clock(m[2]),text=body.strip(),speaker=label))
    return result

def speech_units(pcm):
    duration=len(pcm)/RATE;size=math.ceil(duration/.02)+1
    votes=np.zeros(size,dtype=np.int16);speech=np.zeros(size,dtype=np.int16);overlap=np.zeros(size,dtype=np.int16)
    events=[]
    session=ort.InferenceSession('/opt/meetingbot-diarization/segmentation.onnx',OPTIONS,providers=['CPUExecutionProvider'])
    begins=sorted(set([float(x) for x in np.arange(0,max(0,duration-10)+.001,5)]+[max(0,duration-10)]))
    for j,begin in enumerate(begins):
        a=np.asarray(pcm[round(begin*RATE):round(begin*RATE)+160000],dtype=np.float32)/32768
        if len(a)<160000:a=np.pad(a,(0,160000-len(a)))
        raw=session.run(None,{session.get_inputs()[0].name:a[None,None,:]})[0][0]
        labels=raw.argmax(-1);times=begin+(np.arange(len(labels))*270+991/2)/RATE
        # Local powerset IDs are used only for speech/overlap and change points.
        events.extend(boundary_events(times,labels,begin))
        indices=np.arange(max(0,math.ceil((times[0]+.10)/.02)),min(size,math.floor((times[-1]-.10)/.02)))
        chosen=labels[np.minimum(np.searchsorted(times,indices*.02),len(labels)-1)]
        votes[indices]+=1;speech[indices]+=(chosen>0);overlap[indices]+=(chosen>=4)
        if j%50==0:progress(stage='segmentation',window=j,total=len(begins))
    clean=(votes>0)&(speech/np.maximum(votes,1)>=.5)&(overlap/np.maximum(votes,1)<.5)
    cuts=consensus_boundaries(events);units=[];start=None
    for i,yes in enumerate(np.r_[clean,False]):
        if yes and start is None:start=i*.02
        elif not yes and start is not None:
            end=min(i*.02,duration);points=[start]+[x for x in cuts if start+.1<x<end-.1]+[end]
            for a,b in zip(points,points[1:]):
                # Long segments produce several independent embedding observations.
                for lo in np.arange(a,b,5):
                    hi=min(b,float(lo)+5)
                    if hi-lo>=1.2:units.append(dict(start=float(lo),end=hi))
            start=None
    overlap_mask=(votes>0)&(overlap/np.maximum(votes,1)>=.5)
    overlaps=[];start=None
    for i,yes in enumerate(np.r_[overlap_mask,False]):
        if yes and start is None:start=i*.02
        elif not yes and start is not None:overlaps.append((start,min(i*.02,duration)));start=None
    return units,overlaps,{'grid_seconds':.02,'overlap_seconds':float(np.sum(overlap_mask)*.02)}

def vectors_for(pcm,units):
    extractors=[sherpa_onnx.SpeakerEmbeddingExtractor(sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(ROOT/name),num_threads=1,provider='cpu')) for name in ['campplus.onnx','resnet.onnx']]
    vectors=[];good=[]
    for j,unit in enumerate(units):
        a,b=unit['start'],unit['end'];length=min(3,b-a);row=[]
        for extractor in extractors:
            stream=extractor.create_stream();lo=(a+b-length)/2
            audio=np.asarray(pcm[round(lo*RATE):round((lo+length)*RATE)],dtype=np.float32)/32768
            stream.accept_waveform(sample_rate=RATE,waveform=np.ascontiguousarray(audio));stream.input_finished()
            if not extractor.is_ready(stream):break
            v=np.asarray(extractor.compute(stream),dtype=np.float32);norm=np.linalg.norm(v)
            if not np.isfinite(v).all() or norm<=0:break
            row.append(v/norm)
        if len(row)==2:vectors.append(row);good.append(unit)
        if j%50==0:progress(stage='embeddings',unit=j,total=len(units))
    return vectors,good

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
                # Reject cross-order partial alignments, preserving original utterance order.
                if any(x['start']>y['start'] for x,y in zip(row,row[1:])):
                    row=[dict(text=text,start=a+(b-a)*i/n,end=a+(b-a)*(i+1)/n,aligned=False,speaker=None) for i,text in enumerate(texts)]
        words.extend(row)
        progress(stage='alignment',segment=index,total=len(segments),words=len(words),aligned=aligned)
    return words,aligned

def main():
    folders=[p for p in Path('/input').iterdir() if (p/'input.json').is_file()]
    for folder in sorted(folders,key=lambda p:(p/'source.webm').stat().st_size):
        if not (folder/'input.json').is_file():continue
        result=OUT/folder.name;result.mkdir(exist_ok=True)
        if (result/'summary.json').exists():continue
        started=time.monotonic();data=json.loads((folder/'input.json').read_text());segments=parse(data['raw_text'])
        progress(stage='decode',material=folder.name)
        wav=Path('/tmp/audio.wav')
        subprocess.run(['ffmpeg','-nostdin','-v','error','-threads','1','-i',str(folder/'source.webm'),'-vn','-map','0:a:0','-ac','1','-ar','16000','-c:a','pcm_s16le','-y',str(wav)],check=True,timeout=240)
        with wave.open(str(wav),'rb') as f:offset=f._file.file.tell();frames=f.getnframes();prefix=f.readframes(16)
        pcm=np.memmap(wav,dtype='<i2',mode='r',offset=offset,shape=(frames,))
        assert pcm[:16].tobytes()==prefix,'PCM offset mismatch'
        units,overlaps,acoustic=speech_units(pcm);vectors,good=vectors_for(pcm,units)
        # All policies are frozen before processing these recordings; no best-of-grid selection.
        comparisons=[];turns=[]
        for threshold in [.40,.48,.56]:
            groups,stats=group_vectors(vectors,good,threshold)
            comparisons.append(stats)
            if threshold==.48:
                groups,extensions=extend_groups(vectors,groups)
                turns=[Turn(good[i]['start'],good[i]['end'],'Голос '+str(k)) for k,ids in enumerate(groups,1) for i in ids]
                group_count=len(groups)
        words,aligned=align_words(pcm,segments,turns,overlaps);rows=paragraphs(words)
        counts=collections.Counter(w['speaker'] or 'Спикер не определён' for w in words)
        unknown=counts['Спикер не определён'];gate=quality(segments,rows,group_count,unknown)
        summary={'material_id':folder.name,'title':data['source_name'],'words':len(words),'unknown_words':unknown,'speaker_words':dict(counts),'voice_groups':group_count,'extended_units':extensions,'aligned_boundary_words':aligned,'paragraphs':len(rows),'clustering_comparison':comparisons,'acoustic':acoustic,'quality':gate,'seconds':round(time.monotonic()-started,1),'peak_rss_mb':round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024,1),'word_timing_is_estimated_unless_aligned':True,'identity_accuracy_measured':False}
        (result/'transcript.json').write_text(json.dumps(rows,ensure_ascii=False));(result/'summary.json').write_text(json.dumps(summary,ensure_ascii=False));print(json.dumps(summary,ensure_ascii=False),flush=True)
        del pcm;wav.unlink()
    progress(stage='done')
if __name__=='__main__':main()
