'use strict';
// Keep pending writes across tab changes. Saved corrections come from the server.
let voiceSession;
function resetVoiceSession(){voiceSession=null}

function voiceLines(text,legacy){
  const lines=text.replace(/\r/g,'').split('\n'), parts=[];
  let first=-1,last=-1;
  for(const [i,line] of lines.entries()){
    const match=line.match(/^- \*\*(\d+:\d+:\d+[–—-]\d+:\d+:\d+)\*\* (.*)$/);
    if(!match)continue;
    if(first<0)first=i;
    if(last>=0 && lines.slice(last+1,i).some(s=>s.trim()))return null;
    last=i;
    const label=legacy?match[2].match(/^(?:Спикер (?:\d+|не определён)|Несколько спикеров):\s+/)?.[0]:'';
    if(label===undefined)return null;
    parts.push({time:match[1],label,words:match[2].slice(label.length).match(/\S+/g)||[]});
  }
  return first<0?null:{parts,before:lines.slice(0,first).join('\n'),after:lines.slice(last+1).join('\n')};
}

// Project boundaries, never source text, onto the selected document.
// Anchor every segment separately so redactions cannot shift later speakers.
function voiceProjection(result,raw,selected){
  const source=voiceLines(raw,result.legacy_speakers);
  const target=selected===raw?source:voiceLines(selected,result.legacy_speakers);
  if(!source || !target || source.parts.length!==target.parts.length)return null;
  const owners=[], fragments=[];
  for(const [index,row] of result.rows.entries()){
    if(!Number.isInteger(row.words)||row.words<1||owners.length+row.words>raw.length)return null;
    for(let i=0;i<row.words;i++)owners.push(index);
  }
  let offset=0;
  function put(index,words,ambiguous=false){
    if(!words.length)return;
    const prev=fragments.at(-1);
    if(prev && prev.index===index && prev.ambiguous===ambiguous)prev.words.push(...words);
    else fragments.push({index,words,ambiguous});
  }
  for(const [i,part] of source.parts.entries()){
    const dest=target.parts[i],a=part.words,b=dest.words;
    if(part.time!==dest.time||part.label!==dest.label||!a.length||offset+a.length>owners.length)return null;
    let left=0,right=0;
    while(left<Math.min(a.length,b.length)&&a[left]===b[left])left++;
    while(right<Math.min(a.length,b.length)-left&&a.at(-1-right)===b.at(-1-right))right++;
    for(let j=0;j<left;j++)put(owners[offset+j],[b[j]]);
    if(left+right<b.length){
      const start=owners[offset+Math.min(left,a.length-1)];
      const end=owners[offset+Math.max(0,a.length-right-1)];
      put(start,b.slice(left,b.length-right),start!==end);
    }
    for(let j=right;j>0;j--)put(owners[offset+a.length-j],[b[b.length-j]]);
    offset+=a.length;
  }
  if(offset!==owners.length||!fragments.length)return null;
  return {before:target.before,after:target.after,fragments};
}

function voiceHints(result,fragments,people){
  const hints={};
  if(!result.allow_hints)return hints;
  const roster=people.filter(p=>String(p.id)!==window.clerkSession?.service_id&&p.name&&!/транскрибатор/i.test(p.name));
  const parts=name=>name.toLowerCase().replace(/ё/g,'е').match(/[а-яa-z-]+/g)||[];
  for(const [key,h] of Object.entries(result.confidence||{})){
    const tokens=parts(h.name);
    const matches=roster.filter(p=>{
      const full=parts(p.name);
      return tokens.length>=2&&full.length>=2&&tokens.some(t=>t.length>1)&&tokens.every(t=>full.some(w=>t.length===1?w.startsWith(t):w===t));
    });
    hints[key]={...h,name:matches.length===1?matches[0].name:h.name,expanded:matches.length===1&&matches[0].name!==h.name};
  }
  // An addressee could be someone else. Only offer a manual choice.
  for(let i=1;i<fragments.length;i++){
    const prev=fragments[i-1],next=fragments[i];
    const a=result.rows[prev.index],b=result.rows[next.index];
    if(prev.ambiguous||next.ambiguous||a.speaker===b.speaker||b.start-a.end>3||b.start<a.end||hints[b.speaker]||result.names?.[b.speaker])continue;
    const m=prev.words.join(' ').match(/(?:^|[.!?]\s+)([А-ЯЁ][а-яё-]{2,}),\s+[^?]{1,140}\?\s*$/);
    if(!m)continue;
    const found=roster.filter(p=>parts(p.name).includes(parts(m[1])[0]));
    if(found.length===1)hints[b.speaker]={name:found[0].name,tier:'low',source:'question'};
  }
  return hints;
}

