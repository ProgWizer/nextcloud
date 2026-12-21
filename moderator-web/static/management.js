// Uses the same DOM and meeting state as app.js.
let editorState=null,selectedPeople=[],sendToken=null,projectChoices=[];
function notice(text,error=false){$('action-notice').hidden=false;$('action-notice').textContent=text;$('action-notice').classList.toggle('error',error);}
function nonce(){const bytes=new Uint8Array(16);crypto.getRandomValues(bytes);return [...bytes].map(x=>x.toString(16).padStart(2,'0')).join('');}
async function jsonRequest(path,options={}){return fetchJSON(path,options);}
async function waitCommand(row,timeout=120000){const deadline=Date.now()+timeout;while(['queued','running'].includes(row.state)){if(Date.now()>deadline)throw Error('Действие ещё выполняется. Проверьте раздел «Активность» перед повторным запуском.');await new Promise(resolve=>setTimeout(resolve,700));try{row=await jsonRequest('/api/commands/'+row.id);}catch(e){throw Error('Не удалось получить результат действия. Оно могло выполниться — проверьте результат перед повтором.');}}if(row.state!=='done')throw Error(row.result?.error||'Действие не завершено.');return row.result;}
async function command(action,value={}){const row=await jsonRequest('/api/commands/'+action,{method:'POST',headers:{'Content-Type':'application/json','X-Requested-With':'Transcriber','Idempotency-Key':nonce()},body:JSON.stringify(value)});return waitCommand(row,action==='regenerate'?1200000:120000);}
async function busy(button,fn,where=notice){button.disabled=true;button.dataset.busy='1';try{return await fn();}catch(e){where(e.message,true);}finally{delete button.dataset.busy;button.disabled=false;syncActionAvailability();}}
async function loadManagement(id){
 const rosterButton=$('participants-button');
 delete rosterButton.dataset.rosterOwner;
 if(document.body.dataset.clerkRole && document.body.dataset.clerkRole!=='admin')rosterButton.hidden=true;
 if(editorState?.material_id!==id)editorState=null;
 $('meeting-project').replaceChildren(new Option('Загружаем проекты…',''));
 try{const [data,folders,styles]=await Promise.all([command('editor',{material_id:id}),command('projects'),command('templates')]);if(current?.id!==id)return;
 $('summary-template').replaceChildren(...styles.templates.map(name=>new Option(name,name)));$('summary-template').value=data.template;
 if(data.roster_owner){rosterButton.dataset.rosterOwner='yes';rosterButton.hidden=false}
 const keepPeople=editorState?.material_id===id&&peopleDirty(),draftPeople=selectedPeople.slice();renderDelivery(data.last_delivery);editorState={...data,material_id:id};window.dispatchEvent(new Event('voice-roster-ready'));selectedPeople=keepPeople?draftPeople:data.participants;projectChoices=folders.projects;renderProjectChoices();
 $('protocol-origin').textContent=data.text?originLabel(data.origin):'Протокол ещё не создан.';$('protocol-history-button').hidden=!data.history.length;$('protocol-history-button').textContent='История протоколов ('+data.history.length+')';
 const historyChoice=$('protocol-history-dialog').open?$('version-history').value:'';
 $('version-history').replaceChildren(new Option(data.history.length?'Выберите версию':'Предыдущих версий пока нет',''),...data.history.map((v,i)=>new Option('Версия '+(data.history.length-i)+' · '+fmt(v.created,{day:'2-digit',month:'short',hour:'2-digit',minute:'2-digit'})+' · '+(v.origin?.name||'Шаблон не сохранён'),String(v.id))));
 if(historyChoice&&[...$('version-history').options].some(o=>o.value===historyChoice))$('version-history').value=historyChoice;
 if(data.organizer){current.organizer=data.organizer;renderMeta(current);}
 if(data.text){current.texts.protocol_text={text:data.text,truncated:false};if(tab==='protocol_text')renderDocument();}renderPeople();syncActionAvailability();
 }catch(e){if(current?.id===id){$('meeting-project').replaceChildren(new Option('Не удалось загрузить список — откройте встречу заново',''));notice(e.message,true);syncActionAvailability();}}
}
$('edit-protocol').onclick=async()=>{if(!current)return;if(!editorState)await loadManagement(current.id);if(!editorState?.editable){notice('Редактор станет доступен после подготовки протокола.');return;}$('protocol-editor').value=editorState.text;$('editor-panel').hidden=false;$('editor-preview').hidden=true;$('editor-panel').scrollIntoView({behavior:'smooth',block:'start'});};
$('cancel-editor').onclick=async()=>{if(await confirmDiscard('editor'))$('editor-panel').hidden=true;};
$('preview-editor').onclick=()=>{renderMarkdown($('protocol-editor').value,$('editor-preview'));$('editor-preview').hidden=false;};
$('save-protocol').onclick=()=>busy($('save-protocol'),async()=>{const id=current.id;const data=await command('save',{material_id:id,text:$('protocol-editor').value,version:editorState.version});notice(data.message);editorState.version=data.version;editorState.text=data.text??$('protocol-editor').value.trim();$('protocol-editor').value=editorState.text;current.texts.protocol_text={text:editorState.text,truncated:false};renderDocument();await loadManagement(id);});
function originLabel(origin){return origin?.name?'Текущий протокол создан по шаблону «'+origin.name+'»'+(origin.manual?' · После генерации редактировался.':'.'):'Для этого протокола название использованного шаблона не сохранено.';}
$('protocol-history-button').onclick=async()=>{if(!current)return;await loadManagement(current.id);$('history-document').replaceChildren();$('history-origin').textContent='';$('history-error').textContent=editorState?.history?.length?'':'Предыдущих сохранённых версий пока нет.';$('version-history').value='';$('protocol-history-dialog').showModal();};
$('close-protocol-history').onclick=()=>$('protocol-history-dialog').close();
$('version-history').onchange=async()=>{const id=current?.id,version=$('version-history').value;if(!id||!version)return;$('history-error').textContent='Загружаем версию…';try{const data=await command('version',{material_id:id,id:Number(version)});if(current?.id!==id||$('version-history').value!==version||!$('protocol-history-dialog').open)return;renderMarkdown(data.text,$('history-document'));$('history-origin').textContent=data.origin?.name?'Шаблон этой версии: «'+data.origin.name+'»':'Название шаблона для этой версии не сохранено.';$('history-error').textContent='';}catch(e){if(current?.id===id)$('history-error').textContent=e.message;}};

