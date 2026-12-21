let taskIssues={};
let taskRows=[],taskMeetings=[],taskEditing=null,taskToken=null,taskView="draft",taskLoading=false,taskBaseline=null;
async function loadTasks(){try{const d=await command('task_list');taskChanges(d.tasks);taskRows=d.tasks;taskMeetings=d.meetings;
 const project=$('tasks-project'),saved=project.value;
 project.replaceChildren(new Option('Все проекты',''),...[...new Set(taskMeetings.map(m=>m.project).filter(Boolean))].sort().map(x=>new Option(x,x)));
 project.value=saved;if(project.selectedIndex<0)project.value='';
 if($('detail').open&&current&&tab==='orders')drawOrders($('document'),current);
 const chosen=$('tasks-meeting').value;$('tasks-meeting').replaceChildren(new Option('Все встречи',''),...d.meetings.map(m=>new Option(m.title,m.id)));$('tasks-meeting').value=chosen;taskAssigneeFilter();renderTasks();}catch(e){$('tasks-notice').textContent=e.message;throw e;}}
function countSelectedTasks(){
 const count=document.querySelectorAll('#tasks-list [data-task-id]:checked').length;
 $('tasks-preview').textContent=count?'Предпросмотр · '+count:'Предпросмотр';
 $('tasks-preview').disabled=!count||!!$('tasks-preview').dataset.busy;
}
$('task-search').oninput=renderTasks;
$('tasks-list').addEventListener('change',countSelectedTasks);
function renderTasks(){
 const mid=$('tasks-meeting').value,state=$('tasks-state').value,selected=new Set([...$('tasks-list').querySelectorAll('[data-task-id]:checked')].map(x=>x.dataset.taskId));$('tasks-list').replaceChildren();
 for(const view of ['draft','created','late','done','attention'])$('task-'+view+'-count').textContent=taskRows.filter(r=>(!mid||r.material_id===mid)&&inView(r,view,view==='draft'?state:'')&&taskMatches(r)).length;
 $('tasks-state').hidden=taskView!=='draft';$('tasks-draft-steps').hidden=taskView!=='draft';
 for(const id of ['tasks-import','tasks-new','tasks-preview'])$(id).hidden=taskView!=='draft';
 $('tasks-view-hint').textContent={draft:'Черновики находятся только на сайте. В Битрикс24 они появятся после подтверждения создания.',created:'Эти задачи уже созданы в Битрикс24. Статусы обновляются автоматически; изменения сохраняются в самой задаче.',done:'Выполненные задачи Битрикс24.',late:'Активные задачи с истёкшим сроком.',attention:'Проверьте исполнителей, ошибки синхронизации и неподтверждённые операции.'}[taskView];
 $('tasks-import').disabled=!mid||taskMeetings.find(m=>m.id===mid)?.ready===false;
 $('tasks-import').title=mid?($('tasks-import').disabled?'Сначала создайте протокол':''):'Сначала выберите встречу';
 for(const r of taskRows.filter(r=>(!mid||r.material_id===mid)&&inView(r,taskView,state)&&taskMatches(r))){
  $('tasks-list').append(taskCard(r,selected,false));
 }
 countSelectedTasks();

}
function editTask(row){taskEditing=row;$('task-editor-heading').textContent=row?.state==='created'?'Задача в Битрикс24':'Черновик задачи';$('task-save').textContent=row?.state==='created'?'Сохранить в Битрикс24':'Сохранить черновик';$('task-edit-meeting').replaceChildren(...taskMeetings.map(m=>new Option(m.title,m.id)));$('task-edit-meeting').value=row?.material_id||($('detail').open?current?.id:$('tasks-meeting').value)||taskMeetings[0]?.id||'';$('task-edit-meeting').disabled=!!row||$('detail').open;$('task-title').value=row?.value.title||'';$('task-description').value=row?.value.description||'';$('task-deadline').value=row?.value.deadline||'';$('task-person').replaceChildren(new Option('Не назначен',''),...(row?.value.assignee&&!technical(row.value.assignee,row.value.assignee_name)?[new Option(row.value.assignee_name||'Выбранный сотрудник',row.value.assignee)]:[]));$('task-person').value=technical(row?.value.assignee,row?.value.assignee_name)?'':row?.value.assignee||'';$('task-error').textContent='';$('task-edit-dialog').showModal();}
$('task-save').onclick=()=>busy($('task-save'),async()=>{
 const data={id:taskEditing?.id,version:taskEditing?.version,material_id:$('task-edit-meeting').value,title:$('task-title').value,description:$('task-description').value,assignee:$('task-person').value,deadline:$('task-deadline').value};
 let result;
 if(taskEditing?.state==='created'){
  const preview=await command('task_remote_preview',{...data,fingerprint:taskEditing.fingerprint});
  if(!await taskConfirm('Сохранить изменения задачи «'+data.title+'» в Битрикс24? Исполнитель: '+preview.value.assignee_name+'. Срок: '+(data.deadline||'без срока')+'.'))return;
  result=await command('task_remote_confirm',{token:preview.token});
 }else result=await command('task_save',data);
 notifyUser(result.message,false,'task-save');$('task-edit-dialog').close();await loadTasks();
},text=>{$('task-error').textContent=text;notifyUser(text,true,'task-save');});
$('task-close').onclick=()=>$('task-edit-dialog').close();$('tasks-new').onclick=()=>editTask(null);$('tasks-meeting').onchange=renderTasks;$('tasks-state').onchange=renderTasks;
$('tasks-import').onclick=()=>busy($('tasks-import'),async()=>{if(!$('tasks-meeting').value)throw Error('Сначала выберите встречу.');const d=await command('task_import',{material_id:$('tasks-meeting').value});$('tasks-notice').textContent=d.message;await loadTasks();},text=>$('tasks-notice').textContent=text);
$('tasks-preview').onclick=()=>previewOrders($('tasks-preview'),$('tasks-list'),$('tasks-notice'));
function previewOrders(button,list,notice){return busy(button,async()=>{taskToken=null;const ids=[...list.querySelectorAll('[data-task-id]:checked')].map(x=>x.dataset.taskId);const d=await command('task_preview',{ids});taskToken=d.token;renderTaskPreview(d.tasks);$('tasks-confirm').disabled=false;$('tasks-confirm-result').textContent='';$('tasks-confirm-result').hidden=true;$('tasks-confirm-dialog').showModal();},text=>notice.textContent=text);}
$('tasks-cancel').onclick=()=>{$('tasks-confirm-dialog').close();taskToken=null;};$('tasks-confirm').onclick=async()=>{if(!taskToken)return;const token=taskToken;taskToken=null;$('tasks-confirm-result').hidden=false;$('tasks-confirm-result').textContent='Создаём задачи в Битрикс24…';$('tasks-confirm').disabled=true;try{const d=await command('task_confirm',{token});$('tasks-confirm-result').textContent=d.message+' Создано: '+d.tasks.filter(t=>t.ok).length+'. Требует проверки: '+d.tasks.filter(t=>!t.ok).length;await loadTasks();}catch(e){$('tasks-confirm-result').textContent=e.message;}};
const remoteTaskLabels={'1':'Новая','2':'Ожидает выполнения','3':'Выполняется','4':'Ждёт контроля','5':'Завершена','6':'Отложена','7':'Отклонена'};
function taskDeadline(r){return r.state==='created'&&r.remote?r.remote.deadline:r.value.deadline;}
function taskDateLabel(r){const due=taskDeadline(r);return due?'Срок: '+new Date(due.length===10?due+'T18:00:00+03:00':due).toLocaleDateString('ru-RU',{timeZone:'Europe/Moscow'}):'Без срока';}
function taskOverdue(r){const d=taskDeadline(r);return !!d&&r.state!=='discarded'&&!['5','7'].includes(r.remote?.status)&&new Date(d.length===10?d+'T18:00:00+03:00':d).getTime()<Date.now();}
function taskMatches(r){
 if($('tasks-project').value&&taskMeetings.find(m=>m.id===r.material_id)?.project!==$('tasks-project').value)return false;
 const q=$('task-search').value.trim().toLocaleLowerCase('ru');
 if(q&&![r.value.title,r.value.description,r.value.assignee_name].join(' ').toLocaleLowerCase('ru').includes(q))return false;
 const a=$('tasks-assignee').value,d=$('tasks-due').value,remote=$('tasks-remote-state').value;
 const assignee=r.state==='created'&&r.remote?r.remote.assignee:r.value.assignee;
 if(a&&(a==='none'?!!assignee:assignee!==a))return false;
 if(remote&&(r.state!=='created'||(remote==='unknown'?!!r.remote:r.remote?.status!==remote)))return false;
 const due=taskDeadline(r);const today=new Intl.DateTimeFormat('sv-SE',{timeZone:'Europe/Moscow'}).format(new Date());
 const day=due?new Intl.DateTimeFormat('sv-SE',{timeZone:'Europe/Moscow'}).format(new Date(due.length===10?due+'T12:00:00+03:00':due)):'';
 if(d==='none'&&due||d==='overdue'&&!taskOverdue(r)||d==='today'&&day!==today)return false;
 if(d==='week'){const end=new Date(today+'T12:00:00+03:00');end.setUTCDate(end.getUTCDate()+6);if(!day||day<today||day>end.toISOString().slice(0,10))return false;}
 return true;
}
function taskAssigneeFilter(){const selected=$('tasks-assignee').value,names=new Map();for(const r of taskRows){const id=r.state==='created'&&r.remote?r.remote.assignee:r.value.assignee;if(id)names.set(id,r.value.assignee===id?r.value.assignee_name||('Сотрудник #'+id):'Сотрудник #'+id);}$('tasks-assignee').replaceChildren(new Option('Все исполнители',''),new Option('Не назначен','none'),...[...names].sort((a,b)=>a[1].localeCompare(b[1],'ru')).map(([id,name])=>new Option(name,id)));$('tasks-assignee').value=selected;}
for(const id of ['tasks-project','tasks-assignee','tasks-due','tasks-remote-state'])$(id).onchange=()=>{renderTasks();taskFilterCount();};
function taskFilterCount(){const n=['tasks-project','tasks-assignee','tasks-due','tasks-remote-state'].filter(id=>$(id).value).length;$('tasks-filter-count').textContent=n?'· '+n:'';}
$('tasks-reset').onclick=()=>{$('task-search').value='';for(const id of ['tasks-project','tasks-assignee','tasks-due','tasks-remote-state'])$(id).value='';taskFilterCount();renderTasks();};
function taskDestination(r){const id=r.remote?.group_id;return id&&id!=='0'?'Проект Битрикс24 · ID '+id:'Личные задачи исполнителя · без проекта';}
function taskChanges(rows){const next=new Map(rows.map(r=>[r.id,JSON.stringify([r.state,r.remote?.status,r.remote?.deadline,r.value.title])]));if(taskBaseline){const changed=rows.filter(r=>taskBaseline.has(r.id)&&taskBaseline.get(r.id)!==next.get(r.id));if(changed.length)notifyUser(changed.length===1?'Обновлена задача «'+changed[0].value.title+'».':'Обновлено задач: '+changed.length+'.',false,'task-auto');}taskBaseline=next;}
async function refreshTaskData(){if(taskLoading)return;taskLoading=true;try{
 await loadTasks();
 if(taskRows.some(r=>r.state==='created')){const d=await command('task_sync',{auto:true});taskIssues={...taskIssues,...d.issues};for(const id of d.synced||[])delete taskIssues[id];await loadTasks();}
 $('tasks-auto-status').textContent=Object.keys(taskIssues).length?'Статус не обновлён у задач · '+Object.keys(taskIssues).length:'Автообновление · '+new Date().toLocaleTimeString('ru-RU',{hour:'2-digit',minute:'2-digit'});
 }catch(e){notifyUser(e.message,true,'task-sync');$('tasks-auto-status').textContent='Обновление временно недоступно';}finally{taskLoading=false;}}