function addVoicePreview(root,result,raw,selected){
  const node=(tag,text)=>{const e=document.createElement(tag);e.textContent=text;return e};
  const states={queued:'Голоса в очереди',running:'Определяем говорящих',interrupted:'Обработка голосов прервана',timeout:'Истекло время разделения голосов',capacity:'Нет места в очереди голосов',mismatch:'Расшифровка изменилась'};
  const data=result.state==='ready'?voiceProjection(result,raw,selected):null;
  if(!data){
    root.prepend(node('p', (states[result.state]||'Не удалось сопоставить говорящих с текстом')+'. Показан текст без новой разметки.'));
    return;
  }
  if(!voiceSession||voiceSession.meeting!==(typeof current==="undefined"?null:current?.id)||voiceSession.sha!==result.sha||voiceSession.version!==result.version)
    voiceSession={sha:result.sha,version:result.version,aliases:new Map(Object.entries(result.labels||{})),
      edits:new Map(Object.entries(result.labels||{})),numbers:false,pending:Promise.resolve(),saving:0,
      saved:{...result.labels},meeting:typeof current==='undefined'?null:current?.id};
  const state=voiceSession;
  const editable=!!result.version;
  const message=node('span','');message.setAttribute('role','status');
  state.message=message;
  function save(key,value){
    if(!editable)return;
    state.saving++;
    state.message.textContent=' Сохраняем…';
    state.pending=state.pending.then(async()=>{
      await fetchJSON('/api/meetings/'+encodeURIComponent(state.meeting)+'/voice-label',{
        method:'POST',headers:{'Content-Type':'application/json','X-Requested-With':'Transcriber'},
        body:JSON.stringify({key,value,previous:state.saved[key]||'',version:state.version})});
      state.saved[key]=value;
      state.message.textContent=' Подпись сохранена';
    }).catch(error=>{
      state.message.textContent=' Не сохранено. '+error.message;
      if(state===voiceSession)notice(state.message.textContent,true);
      state.failed=true;
    }).finally(()=>{state.saving--});
  }
  const group=s=>keys.includes(s)?'Спикер '+(keys.indexOf(s)+1):s;
  const keys=[...new Set(result.rows.map(r=>r.speaker).filter(s=>/^(Голос|Спикер) \d+$/.test(s)))].sort((a,b)=>a.localeCompare(b,'ru',{numeric:true}));
  const details=node('details',''),summary=node('summary','Настроить подписи');
  details.className='voice-options';
  const names=result.names||{};
  details.append(summary);
  const fieldMap=new Map();
  const evidence=result.allow_hints?result.confidence||{}:{};
  let hints={};
  const fields=node('div','');fields.className='voice-fields';
  for(const key of keys){
    const label=node('label',group(key)),input=node('input','');
    input.type='text';input.maxLength=80;input.placeholder=names[key]?names[key]+' ?':'Введите имя';
    input.value=state.aliases.get(key)||'';
    input.oninput=()=>{state.aliases.set(key,input.value.trim());update()};
    input.onchange=()=>save(key,input.value.trim());
    input.onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();input.blur()}};
    label.append(input);fields.append(label);fieldMap.set(key,input);
  }
  details.append(fields);
  if(result.unmatched)details.append(node('div','После пересчёта часть старых подписей не совпала с новыми границами. Проверьте имена.'));
  details.hidden=!editable;
  if(Object.keys(names).length||result.allow_hints){
    const label=node('label',''),check=node('input','');
    check.type='checkbox';check.checked=state.numbers;
    check.onchange=()=>{state.numbers=check.checked;refreshHints()};
    label.append(check,' Скрыть предполагаемые имена');details.append(label);
  }
  const clock=t=>new Date(t*1000).toISOString().slice(11,result.tenths===false?19:21);
  const list=node('ul',''),labels=[];
  list.className='voice-rows';
  function update(){
    for(const {button,key,id} of labels){
      const manual=state.edits.get(id)||state.aliases.get(key);
      const h=hints[key];
      const guess=h?.source==='question'?null:h?.name||names[key];
      const suggestion=guess?guess+' ?':group(key);
      button.textContent=manual||(state.numbers?group(key):suggestion);
      button.classList.toggle('voice-confirmed',!!manual);
      button.title=(manual?'Подпись вручную. ':!state.numbers&&h?'Оценка по данным встречи. ':'')+(editable?'Исправить подпись этой реплики':'');
    }
  }
  function refreshHints(){
    if(state!==voiceSession)return;
    const people=typeof editorState!=='undefined'&&editorState?.material_id===state.meeting?editorState.participants||[]:[];
    hints=voiceHints(result,data.fragments,people);
    let number=0;
    for(const key of keys){
      const h=hints[key],input=fieldMap.get(key),label=input.parentElement;
      label.firstChild.textContent='Спикер '+(++number);
      const guess=h?.source==='question'?null:h?.name||names[key];
      input.placeholder=!state.numbers&&guess?guess+' ?':'Введите имя';
    }
    update();
  }
  state.refresh=refreshHints;
  let block,line;
  for(const {index,words,ambiguous} of data.fragments){
    const row=result.rows[index],key=ambiguous?'Спикер не определён':row.speaker;
    if(!line||block!==row.block||block==null){
      block=row.block;line=node('li','');list.append(line);
      line.append(node('strong',clock(row.start)+'–'+clock(row.end)));
    }
    const button=node(editable?'button':'span',''),id=ambiguous?'mask-'+index:String(index);
    if(editable){button.type='button';button.title='Исправить подпись этой реплики';
    button.onclick=()=>{
      const value=window.prompt('Кто говорит? Очистите поле для сброса.',state.edits.get(id)||'');
      if(value!==null){state.edits.set(id,value.trim().slice(0,80));update();save(id,state.edits.get(id))}
    };
    }
    labels.push({button,key,id});
    line.append(' ',button,': '+words.join(' '));
  }
  refreshHints();
  const head=document.createElement('div'),tail=document.createElement('div');
  renderMarkdown(data.before,head);renderMarkdown(data.after,tail);
  const stats=node('div','«?» — предполагаемое имя');
  stats.hidden=true;
  stats.className='muted small';
  root.replaceChildren(...head.childNodes,stats,details,message,list,...tail.childNodes);
}