function renderPeople(){
 const unresolved=editorState?.access_warnings||[];
 rosterWarning.hidden=peopleDirty()||!unresolved.length;
 rosterWarning.replaceChildren();
 if(!rosterWarning.hidden){
  const summary=element('summary','','Доступ не подтверждён · '+unresolved.length);
  summary.style.cursor='pointer';
  const list=document.createElement('ul');
  for(const p of unresolved)list.append(element('li','',p.name+' (№'+p.id+') — '+p.reason));
  const help=element('p','','Попросите сотрудника войти на сайт. Затем проверьте роль и привязку в разделе «Доступы».');
  rosterWarning.append(summary,list,help);
 }
 rosterStatus.textContent=peopleDirty()?'Изменения не сохранены.':'';
 $('selected-people').replaceChildren();for(const p of selectedPeople){const b=element('button','chip',p.name+' ×');b.type='button';b.title='Убрать участника';b.onclick=()=>{selectedPeople=selectedPeople.filter(x=>x.id!==p.id);renderPeople();};$('selected-people').append(b);}
 if(!selectedPeople.length)$('selected-people').append(element('span','muted','Нажмите на сотрудника в списке, чтобы добавить его.'));
 document.querySelectorAll('[data-person]').forEach(check=>{check.checked=selectedPeople.some(p=>p.id===check.dataset.person);check.closest('.person-row').classList.toggle('selected',check.checked);});
 $('save-people').textContent='Сохранить участников'+(selectedPeople.length?' ('+selectedPeople.length+')':'');
}
$('participants-button').onclick=async()=>{if(!current)return;if(!editorState)await loadManagement(current.id);$('participants-panel').hidden=false;
 $('participants-panel').querySelector('h3').textContent=editorState?.archived_roster?'Участники встречи':'Кто участвовал во встрече';
 let hint=$('privacy-roster-note');
 if(!hint){hint=document.createElement('p');hint.id='privacy-roster-note';$('people-query').before(hint)}
 hint.hidden=!editorState?.private_roster&&!editorState?.archived_roster;
 hint.textContent=editorState?.archived_roster?'Изменение состава не меняет права доступа.':'Для доступа по списку нужна роль на сайте и привязка к Битрикс24. Сохраните изменения. Для файлов нужен связанный аккаунт Nextcloud.';
 renderPeople();await searchPeople(false);$('people-query').focus();};