for(const button of document.querySelectorAll('[data-task-view]'))button.onclick=()=>{taskView=button.dataset.taskView;for(const b of document.querySelectorAll('[data-task-view]')){b.classList.toggle('selected',b===button);b.setAttribute('aria-selected',String(b===button));}$('tasks-state').value='';renderTasks();};
setInterval(()=>{if(location.hash==='#tasks'&&!document.hidden&&!document.querySelector('dialog[open]'))refreshTaskData();},60000);
window.addEventListener('focus',()=>{if(location.hash==='#tasks'&&!document.querySelector('dialog[open]'))refreshTaskData();});

function tasksRoute(){const active=location.hash==='#tasks';$('tasks-page').hidden=!active;$('nav-tasks').classList.toggle('active',active);if(active){for(const id of ['meetings-page','folders-page','library-page','bookstack-page','activity-page-section'])$(id).hidden=true;$('nav-meetings').classList.remove('active');document.querySelector('.breadcrumb strong').textContent='Задачи';refreshTaskData();}}
$('nav-tasks').onclick=()=>{location.hash='tasks';};window.addEventListener('hashchange',tasksRoute);tasksRoute();

let taskOriginal='',taskPeopleSeq=0;
function taskFormSnapshot(){return JSON.stringify(['task-title','task-description','task-person','task-deadline','task-edit-meeting'].map(id=>$(id).value));}
async function taskLoadPeople(){
 const seq=++taskPeopleSeq;const chosen=$('task-person').value;const label=$('task-person').selectedOptions[0]?.text;
 $('task-people-status').textContent='Загружаем список сотрудников…';$('task-people-retry').hidden=true;
 try{let all=[],offset=0;for(let page=0;page<334;page++){
  const data=await command('people',{query:'',offset});if(seq!==taskPeopleSeq)return;all.push(...data.people.filter(p=>!technical(p.id,p.name)));if(!data.more)break;offset+=30;
  if(page===333)throw Error('Список слишком большой. Обратитесь к администратору.');
 }
 const select=$('task-person');const current=select.value;const currentLabel=select.selectedOptions[0]?.text;
 const hint=taskEditing?.origin?.suggestion;
 const names=new Map(all.map(p=>[String(p.id),p.name]));if(current&&!technical(current,currentLabel)&&!names.has(current))names.set(current,currentLabel);
 select.replaceChildren(new Option('Не назначен',''),...[...names].sort((a,b)=>a[1].localeCompare(b[1],'ru')).map(([id,name])=>new Option(name,id)));
 select.value=names.has(current)?current:'';
 if(!current&&hint&&hint.trim().split(/\s+/).length>=2){
  const key=s=>s.toLowerCase().trim().split(/\s+/).sort().join(' ');
  const match=all.filter(p=>key(p.name)===key(hint));
  if(match.length===1){select.value=String(match[0].id);$('task-people-status').textContent='Предложено по полному имени из протокола. Проверьте сотрудника перед сохранением.';return;}
 }
 $('task-people-status').textContent='Выберите сотрудника из списка. Загружено: '+all.length+'.';
 }catch(e){if(seq===taskPeopleSeq){$('task-people-status').textContent='Не удалось загрузить список: '+e.message;$('task-people-retry').hidden=false;}}
}
const editTaskBase=editTask;editTask=row=>{editTaskBase(row);taskOriginal=taskFormSnapshot();taskLoadPeople();};
$('task-people-retry').onclick=taskLoadPeople;
async function closeTaskEditor(){if(taskFormSnapshot()!==taskOriginal&&!await taskConfirm('Закрыть задачу без сохранения изменений?'))return;$('task-edit-dialog').close();taskPeopleSeq++;}
$('task-close').onclick=closeTaskEditor;$('task-edit-dialog').addEventListener('cancel',e=>{e.preventDefault();closeTaskEditor();});