function voiceControls(root,item){
  const button=document.createElement('button'),status=document.createElement('span');
  const stage=item.voices?.retry||item.voices?.state;
  button.type='button';button.className='button small';
  button.disabled=['queued','running'].includes(stage)||!!item.processing?.active;
  button.textContent=stage==='queued'?'Спикеры в очереди':stage==='running'?'Определяем спикеров…':
    item.voices?'Определить спикеров заново':'Определить спикеров';
  status.setAttribute('role','status');
  if(item.voices?.retry&&!button.disabled)status.textContent=' Пересчёт не завершён. Оставлена предыдущая разметка.';
  button.onclick=async()=>{
    if(!confirm('Определить спикеров по записи из Nextcloud? Текст и протокол сохранятся. Подписи перенесутся только при совпадении границ реплик или состава группы.'))return;
    button.disabled=true;status.textContent=' Получаем запись…';
    try{
      await command('voice_restart',{material_id:item.id});
      if(current?.id!==item.id)return;
      const next=await api('/api/meetings/'+encodeURIComponent(item.id));
      if(current?.id!==item.id)return;
      current.voices=next.voices;
      if(!voiceSession?.saving)resetVoiceSession();
      renderDocument();
    }catch(error){status.textContent=' '+error.message;button.disabled=false}
  };
  root.prepend(button,status);
}

async function flushVoiceChanges(){
  const state=voiceSession;
  if(!state)return true;
  if(document.activeElement?.closest('.voice-fields'))document.activeElement.blur();
  await state.pending;
  return !state.failed||confirm('Не все подписи сохранились. Закрыть встречу без этих правок?');
}

window.addEventListener('voice-roster-ready',()=>voiceSession?.refresh?.());