$('close-people').onclick=async()=>{if(await confirmDiscard('people')){selectedPeople=editorState.participants.slice();renderPeople();$('participants-panel').hidden=true;}};
$('people-search').onsubmit=e=>{e.preventDefault();searchPeople(false);};
const rosterSave=$('save-people'),rosterStatus=element('p','muted','');
rosterStatus.setAttribute('role','status');
const rosterWarning=element('details','muted','');
rosterWarning.hidden=true;
rosterWarning.style.color='#92400e';
rosterWarning.setAttribute('aria-live','polite');
$('selected-people').after(rosterSave,rosterStatus,rosterWarning);
const rosterKey=people=>JSON.stringify(people.map(p=>String(p.id)).sort());
rosterSave.onclick=()=>busy(rosterSave,async()=>{
 const id=current.id,ids=selectedPeople.map(p=>p.id),key=rosterKey(selectedPeople);
 if(editorState?.material_id!==id)throw Error('Откройте встречу заново.');
 rosterStatus.textContent='Сохраняем участников…';
 const saved=await command('participants',{material_id:id,ids,archive_only:!!editorState.archived_roster,revision:editorState.roster_revision});
 const fresh=await command('editor',{material_id:id});
 if(current?.id!==id||editorState?.material_id!==id)return;
 if(rosterKey(fresh.participants)!==key)throw Error('Список на сервере отличается. Проверьте участников.');
 editorState.access_warnings=fresh.access_warnings;
 editorState.roster_revision=fresh.roster_revision;
 editorState.participants=fresh.participants.slice();
 if(rosterKey(selectedPeople)===key)selectedPeople=fresh.participants.slice();
 renderPeople();
 if(!peopleDirty())rosterStatus.textContent=fresh.access_warnings?.length?'Состав сохранён. Проверьте доступ участников ниже.':'Сохранено. '+saved.message;
},message=>{rosterStatus.textContent='Сохранение не подтверждено. '+message;});
$('move-project').onclick=async()=>{if(!current||!await confirmDiscard('all'))return;$('editor-panel').hidden=true;$('participants-panel').hidden=true;busy($('move-project'),async()=>{if(!$('meeting-project').value)throw Error('Выберите папку проекта.');const id=current.id;const data=await command('move',{material_id:id,project_id:Number($('meeting-project').value)});await openMeeting(id);notice(data.message);load();});};
$('create-project').onclick=()=>{$('project-title').value='';$('project-error').textContent='';$('project-dialog').showModal();$('project-title').focus();};
$('send-protocol').onclick=()=>{if(!current)return;busy($('send-protocol'),async()=>{const data=await command('preview',{material_id:current.id});sendToken=data.token;$('send-title').textContent='Предпросмотр отправки';$('send-content').hidden=false;$('confirm-send').hidden=false;$('send-people').replaceChildren(...data.recipients.map(p=>element('span','chip',p.name)));renderMarkdown(data.text,$('send-content'));$('send-result').textContent=data.message;$('send-result').classList.remove('delivery-warning','delivery-success');$('confirm-send').textContent='Подтвердить отправку';$('cancel-send').textContent='Отмена';$('confirm-send').disabled=false;$('send-dialog').showModal();});};
$('close-send').onclick=$('cancel-send').onclick=()=>$('send-dialog').close();
$('confirm-send').onclick=async()=>{const button=$('confirm-send');button.disabled=true;try{const data=await command('confirm',{material_id:current.id,token:sendToken});const result={...data,created:Math.floor(Date.now()/1000)};renderDelivery(result);$('send-title').textContent=data.delivery?.uncertain?'Результат отправки':data.delivery?.sent?'Протокол отправлен':'Протокол отправлен ранее';$('send-content').hidden=true;$('confirm-send').hidden=true;$('send-result').textContent=data.message;$('send-result').classList.toggle('delivery-warning',!!data.delivery?.uncertain);$('send-result').classList.toggle('delivery-success',!data.delivery?.uncertain);$('confirm-send').textContent='Отправка завершена';$('cancel-send').textContent='Закрыть';$('send-result').scrollIntoView({behavior:'smooth',block:'center'});sendToken=null;}catch(e){$('send-result').textContent=e.message;}/* New preview is required before another send. */};
$('stop-recording').onclick=()=>{if(!current)return;busy($('stop-recording'),async()=>{const id=current.id;const data=await command('stop',{material_id:id});pendingStops.add(id);notice(data.message);renderMeta(current);await refreshOpenMeeting();});};
$('new-meeting').onclick=()=>{$('new-status').textContent='';$('new-dialog').showModal();};
$('close-new').onclick=()=>$('new-dialog').close();
$('start-url').onclick=()=>busy($('start-url'),async()=>{if(!$('new-url').value.trim())throw Error('Вставьте ссылку на Телемост.');$('new-status').textContent='Подключаем бота…';const data=await command('url',{url:$('new-url').value.trim(),title:$('new-title').value.trim()});$('new-status').textContent=data.message;await load();$('new-dialog').close();await openMeeting(data.material_id);},text=>{$('new-status').textContent=text;});
$('upload-file').onclick=()=>busy($('upload-file'),async()=>{const file=$('new-file').files[0];if(!file)throw Error('Выберите файл аудио или видео.');if(file.size>512*1024*1024)throw Error('Размер файла — не более 512 МБ.');$('new-status').textContent='Загружаем файл. Не закрывайте окно…';const form=new FormData();form.append('file',file);const row=await jsonRequest('/api/upload?title='+encodeURIComponent($('new-title').value),{method:'POST',headers:{'X-Requested-With':'Transcriber'},body:form});$('new-status').textContent='Файл загружен. Передаём в обработку…';const data=await waitCommand(row);await load();$('new-dialog').close();await openMeeting(data.material_id);},text=>{$('new-status').textContent=text;});



