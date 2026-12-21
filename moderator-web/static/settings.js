// Administration uses the same durable command API and role checks as meetings.
(()=>{
let allowed=false,loaded=false,loading=null,snapshot=null,version=null,names=[],selected=null,creating=false,baseline='',templateDirty=false,dialogAction=null,templateBusy=false;
const el=id=>document.getElementById(id);
function message(text,error=false){const box=el('settings-message');box.hidden=!text;box.textContent=text;box.classList.toggle('error',error);}
function templateError(text){el('settings-template-error').hidden=!text;el('settings-template-error').textContent=text;}
function dirty(){templateDirty=el('settings-template-text').value!==baseline;el('settings-template-dirty').textContent=templateDirty?'Есть несохранённые изменения':'';el('settings-template-count').textContent=el('settings-template-text').value.length.toLocaleString('ru-RU')+' / 20 000';el('settings-template-rename').disabled=templateBusy||!selected||creating||templateDirty||selected?.name==='По умолчанию';el('settings-template-delete').disabled=templateBusy||!selected||creating||selected?.name==='По умолчанию';el('settings-template-copy').disabled=templateBusy||!selected;}
function list(){const host=el('settings-template-list');host.replaceChildren();el('settings-template-total').textContent='('+names.length+')';for(const name of names){const b=document.createElement('button');b.type='button';b.textContent=name;b.className=!creating&&selected?.name===name?'active':'';b.onclick=()=>loadTemplate(name);host.append(b);}}
function edit(item,isNew=false){selected=item;creating=isNew;baseline=isNew?'':item.text;el('settings-template-name').value=item.name;el('settings-template-name').readOnly=!isNew;el('settings-template-text').value=item.text;el('settings-template-save').textContent=isNew?'Создать шаблон':'Сохранить текст';templateError('');dirty();list();}
async function loadTemplate(name){if(templateDirty&&!window.confirm('Открыть другой шаблон без сохранения текущих изменений?'))return;await action(el('settings-template-list'),async()=>edit(await command('template_read',{name})),true);}
async function action(button,fn,local=false){if(button.dataset.busy)return;button.dataset.busy='1';if(local){templateBusy=true;for(const c of document.querySelectorAll('#settings-templates input,#settings-templates textarea,#settings-templates button'))c.disabled=true;}const controls=button.matches('button')?[button]:[];for(const c of controls)c.disabled=true;try{return await fn();}catch(e){if(local)templateError(e.message);else message(e.message,true);}finally{delete button.dataset.busy;if(local){templateBusy=false;for(const c of document.querySelectorAll('#settings-templates input,#settings-templates textarea,#settings-templates button'))c.disabled=false;}for(const c of controls)c.disabled=false;dirty();}}
const changedForms=new Set();
for(const form of document.querySelectorAll('#settings-page form:not(#settings-template-form)')){
 form.addEventListener('input',()=>{changedForms.add(form);el('history-feedback').textContent=''});
}
const reloadHistory=settingsHistory(async target=>{
 if(templateDirty||changedForms.size)throw Error('Сначала сохраните изменения в формах или обновите страницу.');
 if(version!==target.version)throw Error('Настройки изменились. Обновите страницу перед откатом.');
 const result=await command('settings_save',{restore:target.id,version:target.version});
 renderConfig(result);
 for(const status of document.querySelectorAll('#settings-page form [role=status]'))status.textContent='';
 message('Настройки восстановлены.');
});
function renderConfig(data){changedForms.clear();snapshot=structuredClone(data.settings);version=data.version;const s=snapshot;
for(const key of ['automatic','suggestions','tenths'])el('settings-'+key).value=s.speakers?.[key]===false?'no':'yes';
el('settings-page-size').value=s.interface?.page_size||10;
el('settings-first-tab').value=s.interface?.first_tab||'auto';
el('settings-path-recordings').value=s.paths.recordings;el('settings-path-templates').value=s.paths.templates;el('settings-wait').value=s.recording.wait_for_people_seconds/60;el('settings-leave').value=s.recording.leave_empty_seconds;el('settings-record-max').value=s.recording.max_seconds/60;el('settings-process-max').value=s.processing.max_seconds/60;el('settings-document-path').textContent=data.storage;previewPaths();}
function previewPaths(){const host=el('settings-storage-preview');host.replaceChildren();for(const [label,value] of [['Пример папки встречи',el('settings-path-recordings').value+'/Встречи/ДД-ММ-ГГГГ/Название встречи'],['Пример файла шаблона',el('settings-path-templates').value+'/По умолчанию.md']]){const p=document.createElement('p');p.textContent=label+': '+value;host.append(p);}}
async function load(force=false){if(loading)return loading;if(loaded&&!force)return;if(force&&(templateDirty||changedForms.size)&&!window.confirm('Обновить настройки и потерять несохранённые изменения?'))return;loading=(async()=>{message('Загружаем настройки…');try{const [config,catalog]=await Promise.all([command('settings_read'),command('templates')]);renderConfig(config);names=catalog.templates;loaded=true;templateDirty=false;if(names.length)edit(await command('template_read',{name:names.includes(selected?.name)?selected.name:names[0]}));else edit({name:'',text:''},true);message('');await reloadHistory();}catch(e){message(e.message,true);}finally{loading=null;}})();return loading;}
function newTemplate(copy=false){if(templateBusy)return;if(!copy&&templateDirty&&!window.confirm('Создать новый шаблон без сохранения текущих изменений?'))return;edit({name:copy?(selected?.name||'Шаблон').slice(0,49)+' — копия':'',text:copy?el('settings-template-text').value:''},true);el('settings-template-name').focus();}
function openDialog(kind){if(!selected||creating)return;dialogAction=kind;const deletion=kind==='delete';el('settings-template-dialog-title').textContent=deletion?'Удалить шаблон?':'Переименовать шаблон';el('settings-template-dialog-explanation').textContent=deletion?'Готовые протоколы останутся. Для встреч с этим шаблоном будет выбран «По умолчанию». Текст удаляемого шаблона сохраняется в истории изменений.':'Выбор этого шаблона у встреч обновится. Название в истории готовых протоколов останется прежним.';el('settings-template-dialog-label').textContent=deletion?'Для подтверждения введите «'+selected.name+'»':'Новое название';el('settings-template-dialog-value').value=deletion?'':selected.name;el('settings-template-dialog-submit').textContent=deletion?'Удалить шаблон':'Переименовать';el('settings-template-dialog-error').hidden=true;el('settings-template-dialog').showModal();el('settings-template-dialog-value').focus();}
async function saveSection(section,form){if(!snapshot)return;const next=structuredClone(snapshot);if(section==='paths'){next.paths={recordings:el('settings-path-recordings').value.trim(),templates:el('settings-path-templates').value.trim()};}else if(section==='recording'){next.recording={wait_for_people_seconds:Number(el('settings-wait').value)*60,leave_empty_seconds:Number(el('settings-leave').value),max_seconds:Number(el('settings-record-max').value)*60};}else if(section==='speakers'){
 next.speakers=Object.fromEntries(['automatic','suggestions','tenths'].map(k=>[k,el('settings-'+k).value==='yes']));
}else if(section==='interface'){
 next.interface={page_size:Number(el('settings-page-size').value),first_tab:el('settings-first-tab').value};
}else next.processing={max_seconds:Number(el('settings-process-max').value)*60};const status=form.querySelector('[role=status]');
await action(form.querySelector('button[type=submit]'),async()=>{
 if(status)status.textContent='Сохраняем…';
 let result;
 try{result=await command('settings_save',{version,settings:next})}
 catch(error){if(status)status.textContent=error.message;throw error}
 if(status)status.textContent='Сохранено';
changedForms.delete(form);snapshot=structuredClone(result.settings);version=result.version;reloadHistory();message(status?'':result.message);if(section==='paths'){names=(await command('templates')).templates;list();} });}
function route(){const active=location.hash==='#settings'||location.hash.startsWith('#settings/');el('settings-page').hidden=!active||!allowed;el('nav-settings').classList.toggle('active',active&&allowed);if(!active)return;if(!allowed){const n=el('notice');n.hidden=false;n.textContent='Настройки доступны администратору.';return;}for(const id of ['tasks-page','activity-page-section','library-page','folders-page','meetings-page','bookstack-page'])el(id).hidden=true;for(const id of ['nav-meetings','nav-folders','nav-bookstack','nav-tasks','nav-activity'])el(id)?.classList.remove('active');document.querySelector('.breadcrumb strong').textContent='Настройки';load().then(()=>{const section=location.hash.split('/')[1];if(section)el('settings-'+section)?.scrollIntoView({behavior:'smooth',block:'start'});});for(const a of document.querySelectorAll('.settings-jumps a'))a.classList.toggle('active',a.hash===location.hash);}
el('nav-settings').onclick=()=>{location.hash='#settings';};el('settings-reload').onclick=()=>load(true);el('settings-template-new').onclick=()=>newTemplate();el('settings-template-copy').onclick=()=>newTemplate(true);el('settings-template-text').oninput=dirty;el('settings-template-name').oninput=dirty;el('settings-template-delete').onclick=()=>openDialog('delete');el('settings-template-rename').onclick=()=>openDialog('rename');el('settings-template-dialog-cancel').onclick=()=>el('settings-template-dialog').close();
el('settings-template-form').onsubmit=e=>{e.preventDefault();action(el('settings-template-save'),async()=>{const result=await command(creating?'template_create':'template_save',{name:el('settings-template-name').value.trim(),text:el('settings-template-text').value,version:selected?.version});names=(await command('templates')).templates;edit(result);message('Шаблон «'+result.name+'» сохранён.');},true);};
el('settings-template-dialog-form').onsubmit=e=>{e.preventDefault();const button=el('settings-template-dialog-submit');if(button.dataset.busy)return;button.dataset.busy='1';button.disabled=true;(async()=>{try{const value=el('settings-template-dialog-value').value;const result=await command(dialogAction==='delete'?'template_delete':'template_rename',{name:selected.name,version:selected.version,...(dialogAction==='delete'?{confirmation:value}:{new_name:value.trim()})});names=(await command('templates')).templates;templateDirty=false;el('settings-template-dialog').close();edit(dialogAction==='delete'?await command('template_read',{name:'По умолчанию'}):result);message(dialogAction==='delete'?'Шаблон удалён.':'Название шаблона изменено.');}catch(e){el('settings-template-dialog-error').hidden=false;el('settings-template-dialog-error').textContent=e.message;}finally{delete button.dataset.busy;button.disabled=false;}})();};
for(const [id,section] of [['settings-storage-form','paths'],['settings-recording-form','recording'],['settings-processing-form','processing'],['settings-speakers-form','speakers'],['settings-interface-form','interface']])el(id).onsubmit=e=>{e.preventDefault();saveSection(section,el(id));};for(const id of ['settings-path-recordings','settings-path-templates'])el(id).oninput=previewPaths;
el('settings-routing-open').onclick=()=>el('book-rules-open').click();window.addEventListener('hashchange',route);window.addEventListener('beforeunload',e=>{if(templateDirty){e.preventDefault();e.returnValue='';}});
(async()=>{try{const s=window.clerkSession||await api('/api/session');allowed=s.access==='shared'||s.admin===true;el('nav-settings').hidden=!allowed;route();}catch(e){if(location.hash.startsWith('#settings'))message(e.message,true);}})();
})();