let taskConfirmResolve=null;
function taskConfirm(text){$('task-confirm-text').textContent=text;$('task-confirm-small').showModal();return new Promise(resolve=>taskConfirmResolve=resolve);}
function taskConfirmAnswer(value){$('task-confirm-small').close();const resolve=taskConfirmResolve;taskConfirmResolve=null;if(resolve)resolve(value);}
$('task-confirm-no').onclick=()=>taskConfirmAnswer(false);$('task-confirm-yes').onclick=()=>taskConfirmAnswer(true);$('task-confirm-small').addEventListener('cancel',e=>{e.preventDefault();taskConfirmAnswer(false);});

function renderTaskPreview(tasks){
 $('tasks-preview-count').textContent='Будет создано задач: '+tasks.length;
 $('tasks-confirm').textContent=tasks.length===1?'Создать задачу':'Создать задачи ('+tasks.length+')';
 $('tasks-plan').replaceChildren(...tasks.map((t,index)=>{
  const card=element('article','task-preview-card');const top=element('div','task-preview-card-title');
  top.append(element('span','task-preview-number',String(index+1)),element('h3','',t.title));card.append(top);
  if(t.description)card.append(element('p','task-preview-description',t.description));
  const meta=element('dl','task-preview-meta');
  for(const [label,value] of [['Размещение','Личные задачи · без проекта'],['Исполнитель',t.assignee_name],['Срок',t.deadline?new Date(t.deadline+'T12:00:00+03:00').toLocaleDateString('ru-RU',{timeZone:'Europe/Moscow'})+' · до 18:00 МСК':'Без срока']]){
   const item=element('div');item.append(element('dt','',label),element('dd','',value));meta.append(item);
  }card.append(meta);return card;
 }));
}
$('tasks-preview-close').onclick=()=>{$('tasks-confirm-dialog').close();taskToken=null;};
$('tasks-confirm-dialog').addEventListener('cancel',()=>{taskToken=null;});
function taskCard(r,selected,inside){
  const card=element('article','book-panel'),label=element('label','action-row'),check=element('input');check.type='checkbox';check.dataset.taskId=r.id;check.disabled=r.state!=='draft'||needsPerson(r);check.hidden=r.state!=='draft';check.checked=!check.disabled&&selected.has(r.id);check.hidden=check.hidden||(!inside&&taskView!=='draft');label.append(check,element('h3','',r.value.title));card.append(label,element('p','muted',taskMeetings.find(m=>m.id===r.material_id)?.title||'Встреча'),element('p','task-description-body',r.value.description),element('p','muted',(r.value.assignee?(r.value.assignee_name||'Исполнитель выбран'):'Исполнитель не назначен')+' · '+taskDateLabel(r)));
  const status={draft:'Черновик — задача ещё не создана',creating:'Создание ещё не подтверждено. Проверьте Битрикс24; повтор заблокирован.',created:'Задача создана в Битрикс24',discarded:'Поручение убрано из рабочего списка',attention:'Создание не подтверждено. Проверьте Битрикс24; повтор заблокирован.'};if(r.state!=='draft')card.append(element('span','task-badge',r.state==='created'?(remoteTaskLabels[r.remote?.status]||'Статус не получен'):status[r.state]));
  if(taskIssues[r.id])card.append(element('p','task-sync-error',taskIssues[r.id]==='unavailable'?'Битрикс24 не вернул задачу. Проверьте по ссылке, доступна ли она. Сохранены последние данные.':'Не удалось обновить статус. Показаны последние данные.'));
  const desc=card.querySelector('.task-description-body');
  if(desc.textContent.length>130){
   const fold=element('details','task-fold');fold.open=!!document.getElementById('task-search').value;fold.append(element('summary','','Описание'),desc);card.insertBefore(fold,label.nextSibling);
  }
  if(taskOverdue(r)){card.classList.add('task-overdue');card.append(element('span','task-badge overdue','Срок прошёл'));}

  if(r.state==='created')card.append(element('p','task-destination',taskDestination(r)));const actions=element('div','task-card-actions');if(['draft','created'].includes(r.state)){const b=element('button','button','Редактировать');b.onclick=async()=>{try{if(r.state==='created'){const fresh=await command('task_remote_read',{id:r.id});editTask({...r,value:fresh.value,fingerprint:fresh.fingerprint});}else editTask(r);}catch(e){notifyUser(e.message,true,'task-edit');}};actions.append(b);}if(['draft','discarded'].includes(r.state)){const remove=element('button','button',r.state==='draft'?'Убрать':'Восстановить');remove.onclick=async()=>{if(!await taskConfirm(r.state==='draft'?'Убрать задачу «'+r.value.title+'»? Она останется в фильтре «Убранные поручения», откуда её можно восстановить.':'Восстановить задачу «'+r.value.title+'»?'))return;busy(remove,async()=>{await command(r.state==='draft'?'task_remove':'task_restore',{id:r.id});notifyUser(r.state==='draft'?'Черновик убран. Его можно восстановить в фильтре «Убранные поручения».':'Черновик восстановлен.',false,'task-remove');await loadTasks();},text=>$('tasks-notice').textContent=text);};actions.append(remove);}if(r.url){const a=element('a','button','Открыть задачу ↗');a.href=r.url;a.target='_blank';a.rel='noopener';actions.append(a);}const open=element('button','button','К встрече');open.onclick=()=>openMeeting(r.material_id);if(!inside)actions.append(open);taskExtras(card,r);card.append(actions);return card;

}