const pendingStops=new Set();let discardResolve=null,peopleOffset=0,peopleQuery='',peopleSeq=0,peopleTimer;
function editorDirty(){return !$('editor-panel').hidden&&editorState&&$('protocol-editor').value!==editorState.text;}
function peopleDirty(){return !$('participants-panel').hidden&&editorState&&JSON.stringify(selectedPeople.map(p=>p.id).sort())!==JSON.stringify(editorState.participants.map(p=>p.id).sort());}
function confirmDiscard(scope='all'){
 const dirty=scope==='template'?true:scope==='editor'?editorDirty():scope==='people'?peopleDirty():editorDirty()||peopleDirty();
 if(!dirty)return Promise.resolve(true);if(discardResolve)return Promise.resolve(false);
 $('discard-dialog').showModal();return new Promise(resolve=>discardResolve=resolve);
}
function finishDiscard(value){const resolve=discardResolve;discardResolve=null;$('discard-dialog').close();if(resolve)resolve(value);}
$('keep-editing').onclick=()=>finishDiscard(false);$('discard-changes').onclick=()=>finishDiscard(true);
$('discard-dialog').addEventListener('cancel',e=>{e.preventDefault();finishDiscard(false);});
async function requestCloseDetail(){if(await confirmDiscard('all')){$('editor-panel').hidden=true;$('participants-panel').hidden=true;$('detail').close();}}
$('detail').addEventListener('cancel',e=>{e.preventDefault();requestCloseDetail();});
window.addEventListener('beforeunload',e=>{if(editorDirty()||peopleDirty()||templateDirty()){e.preventDefault();e.returnValue='';}});
$('close-project').onclick=()=>$('project-dialog').close();
function renderProjectChoices(){const chosen=projectChoices.find(p=>p.label===current?.project);$('meeting-project').replaceChildren(new Option('Выберите проект',''),...projectChoices.map(p=>new Option(p.label,String(p.id))));if(chosen)$('meeting-project').value=chosen.id;}
$('project-form').onsubmit=e=>{e.preventDefault();busy($('submit-project'),async()=>{const title=$('project-title').value.trim();if(!title)throw Error('Введите название проекта.');const made=await command('create_project',{title});const data=await command('projects');projectChoices=data.projects;renderProjectChoices();$('meeting-project').value=made.id;$('project-dialog').close();notice('Папка «'+made.label+'» создана. Нажмите «Перенести», чтобы поместить в неё встречу.');},text=>$('project-error').textContent=text);};
async function searchPeople(append){
 const query=$('people-query').value.trim();const seq=++peopleSeq;const id=current?.id;if(!id)return;
 if(query.length===1){$('people-hint').textContent='Введите ещё один символ для поиска по сотрудникам.';return;}
 if(!append){peopleOffset=0;peopleQuery=query;$('people-results').textContent='Загружаем сотрудников…';}else peopleOffset+=30;
 try{const data=await command('people',{query:peopleQuery,offset:peopleOffset});if(seq!==peopleSeq||current?.id!==id||$('participants-panel').hidden)return;
 if(!append)$('people-results').replaceChildren();
 $('people-hint').textContent=data.scope==='all'?'Все действующие сотрудники Битрикс24. Выберите участников или воспользуйтесь поиском.':'Результаты поиска в Битрикс24';
 for(const person of data.people){const row=element('label','person-row'),check=element('input');check.type='checkbox';check.dataset.person=person.id;const avatar=element('span','person-avatar',person.name.split(/\s+/).slice(0,2).map(x=>x[0]).join('').toUpperCase());row.append(check,avatar,element('span','person-name',person.name));check.onchange=()=>{selectedPeople=selectedPeople.filter(p=>p.id!==person.id);if(check.checked)selectedPeople.push(person);renderPeople();};$('people-results').append(row);}
 if(!data.people.length&&!append)$('people-results').textContent='Сотрудники не найдены. Уточните имя или фамилию.';
 $('people-more').hidden=!data.more;renderPeople();
 }catch(e){if(seq===peopleSeq)$('people-results').textContent=e.message;}
}
$('people-query').oninput=()=>{clearTimeout(peopleTimer);peopleTimer=setTimeout(()=>searchPeople(false),300);};
$('people-more').onclick=()=>searchPeople(true);

let templateDraft=null;
function templateDirty(){return $('template-dialog').open&&templateDraft&&$('template-text').value!==templateDraft.text;}
$('summary-template').onchange=()=>busy($('regenerate-summary'),async()=>{const data=await command('template_choose',{material_id:current.id,name:$('summary-template').value});notice(data.message);});
$('edit-template').onclick=()=>busy($('edit-template'),async()=>{templateDraft=await command('template_read',{name:$('summary-template').value});$('template-title').textContent='Промпт: '+templateDraft.name;$('template-text').value=templateDraft.text;$('template-result').textContent='';$('template-dialog').showModal();});
$('save-template').onclick=()=>busy($('save-template'),async()=>{templateDraft=await command('template_save',{name:templateDraft.name,text:$('template-text').value,version:templateDraft.version});$('template-text').value=templateDraft.text;$('template-result').textContent='Промпт сохранён в Nextcloud.';},text=>$('template-result').textContent=text);
async function closeTemplate(){if(templateDraft&&$('template-text').value!==templateDraft.text){if(!await confirmDiscard('template'))return;}$('template-dialog').close();}
$('close-template').onclick=closeTemplate;
$('template-dialog').addEventListener('cancel',e=>{e.preventDefault();closeTemplate();});
$('regenerate-summary').onclick=async()=>{
 if(!current||!await confirmDiscard('all'))return;
 if(!editorState||editorState.material_id!==current.id){notice('Дождитесь загрузки настроек встречи.');return;}
 const first=!current.has_protocol,dialog=$('regenerate-dialog');
 dialog.querySelector('h2').textContent=first?'Создать протокол?':'Переделать суммаризацию?';
 dialog.querySelector('p').textContent=first?('Протокол будет создан по проверенной расшифровке и выбранному шаблону.'+(current.capture_partial?' Полнота записи не подтверждена. Итоги будут составлены по сохранённому файлу.':'')):'Будет создана новая версия. Текущий протокол останется в истории.';
 $('confirm-regenerate').textContent=first?'Создать протокол':'Переделать';
 dialog.showModal();
};
$('cancel-regenerate').onclick=()=>$('regenerate-dialog').close();
$('confirm-regenerate').onclick=()=>busy($('confirm-regenerate'),async()=>{const id=current.id;$('regenerate-dialog').close();$('editor-panel').hidden=true;notice(current.has_protocol?'Переделываю суммаризацию…':'Создаю протокол…');try{const data=await command('regenerate',{material_id:id,version:editorState.version,create:!current.has_protocol,partial_ack:!!current.capture_partial,create_version:editorState.create_version});await openMeeting(id);notice(data.message);}finally{await refreshOpenMeeting();load();}});