function renderPresence(item){
 const root=document.getElementById('detail-meta'),p=item.presence,live=item.state==='recording';
 if(!live&&item.state!=='empty'&&!p)return;
 const box=element('div','presence-card');
 if(item.state==='empty')box.append(element('strong','','Никто не пришёл'),element('p','','Бот завершил ожидание. Эта запись не отправляется на распознавание.'));
 else if(!p||live&&!p.fresh||p.humans===null)box.append(element('strong','','Количество участников уточняется'),element('p','','Список приглашённых из календаря не подтверждает, кто находится в звонке.'));
 else if(live){
  box.append(element('strong','',p.humans===0?(p.seen_others?'Все участники вышли — остался только бот':'Пока никого нет — в звонке только бот'):'В звонке: '+p.humans+' чел. + бот'));
  box.append(element('p','',p.humans===0?(p.seen_others?'Ждём возвращения до '+(p.leave_seconds||60)+' сек.':'Ждём первого участника до '+Math.round(p.wait_seconds/60)+' мин.'):'Максимум одновременно: '+p.peak_humans+' чел. без бота.'));
 }else box.append(element('strong','','Максимум одновременно на встрече: '+p.peak_humans+' чел. без бота.'));
 if(p)box.append(element('p','','Последнее наблюдение: '+fmt(p.updated_at,{hour:'2-digit',minute:'2-digit',second:'2-digit'})+' МСК'));
 if(item.invited_count)box.append(element('p','','Приглашено в календаре: '+item.invited_count+'. Это отдельный список.'));
 root.append(box);
}