function technical(id,name){return String(id)===window.clerkSession?.service_id||/(?:^|\s)(транскрибатор|transcriber|бот|bot)(?:\s|$)/i.test(name||'')}
function needsPerson(r){return !r.value.assignee||technical(r.value.assignee,r.value.assignee_name)}
function inView(r,view,state){
 if(view==='draft')return r.state===(state||'draft');
 if(view==='attention')return ['creating','attention'].includes(r.state)||!!taskIssues[r.id]||r.state==='draft'&&needsPerson(r)||r.state==='created'&&r.remote?.status==='7';
 if(r.state!=='created')return false;
 if(view==='done')return r.remote?.status==='5';
 if(view==='late')return taskOverdue(r);
 return !['5','7'].includes(r.remote?.status);
}
function taskExtras(card,r){
 const origin=r.origin||{};
 if(r.state==='draft'&&needsPerson(r)){
  const pick=element('button','button',origin.suggestion?'Предложен исполнитель · '+origin.suggestion+' — выбрать':'Выбрать исполнителя');
  pick.onclick=()=>editTask(r);card.append(pick);
 }
 if(origin.source){
  const fold=element('details','task-fold');fold.append(element('summary','','Основание в протоколе'),element('p','',origin.source));
  if(origin.fragment)fold.append(element('strong','','Похожий фрагмент проверенной расшифровки'),element('p','',origin.fragment));
  card.append(fold);
 }
 if(r.history?.length){
  const fold=element('details','task-fold');fold.append(element('summary','','История изменений · '+r.history.length));
  for(const entry of [...r.history].reverse()){
   fold.append(element('p','',new Date(entry.at*1000).toLocaleString('ru-RU',{timeZone:'Europe/Moscow'})+' МСК · '+entry.actor+' · '+entry.event));
   for(const [field,a,b] of entry.changes)fold.append(element('div','muted',field+' · '+(field==='Статус'?remoteTaskLabels[a]||'—':a||'—')+' → '+(field==='Статус'?remoteTaskLabels[b]||'—':b||'—')));
  }
  card.append(fold);
 }
}
async function showOrders(root,item){
 root.textContent='Загружаем поручения…';
 try{await loadTasks()}catch(e){if(tab==='orders'&&current===item)root.textContent=e.message}
}
function drawOrders(root,item){
 const rows=taskRows.filter(r=>r.material_id===item.id&&r.state!=='discarded');
 const selected=new Set([...root.querySelectorAll('[data-task-id]:checked')].map(x=>x.dataset.taskId));
 const bar=element('div','action-row'),notice=element('p','muted'),list=element('div','meeting-orders');
 notice.setAttribute('role','status');
 const add=element('button','button','+ Добавить вручную'),preview=element('button','button primary','Предпросмотр'),take=element('button','button','Взять из протокола');
 add.onclick=()=>editTask(null);
 take.disabled=!item.has_protocol;
 take.onclick=()=>busy(take,async()=>{
  const d=await command('task_import',{material_id:item.id});await loadTasks();
  if(current===item&&tab==='orders')root.querySelector('[role=status]').textContent=d.message;
 },msg=>notice.textContent=msg);
 preview.onclick=()=>previewOrders(preview,list,notice);
 bar.append(take,add,preview);
 root.replaceChildren(element('h3','','Поручения · '+rows.length),element('p','muted',!item.has_protocol?'Протокола пока нет. Можно добавить поручение вручную.':rows.length?'Проверьте сроки и выберите исполнителей. Отметьте задачи для предпросмотра. Отправка в Битрикс24 только после подтверждения.':'Новые поручения появятся автоматически. Для старых встреч нажмите «Взять из протокола».'),bar,notice,list);
 for(const r of rows)list.append(taskCard(r,selected,true));
 function count(){const n=list.querySelectorAll('[data-task-id]:checked').length;preview.disabled=!n;preview.textContent=n?'Предпросмотр · '+n:'Предпросмотр'}
 list.onchange=count;count();
}