function renderDelivery(result){const panel=$('delivery-panel');panel.hidden=!result;if(!result)return;panel.replaceChildren(element('strong','',result.delivery?.uncertain?'Результат отправки: требуется проверка':'✓ Отправка протокола завершена'),element('div','',result.message),element('small','muted','Последняя отправка: '+fmt(result.created,{day:'2-digit',month:'long',hour:'2-digit',minute:'2-digit'})+' МСК. Статус относится к версии на момент отправки.'));panel.classList.toggle('delivery-warning',!!result.delivery?.uncertain);panel.classList.toggle('delivery-success',!result.delivery?.uncertain);}

// Publication is separate from sending; writes require a server-issued preview.
let bookContext=null,bookCatalogue=null,bookTargets=[],bookToken=null,bookRoute=0,originalChapterTicket=0,bookRevision=0;
let newChapterName='',createChapterTarget=null,createChapterKind='reference';
function bookNotice(text,error=false){const box=$('book-notice');box.hidden=false;box.textContent=text;box.classList.toggle('error',error);}
function originalBooks(){return bookCatalogue?[bookCatalogue.original_book,...bookCatalogue.books]:[];}
function selectedShelf(id){return bookCatalogue?.shelves.find(s=>String(s.id)===$(id).value)?.name||'';}
function renderShelfChoices(id,selected=''){
 const shelves=[...(bookCatalogue?.shelves||[])].sort((a,b)=>a.name.localeCompare(b.name,'ru'));
 $(id).replaceChildren(new Option('Все доступные книги',''),...shelves.map(s=>new Option(s.name,String(s.id))),new Option('Книги без полки','unshelved'));
 $(id).value=String(selected||'');if($(id).selectedIndex<0)$(id).value='';
}
function updatePublicationPath(){
 if(!bookContext)return;
 const book=originalBooks().find(b=>b.id===Number($('book-original-book').value));
 const select=$('book-original-chapter'),chapter=select.selectedOptions[0],title=$('book-title').value.trim();
 const valid=book&&chapter&&select.value!==''&&!select.disabled&&title;
 const conflict=book&&bookTargets.some(p=>p.book_id===book.id);if(conflict)$('book-links-panel').open=true;
 $('book-destination-path').textContent=conflict?'Эта книга уже выбрана для дополнительной ссылки. Уберите её из плана ссылок.':valid?PublicationChoices.path(book.name,select.value==='0'?'':chapter.textContent,title,selectedShelf('book-original-shelf')):'Выберите книгу, главу и название страницы.';
 $('book-preview').disabled=!!conflict||!valid||!bookContext.meeting.has_protocol||bookContext.meeting.generation_state!=='done';
}
function invalidateBook(){bookRevision++;bookToken=null;$('book-preview-panel').hidden=true;$('book-confirm').disabled=true;updatePublicationPath();}
function renderOriginalBooks(selected=$('book-original-book').value){
 const books=PublicationChoices.books(bookCatalogue,{original:true,shelf:$('book-original-shelf').value});
 $('book-original-book').replaceChildren(new Option('Выберите книгу',''),...books.map(b=>new Option(b.name,String(b.id))));
 $('book-original-book').value=books.some(b=>String(b.id)===String(selected))?String(selected):'';updatePublicationPath();
}
function showBookTargets(){
 $('book-references').replaceChildren();
 for(const place of bookTargets){
  const row=element('div','book-ref'),remove=element('button','button','Не публиковать здесь');
  remove.onclick=()=>{bookTargets=bookTargets.filter(x=>x!==place);showBookTargets();invalidateBook();};
  row.append(element('span','',PublicationChoices.path(place.book_name,place.chapter_name,'',place.shelf_name)+(place.mode==='include'?' · Встроенный текст':' · Ссылка')),remove);$('book-references').append(row);
 }
 $('book-links-count').textContent=bookTargets.length?'В списке: '+bookTargets.length:'Не выбраны';
 if(!bookTargets.length)$('book-references').textContent='Другие книги не выбраны. Протокол будет только в основной книге.';
}
async function loadOriginalChapters(chosen){
 const ticket=++originalChapterTicket,route=bookRoute,bookId=Number($('book-original-book').value),select=$('book-original-chapter');
 select.disabled=true;select.replaceChildren(new Option('Загружаем главы…',''));$('book-original-create-chapter').hidden=true;updatePublicationPath();
 if(!bookId){select.replaceChildren(new Option('Сначала выберите книгу',''));updatePublicationPath();return;}
 const canonical=bookId===bookCatalogue.original_book.id;
 try{
  const data=canonical?{chapters:bookCatalogue.chapters}:await command('book_catalog',{book_id:bookId});
  if(ticket!==originalChapterTicket||route!==bookRoute||Number($('book-original-book').value)!==bookId)return;
  const chapters=data.chapters;
  select.replaceChildren(...(canonical?[new Option('Прямо в книге — без главы','0')]:[new Option(chapters.length?'Выберите главу':'В книге пока нет раздела встреч','')]),...chapters.map(c=>new Option(c.name,String(c.id))));
  const desired=chosen??(canonical?0:chapters.length===1?chapters[0].id:'');select.value=String(desired);
  if(select.selectedIndex<0)select.value=canonical?'0':'';
  select.disabled=!canonical&&!chapters.length;
  $('book-original-chapter-hint').textContent=canonical?'Можно выбрать главу или разместить страницу прямо в книге.':chapters.length?'Выберите раздел книги, предназначенный для протоколов встреч.':'Сначала создайте раздел встреч. Без подтверждения ничего не создаётся.';
  $('book-original-create-chapter').hidden=canonical||!!chapters.length;
  if(!canonical&&!chapters.length){$('book-original-create-chapter').dataset.name=data.new_chapter_name;$('book-original-create-chapter').textContent='Создать главу «'+data.new_chapter_name+'»';}
  updatePublicationPath();
 }catch(e){if(ticket===originalChapterTicket){select.replaceChildren(new Option('Не удалось загрузить главы',''));updatePublicationPath();}throw e;}
}
async function loadBook(id){
 const ticket=++bookRoute;
 if(!await confirmDiscard('all')){history.replaceState(null,'','#');return;}
 if($('detail').open){$('editor-panel').hidden=true;$('participants-panel').hidden=true;$('detail').close();}
 $('meetings-page').hidden=true;$('bookstack-page').hidden=false;$('book-result').hidden=true;$('book-notice').hidden=true;bookContext=null;invalidateBook();
 $('book-meeting-title').textContent='Загружаем встречу и доступные книги…';$('book-preview').disabled=true;
 try{
  const [meeting,catalogue,saved]=await Promise.all([api('/api/meetings/'+encodeURIComponent(id)),command('book_catalog'),command('book_state',{material_id:id})]);
  if(ticket!==bookRoute)return;bookContext={id,meeting,saved};bookCatalogue=catalogue;document.querySelectorAll('.sidebar .nav').forEach(n=>n.classList.remove('active'));$('nav-library').classList.add('active');
  $('book-meeting-title').textContent=meeting.title;$('book-title').value=saved.title;

  let originalId=saved.original_book_id||catalogue.original_book.id,chapterId=saved.original_chapter_id;
  const suggestion=saved.suggestion;
  if(!saved.url&&suggestion?.status==='matched'){$('book-title').value=suggestion.title;if(suggestion.rule.mode==='full'){originalId=suggestion.place.book_id;chapterId=suggestion.place.chapter_id;}}
  const memberships=originalBooks().find(b=>b.id===originalId)?.shelf_ids||[];
  const shelf=bookCatalogue.shelves.find(s=>memberships.includes(s.id));
  renderShelfChoices('book-original-shelf',shelf?.id);renderShelfChoices('book-reference-shelf');
  renderOriginalBooks(originalId);$('book-original-book').disabled=!!saved.url;$('book-original-shelf').disabled=!!saved.url;await loadOriginalChapters(chapterId);
  $('book-routing-hint').textContent=saved.url?'Протокол уже опубликован в этой книге. Перед обновлением проверьте главу и текст.':suggestion?.status==='matched'?suggestion.message+' · '+PublicationChoices.path(suggestion.place.book_name,suggestion.place.chapter_name,''):['ambiguous','blocked'].includes(suggestion?.status)?suggestion.message:'Для этой встречи место пока не настроено. Выберите книгу и главу ниже.';
  $('book-reference-mode').value='include';renderReferenceBooks();
  $('book-existing').replaceChildren();$('book-existing-links').replaceChildren();
  if(saved.url){const a=element('a','','Открыть опубликованный протокол ↗');a.href=saved.url;a.target='_blank';a.rel='noopener';$('book-existing').append(a);}
  bookTargets=[];if(!saved.url&&suggestion?.status==='matched'&&suggestion.rule.mode==='link')bookTargets.push(suggestion.place);
  for(const link of saved.links){
   const name=catalogue.books.find(b=>b.id===link.book_id)?.name||'Книга '+link.book_id;
   const row=element('p','muted',name+': '+(link.state==='published'?'дополнительная страница опубликована':'результат прежней публикации требует проверки'));
   if(link.url){const a=element('a','',' Открыть ↗');a.href=link.url;a.target='_blank';a.rel='noopener';row.append(a);}$('book-existing-links').append(row);
  }
  showBookTargets();$('book-links-panel').open=bookTargets.length>0||saved.links.length>0;updatePublicationPath();
  if(!meeting.has_protocol||meeting.generation_state!=='done')bookNotice('Место можно выбрать сейчас. Предпросмотр станет доступен после готовности протокола.');
 }catch(e){if(ticket===bookRoute)bookNotice(e.message,true);}
}
$('open-bookstack').onclick=()=>{if(current)location.hash='bookstack/'+encodeURIComponent(current.id);};
$('book-back').onclick=()=>{const id=bookContext?.id;location.hash='';if(id)openMeeting(id);};
$('book-title').oninput=invalidateBook;
$('book-original-shelf').onchange=()=>{renderOriginalBooks();invalidateBook();$('book-routing-hint').textContent='Выберите книгу на этой полке, затем главу.';renderReferenceBooks();loadOriginalChapters().catch(e=>bookNotice(e.message,true));};
$('book-original-chapter').onchange=()=>{invalidateBook();$('book-routing-hint').textContent='Место публикации выбрано вручную.';};
$('book-original-book').onchange=()=>{invalidateBook();$('book-routing-hint').textContent='Место публикации выбрано вручную.';renderReferenceBooks();loadOriginalChapters().catch(e=>bookNotice(e.message,true));};

