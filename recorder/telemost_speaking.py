"""Passive meeting-only samples. Never click, record chat or retain the roster."""
import json,os,time

SAMPLE=r"""(() => {
 if(['https://telemost.yandex.ru','https://telemost.360.yandex.ru'].includes(location.origin)){
  const queue=[];

  function sample(){
   if(!document.documentElement)return;
   const audio=new Map();
   try{
    for(const pc of window.__meetingRtc||[]){
     if(pc.connectionState!=='connected')continue;
     for(const receiver of pc.getReceivers()){
      if(receiver.track?.kind!=='audio'||receiver.track.muted||receiver.track.readyState!=='live')continue;
      const sources=receiver.getSynchronizationSources?.()||[];
      if(sources.length===1&&typeof sources[0].audioLevel==='number'&&Math.abs(performance.now()-sources[0].timestamp)<500)
       audio.set(receiver.track.id,sources[0].audioLevel);
     }
    }
   }catch{}
   const mapped=new Map();
   const boxes='[class*="newGridItem_"],[data-participant-id],[data-testid="participant-item"],[class*="Participant_"],[class*="participantItem_"],[class*="ParticipantRow_"]';
   const label='[class*="participantName_"],[class*="ParticipantName_"],[data-testid="participant-name"],[data-test-id="participant-name"]';
   const green=s=>[...s.matchAll(/rgba?\((\d+),\s*(\d+),\s*(\d+)(?:,\s*([\d.]+))?\)/g)].some(([,r,g,b,a])=>+g>120&&+g>1.3*r&&+g>1.2*b&&(a===undefined||+a>.4));
   function ring(el){
    for(const pseudo of [null,'::before','::after']){
     const css=getComputedStyle(el,pseudo);
     if(css.visibility==='hidden'||css.display==='none'||+css.opacity<.45||pseudo&&css.content==='none')continue;
     if(parseFloat(css.borderTopWidth)>0&&green(css.borderTopColor)&&green(css.borderBottomColor)&&parseFloat(css.borderBottomWidth)>0||
        parseFloat(css.outlineWidth)>0&&green(css.outlineColor)||green(css.boxShadow))return true;
    }
    return false;
   }
   const hits=new Set(),seen=new Set(),duplicates=new Set();
   for(const node of [...document.querySelectorAll(label)].slice(0,100)){
    const tile=node.closest('[class*="newGridItem_"]')||node.closest(boxes);
    if(!tile||tile.closest('[class*="selfView_"],[data-self="true"]'))continue;
    const name=node.textContent.trim().replace(/\s+/g,' ');
    if(!name||name.length>80||/^Транскрибатор/i.test(name))continue;
    if(audio.size>=2){
     const track=tile.getAttribute('data-audio-track-id');
     if(track&&audio.has(track))mapped.set(track,mapped.has(track)&&mapped.get(track)!==name?null:name);
     for(const el of tile.querySelectorAll('audio,video')){
      const tracks=el.srcObject?.getAudioTracks?.()||[];
      if(tracks.length===1&&audio.has(tracks[0].id)){
       const id=tracks[0].id;
       mapped.set(id,mapped.has(id)&&mapped.get(id)!==name?null:name);
      }
     }
    }
    const category=tile.matches('[class*="newGridItem_"]')?'tile':'list';
    if(seen.has(category+name))duplicates.add(name);
    seen.add(category+name);
    const marker='[data-speaking="true"],[data-is-speaking="true"],[data-active-speaker="true"],[aria-label="Говорит" i],[aria-label="Speaking" i],[class^="speaking_" i],[class*=" speaking_" i],[class^="activeSpeaker_" i],[class*=" activeSpeaker_" i]';
    const explicit=tile.matches(marker)||tile.querySelector(marker);
    if(explicit||tile.getClientRects().length&&[tile,...tile.querySelectorAll('[class*="border" i],[class*="ring_" i],[class*="Participant_"],[class*="outline" i]')].slice(0,6).some(ring))hits.add(name);
   }
   if(new Set([...mapped.values()].filter(Boolean)).size>=2){
    for(const [id,name] of mapped)if(name&&audio.get(id)>.025)hits.add(name);
   }
   queue.push([Date.now(),hits.size===1&&!duplicates.has([...hits][0])?[...hits][0]:null]);
   if(queue.length>6)queue.shift();
   document.documentElement.setAttribute('data-meeting-speaking',JSON.stringify(queue));
  }
  setInterval(()=>{try{sample()}catch{}},500);
 }
})()"""

class SpeakerLog:
    def __init__(self,run):
        self.path=run/'speaker-events.jsonl'
        self.start=time.monotonic()
        self.last=-1
        self.lines=[]

    def observe(self,frame):
        try:
            raw=frame.locator('html').get_attribute('data-meeting-speaking',timeout=200)
            if not raw or len(raw)>5000:return
            rows=json.loads(raw)
            now=time.monotonic()-self.start
            if not rows:return
            lines=[]
            for stamp,name in rows[:6]:
                lag=time.time()*1000-stamp
                if not 0<=lag<3500:continue
                tick=round((now-lag/1000)*2)
                if tick<=self.last or tick>30000:continue
                self.last=tick
                if isinstance(name,str) and 0<len(name)<=80 and name.isprintable():
                    lines.append(json.dumps([tick,name],ensure_ascii=False)+'\n')
            self.lines.extend(lines)
        except Exception:return

    def finish(self):
        try:
            if self.lines:
                fd=os.open(self.path,os.O_EXCL|os.O_CREAT|os.O_WRONLY|os.O_NOFOLLOW,0o660)
                with os.fdopen(fd,'a',encoding='utf8') as f:
                    os.fchmod(fd,0o660)
                    f.writelines(self.lines)
        except Exception:
            # Browser navigated or the optional signal is unavailable.
            return
