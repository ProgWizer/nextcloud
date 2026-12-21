'use strict';
const $=id=>document.getElementById(id);let page=1,pages=1,current=null,tab='protocol_text',requestNo=0,detailRequestNo=0;
const fmt=(stamp,options)=>new Intl.DateTimeFormat('ru-RU',{timeZone:'Europe/Moscow',...options}).format(new Date(stamp*1000));
function element(tag,cls,text){const x=document.createElement(tag);if(cls)x.className=cls;if(text!==undefined)x.textContent=text;return x;}
function elapsedLabel(value){const seconds=Math.max(0,Math.round(Number(value)||0));const minutes=Math.floor(seconds/60);return minutes?minutes+' мин'+(seconds%60?' '+seconds%60+' сек':''):seconds+' сек';}
function etaLabel(low,high){const unit=high<60?' сек':' мин',a=Math.max(1,Math.floor(low/(high<60?1:60))),b=Math.max(a,Math.ceil(high/(high<60?1:60)));return (a===b?String(a):a+'–'+b)+unit;}
function timingSummary(item){
 const t=item.timing;if(!t)return '';
 if(t.label&&t.audio_total>0&&t.audio_done<t.audio_total)return 'Распознано '+Math.floor(t.audio_done/60)+' из '+Math.ceil(t.audio_total/60)+' мин записи';
 if(Number.isFinite(t.asr_seconds))return 'Распознавание заняло '+elapsedLabel(t.asr_seconds);
 return '';
}
const processingExpanded=new Set();
function renderTiming(item){
 const t=item.timing,note=$('processing-note'),active=!!item.processing?.active;
 if(!active&&!item.retry&&!item.has_raw&&!Number.isFinite(t?.total_seconds)&&!Number.isFinite(t?.asr_seconds)){note.hidden=true;return;}
 note.hidden=false;note.classList.add('processing-compact');note.replaceChildren();
 const line=element('div','processing-line');
 line.append(element('strong','',active?(t?.label||item.processing?.label||item.stage):(item.state==='attention'||item.retry?'Обработка остановлена':item.has_protocol?'Протокол готов':'Расшифровка готова · протокол ещё не создан')));

 note.append(line);
 if(!active&&item.retry){
  const button=element('button','button primary',{recognition:'Повторить распознавание',checking:'Повторить проверку текста',saving:'Повторить сохранение'}[item.retry.stage]);
  button.onclick=async()=>{
    if(current?.id!==item.id||!confirm('Продолжить обработку с прерванного этапа? Следующие этапы запустятся по обычным правилам встречи.'))return;
    button.disabled=true;
    try{const r=await command('stage_retry',{material_id:item.id,retry:item.retry});if(current?.id===item.id){await openMeeting(item.id);notice(r.message)}}
    catch(e){if(current?.id===item.id)notice(e.message,true);button.disabled=false}
  };
  line.append(button);
 }
 if(!active&&item.status==='passed'&&item.has_checked&&!item.has_protocol){
  const create=element('button','button primary','Создать протокол');
  create.id='stage-create';create.disabled=true;
  create.onclick=()=>$('regenerate-summary').click();line.append(create);
  if(item.capture_partial)note.append(element('p','muted small','Автоматическое создание пропущено. Полнота записи не подтверждена. Можно создать протокол по сохранённому тексту.'));
 }
 const failedVoice=t?.stages?.find(s=>s.key==='diarization'&&['timeout','error'].includes(s.state));
 if(failedVoice&&item.voices?.state!=='ready'){
  const warning=element('p','notice processing-warning',failedVoice.state==='timeout'?'Не удалось завершить разделение голосов: истекло время ожидания. Расшифровка сохранена; подписи говорящих могут отсутствовать или быть неполными.':'Разделение голосов завершилось с ошибкой. Расшифровка сохранена; подписи говорящих могут отсутствовать или быть неполными.');
  warning.setAttribute('role','status');note.append(warning);
 }

 const details=element('details','processing-details'),summary=element('summary','','Подробнее об обработке');details.open=processingExpanded.has(item.id);details.addEventListener('toggle',()=>{if(details.open)processingExpanded.add(item.id);else processingExpanded.delete(item.id);});details.append(summary);
 if(Number.isFinite(t?.total_seconds))details.append(element('p','processing-total',(active?'Общее время на данный момент: ':'Общее время обработки: ')+elapsedLabel(t.total_seconds)));
 if(t?.stages?.length){const list=element('dl','processing-stages');for(const stage of t.stages){
  const value=Number.isFinite(stage.seconds)?elapsedLabel(stage.seconds):stage.state==='not_started'?'Не запускалось':'Нет сохранённого замера';
  const suffix=stage.state==='timeout'?' · остановлено по тайм-ауту':stage.state==='error'?' · не завершено':stage.state==='running'?' · выполняется':'';
  const result=element('dd','',value+suffix);
  if(stage.key==='diarization'&&item.voices?.state==='ready'){
   const groups=new Set(item.voices.rows.map(r=>r.speaker).filter(s=>/^Голос \d+$/.test(s)));
   result.textContent='Групп голосов — '+groups.size+' · без привязки '+item.voices.unknown+' из '+item.voices.total+' слов';
  }
  if(stage.key==='diarization'&&item.voice_admin&&item.has_raw&&!active){
    const show=element('button','stage-link','Открыть спикеров');show.onclick=()=>{document.querySelector('[data-tab="raw_text"]').click();$('document').scrollIntoView({block:'start'})};result.append(' ',show)
  }
  if(stage.key==='protocol'&&item.has_protocol)result.textContent=Number.isFinite(stage.seconds)?value:'Готов';
  list.append(element('dt','',stage.label),result);
 }details.append(list);}

 if(!t?.stages?.length&&timingSummary(item))details.append(element('p','small',t?.restored_audio>0?'Последний запуск распознавания: '+elapsedLabel(t.asr_seconds)+'. Часть результата восстановлена из сохранённых фрагментов.':timingSummary(item)));
 if(active&&t?.kind==='recognition'&&t.audio_total>0&&t.audio_done<t.audio_total){
  const bar=element('progress');bar.max=100;bar.value=t.percent||0;bar.style.width='100%';bar.style.accentColor='#6750e8';bar.setAttribute('aria-label','Распознанная часть аудио');details.append(bar);
 }
 if(active&&Number.isFinite(t?.stage_elapsed))details.append(element('p','muted small','На текущем этапе прошло: '+elapsedLabel(t.stage_elapsed)));
 if(active&&Number.isFinite(t?.eta_low)&&Number.isFinite(t?.eta_high))details.append(element('p','small','На распознавание осталось примерно '+etaLabel(t.eta_low,t.eta_high)+'. Дальше — разделение голосов и проверка текста.'));
 if(item.voices)details.append(element('p','muted small','Голоса обрабатываются отдельно. Число голосов может отличаться от числа участников.'));
 note.append(details);
}
function renderRecordingNote(text){
 const note=$('partial-note');note.hidden=!text;if(!text)return;
 note.className='recording-note';const details=element('details'),summary=element('summary','','Примечание к записи');details.append(summary,element('p','small',text));note.replaceChildren(details);
}
async function fetchJSON(path,options={}){
 let response;
 const mutation=options.method&&!['GET','HEAD'].includes(options.method.toUpperCase());
 try{response=await fetch(path,{cache:'no-store',...options});}
 catch(e){throw Error(mutation?'Не удалось получить ответ сервера. Действие могло выполниться — сначала проверьте результат, прежде чем повторять.':'Нет связи с сервером. Проверьте подключение к сети и доступ к сайту, затем попробуйте ещё раз.');}
 let data;try{data=await response.json();}catch(e){throw Error(mutation?'Сервер не подтвердил результат действия. Сначала проверьте, выполнилось ли оно.':'Сервис временно недоступен'+(response.ok?'': ' (HTTP '+response.status+')')+'. Попробуйте позже.');}
 if(response.status===401&&data.login_url){location.assign('/auth/login');throw Error('Войдите снова.');}
 if(!response.ok)throw Error(data.error||data.result?.error||'Не удалось выполнить действие.');return data;
}
async function api(path){return fetchJSON(path);}
function badge(item){if(item.state==='empty')return element('span','muted small','Не состоялась');const b=element('span','badge '+item.state);b.append(element('i','dot '+item.state),document.createTextNode(item.state_label));return b;}
async function load(){const seq=++requestNo;const params=new URLSearchParams({page,folder:$('project').dataset.folder||'',q:$('search').value,state:$('state').value,project:$('project').value,from:$('from').value,to:$('to').value});$('refresh').disabled=true;try{const data=await api('/api/meetings?'+params);if(seq!==requestNo)return;page=data.page;pages=data.pages;const size=data.page_size||10;$('notice').hidden=true;$('nav-count').textContent=data.all_total;$('total-badge').textContent=data.total;
for(const [key,value] of Object.entries(data.counts)){const node=$('count-'+key);if(node)node.textContent=value;}
const chosen=$('project').value;$('project').replaceChildren(new Option('Все разделы',''),...data.projects.map(p=>new Option(p,p)));$('project').value=chosen;
$('meetings').replaceChildren();if(!data.items.length){const tr=element('tr');const td=element('td','empty','Встреч не найдено. Попробуйте изменить фильтры.');td.colSpan=5;tr.append(td);$('meetings').append(tr);}
for(const item of data.items){const tr=element('tr');tr.dataset.id=item.id;tr.tabIndex=0;tr.setAttribute('aria-label','Открыть встречу '+item.title);const title=element('td');title.append(element('span','meeting-title',item.title));const present=item.state==='recording'&&item.presence?.fresh&&item.presence.humans!==null;const invited=item.invited_count??item.participant_count;const sub=element('span','meeting-sub',item.source+(present?' · Сейчас '+item.presence.humans+' чел. + бот':invited?' · Приглашено: '+invited:''));title.append(sub);const date=element('td');date.append(element('span','date-main',fmt(item.created_at,{day:'2-digit',month:'short',year:'numeric'})),element('span','date-time',fmt(item.created_at,{hour:'2-digit',minute:'2-digit'})));const project=element('td');project.append(element('span','project-tag',item.project));const state=element('td');state.append(badge(item));tr.append(title,date,project,state,element('td','arrow','›'));tr.onclick=()=>openMeeting(item.id);tr.onkeydown=e=>{if(e.key==='Enter')openMeeting(item.id)};$('meetings').append(tr);}
$('range').textContent=data.total?`${(page-1)*size+1}–${Math.min(page*size,data.total)} из ${data.total} встреч`:'Нет встреч';$('page').textContent=`Страница ${page} из ${pages}`;$('previous').disabled=page===1;$('next').disabled=page>=pages;$('updated').textContent='Обновлено в '+fmt(data.updated_at,{hour:'2-digit',minute:'2-digit'});
}catch(error){if(seq===requestNo){$('notice').hidden=false;$('notice').textContent=error.message;}}finally{if(seq===requestNo)$('refresh').disabled=false;}}
function renderDocument(){const entry=current?.texts?.[tab];const root=$('document');root.replaceChildren();if(current?.diarization_warning&&['raw_text','checked_text'].includes(tab))root.append(element('p','diarization-warning',current.diarization_warning));document.querySelectorAll('[data-tab]').forEach(b=>{b.classList.toggle('selected',b.dataset.tab===tab);b.setAttribute('aria-selected',String(b.dataset.tab===tab));});if(tab==="orders"){showOrders(root,current);return;}if(!entry?.text){root.append(element('p','muted',current?.error_detail|| (tab==='protocol_text'?(current.has_checked&&!current.processing?.active?'Расшифровка проверена. Выберите шаблон и нажмите «Создать протокол».':'Протокол станет доступен после завершения проверки текста.'):'Этот текст пока не готов.')));return;}renderMarkdown(entry.text,root);if(['raw_text','checked_text'].includes(tab)&&current.voices&&!entry.truncated&&typeof addVoicePreview==='function')addVoicePreview(root,current.voices,current.texts.raw_text?.text||'',entry.text);if(['raw_text','checked_text'].includes(tab)&&current.voice_admin&&!entry.truncated)voiceControls(root,current);if(entry.truncated)root.append(element('p','muted','Показан фрагмент. Полный текст доступен в файле Nextcloud.'));}
async function openMeeting(id){if(typeof confirmDiscard==='function'&&!await confirmDiscard('all'))return;const ticket=++detailRequestNo;current=null;$('delivery-panel').hidden=true;$('editor-panel').hidden=true;$('participants-panel').hidden=true;$('action-notice').hidden=true;$('detail-title').textContent='Загрузка встречи…';$('detail-meta').replaceChildren();$('document').replaceChildren();$('links').textContent='Проверяем ссылки Nextcloud…';$('partial-note').hidden=true;if(!$('detail').open)$('detail').showModal();try{const item=await api('/api/meetings/'+encodeURIComponent(id));if(!$('detail').open||ticket!==detailRequestNo)return;current=item;tab=['protocol_text','raw_text','checked_text'].includes(item.first_tab)&&item.texts?.[item.first_tab]?.text?item.first_tab:item.has_protocol?'protocol_text':item.has_checked?'checked_text':'raw_text';$('detail-title').textContent=item.title;renderMeta(item);renderRecordingNote(item.partial_note);renderDocument();loadLinks(id);if(typeof loadManagement==='function')loadManagement(id);
}catch(error){$('document').textContent=error.message;$('links').textContent='';}}
async function loadLinks(id){try{const data=await api('/api/meetings/'+encodeURIComponent(id)+'/links');if(current?.id!==id)return;$('links').replaceChildren();for(const link of data.links){if(link.url&&/^https?:\/\//i.test(link.url)){const a=element('a','',link.label+' ↗');a.href=link.url;a.target='_blank';a.rel='noopener noreferrer';$('links').append(a);}else $('links').append(element('span','unavailable',link.label+' — не найден'));}if(!data.links.length)$('links').textContent='Ссылки появятся после сохранения материалов.';}catch(error){if(current?.id===id){$('links').replaceChildren(element('span','',error.message));const retry=element('button','button','Повторить');retry.onclick=()=>loadLinks(id);$('links').append(retry);}}}
async function closeWithVoiceEdits(){
 if(typeof flushVoiceChanges!=='function'||await flushVoiceChanges())requestCloseDetail();
}
$('detail').addEventListener('cancel',e=>{e.preventDefault();e.stopImmediatePropagation();closeWithVoiceEdits()},true);
$('close-detail').onclick=closeWithVoiceEdits;$('detail').addEventListener('close',()=>{current=null;detailRequestNo++;if(typeof resetVoiceSession==='function')resetVoiceSession();});installGuide();$('nav-meetings').onclick=()=>window.scrollTo({top:0,behavior:'smooth'});document.querySelectorAll('[data-tab]').forEach(b=>b.onclick=()=>{tab=b.dataset.tab;renderDocument();});$('refresh').onclick=load;$('filters').onsubmit=e=>{e.preventDefault();page=1;load();};let timer;$('search').oninput=()=>{clearTimeout(timer);timer=setTimeout(()=>{page=1;load()},300);};['state','project','from','to'].forEach(id=>$(id).onchange=()=>{page=1;load()});$('reset').onclick=()=>{clearTimeout(timer);HTMLFormElement.prototype.reset.call($('filters'));page=1;load()};$('previous').onclick=()=>{page--;load()};$('next').onclick=()=>{page++;load()};document.querySelectorAll('[data-state]').forEach(b=>b.onclick=()=>{$('state').value=b.dataset.state;page=1;load()});load();setInterval(()=>{if(!document.hidden&&!$('detail').open)load()},30000);

function renderMeta(item){
 if(typeof pendingStops!=='undefined'&&pendingStops.has(item.id)&&item.state==='recording')item={...item,state_label:'Останавливаю запись',stage:'Ожидаем сохранения файла'};
 const root=$('detail-meta');root.replaceChildren();const meta=element('div','meta');
 meta.append(badge(item),element('span','',fmt(item.created_at,{day:'2-digit',month:'long',year:'numeric',hour:'2-digit',minute:'2-digit'})+' МСК'),element('span','',item.project));
 const parts=['Источник: '+item.source];if(item.organizer)parts.push('Организатор: '+item.organizer);
 if(item.duration)parts.push('Длительность: '+Math.floor(item.duration/60)+' мин '+Math.floor(item.duration%60)+' сек');
 root.append(meta,element('div','meta',parts.join(' · ')));
 if(typeof renderPresence==='function')renderPresence(item);
 if(item.file_access_pending)root.append(element('div','meta','Файлы сохранены. Доступ к папке Nextcloud для аккаунта записи не подтверждён.'));
 $('processing-note').hidden=item.state!=='processing'&&item.state!=='recording';$('processing-note').textContent=item.stage||'';
 $('failure-note').hidden=!item.error_title;$('failure-note').replaceChildren();if(item.error_title)$('failure-note').append(element('strong','',item.error_title),element('p','',item.error_detail));
 const progress=item.processing;
 if(progress?.active){
  $('processing-note').hidden=false;$('processing-note').replaceChildren(element('strong','',progress.label));
  const steps=element('div','muted small');steps.textContent='Распознавание → Разделение голосов → Проверка текста → Протокол';$('processing-note').append(steps);
  if(progress.stage_started&&!item.timing?.label){const seconds=Math.max(0,Math.floor(Date.now()/1000)-progress.stage_started);$('processing-note').append(element('div','muted small','Прошло на этом этапе: '+(seconds<60?'меньше минуты':Math.floor(seconds/60)+' мин')));}
  if(item.has_protocol)$('processing-note').append(element('div','small','Предыдущий протокол доступен до сохранения нового.'));
 }else if(progress?.error&&!item.error_title){
  $('failure-note').hidden=false;$('failure-note').append(element('strong','',progress.label),element('p','',progress.error));
  if(progress.retry){const button=element('button','button','Повторить суммаризацию');button.onclick=()=>$('regenerate-summary').click();$('failure-note').append(button);}
 }
 renderTiming(item);
 syncActionAvailability();
}
function syncActionAvailability(){if(!current)return;const ready=current.has_protocol&&current.generation_state==='done';$('send-protocol').disabled=!ready||!!$('send-protocol').dataset.busy;$('send-protocol').title=ready?'Открыть предпросмотр отправки':current.error_title||'Протокол ещё готовится';$('edit-protocol').disabled=!current.has_protocol||current.generation_state==='generating';$('summary-template').disabled=current.generation_state==='generating';$('regenerate-summary').textContent=current.has_protocol?'Переделать суммаризацию':'Создать протокол';$('regenerate-summary').disabled=(!current.has_protocol&&!(current.status==='passed'&&current.has_checked))||current.generation_state==='generating'||!!current.processing?.active||!!$('regenerate-summary').dataset.busy||!editorState||editorState.material_id!==current.id;if($('stage-create'))$('stage-create').disabled=$('regenerate-summary').disabled;$('stop-recording').hidden=current.state!=='recording'||(typeof pendingStops!=='undefined'&&pendingStops.has(current.id));}
let detailRefreshing=false;
async function refreshOpenMeeting(){
 if(detailRefreshing||!current||!$('detail').open||document.hidden)return;
 detailRefreshing=true;const id=current.id;
 try{const status=await api('/api/meetings/'+encodeURIComponent(id)+'/status');if(current?.id!==id)return;const voicePending=['queued','running'].includes(current.voices?.retry||current.voices?.state);const needsText=voicePending||status.status!==current.status||status.updated_at!==current.updated_at||status.has_protocol!==current.has_protocol||status.has_checked!==current.has_checked||status.has_raw!==current.has_raw;const next=needsText?await api('/api/meetings/'+encodeURIComponent(id)):{...current,...status};if(current?.id!==id)return;
  const changed=JSON.stringify([current.state,current.stage,current.has_protocol,current.has_raw,current.has_checked,current.cloud_saved])!==JSON.stringify([next.state,next.stage,next.has_protocol,next.has_raw,next.has_checked,next.cloud_saved]);
  const textChanged=voicePending&&(current.voices?.retry!==next.voices?.retry||current.voices?.state!==next.voices?.state)||current.texts?.[tab]?.text!==next.texts?.[tab]?.text;
  if(next.state!=='recording'&&typeof pendingStops!=='undefined')pendingStops.delete(id);const organizer=current.organizer;current=next;if(!current.organizer)current.organizer=organizer;renderMeta(current);
  if(textChanged&&$('editor-panel').hidden)renderDocument();
  if(changed){loadLinks(id);load();if(current.state!=='recording'&&$('action-notice').textContent.startsWith('Запрошена остановка'))$('action-notice').hidden=true;}
 }catch(e){/* Keep the current document and unsaved input on transient errors. */}finally{detailRefreshing=false;}
}
setInterval(refreshOpenMeeting,3000);