function renderReferenceBooks(){
 const books=PublicationChoices.books(bookCatalogue,{shelf:$('book-reference-shelf').value}).filter(b=>b.id!==Number($('book-original-book').value));
 $('book-reference-book').replaceChildren(new Option('Выберите книгу',''),...books.map(b=>new Option(b.name+(b.has_meeting_chapter?'':' — раздел ещё не создан'),String(b.id))));
 $('book-reference-chapter').replaceChildren(new Option('Сначала выберите книгу',''));$('book-add-reference').disabled=true;$('book-create-chapter').hidden=true;
 $('book-chapter-hint').textContent=!books.length?($('book-reference-shelf').value?'Других доступных книг здесь нет. Выберите другую полку или «Все доступные книги».':'Других рабочих книг пока нет. Создайте книгу в разделе BookStack или настройте рабочий каталог.'):'';
}
$('book-reference-shelf').onchange=renderReferenceBooks;

async function loadReferenceChapters(chosen){
 const id=$('book-reference-book').value,route=bookRoute;$('book-create-chapter').hidden=true;$('book-reference-chapter').replaceChildren(new Option('Загружаем главы…',''));$('book-add-reference').disabled=true;
 if(!id){$('book-reference-chapter').replaceChildren(new Option('Сначала выберите книгу',''));return;}
 try{const data=await command('book_catalog',{book_id:Number(id)});if($('book-reference-book').value!==id||route!==bookRoute)return;
  $('book-reference-chapter').replaceChildren(...data.chapters.map(c=>new Option(c.name,String(c.id))));if(chosen)$('book-reference-chapter').value=String(chosen);newChapterName=data.new_chapter_name;
  $('book-add-reference').disabled=!data.chapters.length;$('book-create-chapter').hidden=!!data.chapters.length;
  if(!data.chapters.length)$('book-reference-chapter').replaceChildren(new Option('В книге пока нет раздела встреч',''));
  $('book-chapter-hint').textContent=data.chapters.length?'Выберите ниже встроенный текст или обычную ссылку на основной протокол.':'Можно создать раздел «'+newChapterName+'» после подтверждения.';
 }catch(e){bookNotice(e.message,true);}
}
$('book-reference-book').onchange=()=>loadReferenceChapters();
function openChapterCreate(kind,book,name){if(!book)return;createChapterKind=kind;createChapterTarget={book_id:book.id,book_name:book.name,chapter_name:name,confirm:true,route:bookRoute};$('book-create-description').textContent=book.name+' → '+name;$('book-create-error').textContent='';$('book-create-dialog').showModal();}
$('book-create-chapter').onclick=()=>openChapterCreate('reference',bookCatalogue.books.find(b=>b.id===Number($('book-reference-book').value)),newChapterName);
$('book-original-create-chapter').onclick=()=>openChapterCreate('original',originalBooks().find(b=>b.id===Number($('book-original-book').value)),$('book-original-create-chapter').dataset.name);
$('book-create-cancel').onclick=()=>$('book-create-dialog').close();
$('book-create-confirm').onclick=()=>busy($('book-create-confirm'),async()=>{
 if(!createChapterTarget||createChapterTarget.route!==bookRoute)throw Error('Встреча изменилась. Выберите книгу заново.');
 const target=createChapterTarget,kind=createChapterKind;
 const result=await command('book_create_chapter',target);
 notifyUser('Глава «'+result.name+'» создана в книге «'+target.book_name+'».',false,'book-chapter-'+target.book_id+'-'+result.id);
 if(target.route!==bookRoute||createChapterTarget!==target)return;
 $('book-create-dialog').close();const b=bookCatalogue.books.find(b=>b.id===target.book_id);if(b)b.has_meeting_chapter=true;
 for(const option of $('book-reference-book').options)if(option.value===String(target.book_id))option.textContent=target.book_name;
 if(kind==='original')await loadOriginalChapters(result.id);else await loadReferenceChapters(result.id);invalidateBook();
},text=>$('book-create-error').textContent=text);
$('book-add-reference').onclick=()=>{
 const book=bookCatalogue?.books.find(b=>b.id===Number($('book-reference-book').value)),chapter=Number($('book-reference-chapter').value);
 if(!book||!chapter){bookNotice('Выберите книгу и главу дополнительного места.',true);return;}
 if(bookTargets.some(p=>p.book_id===book.id&&p.chapter_id===chapter)){bookNotice('Это место уже добавлено.',true);return;}
 if(bookTargets.length>=8){bookNotice('Можно добавить до восьми мест.',true);return;}
 const select=$('book-reference-chapter');bookTargets.push({book_id:book.id,book_name:book.name,chapter_id:chapter,chapter_name:select.selectedOptions[0].textContent,shelf_name:selectedShelf('book-reference-shelf'),mode:$('book-reference-mode').value});showBookTargets();invalidateBook();
};
$('book-preview').onclick=()=>busy($('book-preview'),async()=>{
 if(!bookContext)return;const id=bookContext.id,revision=bookRevision;
 const data=await command('book_preview',{material_id:id,title:$('book-title').value,original_book_id:Number($('book-original-book').value),chapter_id:Number($('book-original-chapter').value),references:bookTargets.map(p=>({book_id:p.book_id,chapter_id:p.chapter_id,mode:p.mode||'link'}))});
 if(bookContext?.id!==id||revision!==bookRevision)return;bookToken=data.token;$('book-preview-title').textContent=data.title;renderMarkdown(data.text,$('book-preview-content'));
 const lines=['Полный протокол: '+PublicationChoices.path(data.original.book_name,data.original.chapter_id?data.original.chapter_name:'',data.title,selectedShelf('book-original-shelf')),...data.references.map(p=>(p.mode==='include'?'Показать встроенный текст: ':p.page_id?'Обновить ссылку: ':'Создать ссылку: ')+PublicationChoices.path(p.book_name,p.chapter_name,'',p.shelf_name))];
 $('book-plan').replaceChildren(...lines.map(t=>element('p','',t)));$('book-previous').hidden=!data.previous_text;if(data.previous_text)renderMarkdown(data.previous_text,$('book-previous-content'));
 $('book-preview-panel').hidden=false;$('book-confirm').disabled=false;$('book-preview-panel').scrollIntoView({behavior:'smooth',block:'start'});
},text=>bookNotice(text,true));
$('book-confirm').onclick=async()=>{
 if(!bookToken||!bookContext)return;const token=bookToken;bookToken=null;$('book-confirm').disabled=true;$('book-result').hidden=false;$('book-result').textContent='Публикуем подтверждённый план…';
 try{const data=await command('book_confirm',{material_id:bookContext.id,token});$('book-result').replaceChildren(element('h2','',data.partial?'Протокол опубликован, часть ссылок требует проверки':'Публикация завершена'));
 const a=element('a','','Открыть опубликованный протокол ↗');a.href=data.url;a.target='_blank';a.rel='noopener';$('book-result').append(a);
 for(const place of data.references){if(place.ok){const link=element('a','','Открыть дополнительную страницу: '+place.book+' → '+place.chapter+' ↗');link.href=place.url;link.target='_blank';link.rel='noopener';$('book-result').append(link);}else $('book-result').append(element('p','',place.book+' → '+place.chapter+': '+place.error));}
 $('book-result').scrollIntoView({behavior:'smooth',block:'center'});
 }catch(e){$('book-result').textContent=e.message+' Перед повтором проверьте результат в BookStack.';}
};
function bookNavigation(){const match=location.hash.match(/^#bookstack\/([A-Za-z0-9_-]{8,80})$/);if(match)loadBook(match[1]);else{bookRoute++;$('bookstack-page').hidden=true;$('meetings-page').hidden=false;if(!location.hash)$('nav-meetings').classList.add('active');}}
window.addEventListener('hashchange',bookNavigation);
$('nav-meetings').onclick=()=>{location.hash='';bookNavigation();window.scrollTo({top:0,behavior:'smooth'});};
if(location.hash.startsWith('#bookstack/'))bookNavigation();

// Links from Bitrix open the exact meeting after the UI has initialized.
const linkedMeeting=new URLSearchParams(location.search).get('meeting');if(linkedMeeting&&/^[A-Za-z0-9_-]{8,80}$/.test(linkedMeeting)&&!location.hash.startsWith('#bookstack/'))openMeeting(linkedMeeting);
