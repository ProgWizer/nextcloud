let openActivityBucket='active';
let activitySeq=0,activityPage=1;const activityBuckets={active:1,queued:1,attention:1};
const activityLabels={queued:'В очереди',running:'Выполняется',done:'Завершено',error:'Ошибка выполнения',unconfirmed:'Просмотрено'};
function activityRow(item){
 const card=element('article','activity-row'),info=element('div');info.append(element('span','activity-actor',item.actor?.name||'Автор не сохранён'),element('strong','',item.label),...(item.action==='settings_save'?[]:[element('div','',item.title)]),element('small','muted',fmt(item.created,{day:'2-digit',month:'short',hour:'2-digit',minute:'2-digit'})));
 if(item.changes?.length&&window.settingsDiff)info.append(window.settingsDiff(item.changes,true));
 if(item.detail)info.append(element('p','muted small',item.detail));const right=element('div','activity-result');right.append(element('span','badge '+(item.state==='done'?'ready':item.state==='error'?'attention':'processing'),activityLabels[item.state]));
 if(item.material_id){const b=element('button','button','Открыть встречу');b.onclick=()=>openMeeting(item.material_id);right.append(b);}card.append(info,right);return card;
}
async function loadActivity(){
 const seq=++activitySeq;$('activity-refresh').disabled=true;
 try{const data=await api('/api/activity?'+new URLSearchParams({page:activityPage,days:$('activity-days').value,state:$('activity-state').value,q:$('activity-query').value,active_page:activityBuckets.active,queued_page:activityBuckets.queued,attention_page:activityBuckets.attention}));if(seq!==activitySeq)return;
  $('activity-error').hidden=true;activityPage=data.page;for(const key of Object.keys(activityBuckets))activityBuckets[key]=data.overview.pagination[key].page;renderActivityOverview(data.overview);$('updated').textContent='Обновлено в '+fmt(data.updated,{hour:'2-digit',minute:'2-digit'});
  $('activity-list').replaceChildren(...data.items.map(activityRow));if(!data.items.length)$('activity-list').append(element('p','muted','Действия не найдены.'));
  $('activity-pagination').replaceChildren(activityPager({page:data.page,pages:data.pages,total:data.total,per_page:20},p=>{activityPage=p;loadActivity()},'История действий'));$('activity-limit').hidden=!data.truncated;
 }catch(e){if(seq===activitySeq){$('activity-error').hidden=false;$('activity-error').textContent=e.message;}}finally{if(seq===activitySeq)$('activity-refresh').disabled=false;}
}
function activityRoute(){const active=location.hash==='#activity';$('activity-page-section').hidden=!active;$('nav-activity').classList.toggle('active',active);if(active){for(const id of ['meetings-page','folders-page','library-page','bookstack-page'])$(id).hidden=true;$('nav-meetings').classList.remove('active');document.querySelector('.breadcrumb strong').textContent='Активность';loadActivity();}}
$('nav-activity').onclick=()=>{location.hash='activity';};$('activity-refresh').onclick=loadActivity;$('activity-filters').onsubmit=e=>{e.preventDefault();activityPage=1;loadActivity();};$('activity-state').onchange=()=>{activityPage=1;loadActivity();};
window.addEventListener('hashchange',activityRoute);activityRoute();setInterval(()=>{if(location.hash==='#activity'&&!document.hidden)loadActivity();},10000);

$('activity-days').onchange=()=>{activityPage=1;loadActivity();};


function activityMemory(bytes){return Number.isFinite(bytes)?(bytes/1073741824).toLocaleString('ru-RU',{maximumFractionDigits:1})+' ГБ':'нет данных';}
function renderActivityOverview(data){
 const root=$('activity-overview'),wasOpen=root.querySelector('.activity-technical')?.open;root.replaceChildren();if(!data)return;
 const serviceIssue=data.technical&&(data.technical.services.some(s=>s.state!=='ready')||data.technical.host_memory?.low_memory);
 const banner=element('div','activity-status-banner');banner.setAttribute('role','status');
 const mark=element('span','activity-status-dot'+(data.counts.attention||serviceIssue?' warning':''));mark.setAttribute('aria-hidden','true');banner.append(mark,element('strong','',serviceIssue&&!data.counts.attention?'Есть предупреждения служб':data.label));root.append(banner);
 const grid=element('div','activity-status-grid');
 for(const [key,title,empty] of [['active','Сейчас выполняется','Нет активных операций'],['queued','В очереди','Нет ожидающих операций'],['attention','Требует внимания','Нет ошибок по вашим встречам']]){
  const panel=element('section','book-panel activity-status-panel'),heading=element('div','activity-status-heading');heading.append(element('h2','',title),element('span','activity-status-count '+(key==='attention'&&data.counts[key]?'warning':''),String(data.counts[key])));panel.append(heading);
  const toggle=element('button','bucket-toggle');toggle.type='button';
  toggle.append(heading);panel.append(toggle);
  const expanded=openActivityBucket===key&&data.counts[key]>0;
  toggle.setAttribute('aria-expanded',String(expanded));
  toggle.disabled=!data.counts[key];
  toggle.onclick=()=>{openActivityBucket=expanded?null:key;renderActivityOverview(data)};
  if(expanded)panel.append(...data[key].map(activityStatusItem));
  if(!data[key].length)panel.append(element('p','muted small',empty));
  const pagination=data.pagination[key];if(expanded)panel.append(activityPager(pagination,p=>{activityBuckets[key]=p;loadActivity()},title));grid.append(panel);
 }root.append(grid);
 if(data.technical){const details=element('details','book-panel activity-technical'),summary=element('summary','','Технические подробности'+(serviceIssue?' · есть предупреждения':''));details.append(summary);details.open=Boolean(wasOpen);
  const services=element('div','activity-service-grid');
  for(const service of [...data.technical.services,{name:'Сайт',state:'ready',label:'Отвечает'}]){const card=element('div','activity-service');card.append(element('strong','',service.name),element('span','badge '+(service.state==='ready'?'ready':service.state==='attention'?'attention':'processing'),service.label));if(service.memory_bytes!=null){card.append(element('small','muted','Память: '+activityMemory(service.memory_bytes)+' / '+activityMemory(service.memory_limit_bytes)));}services.append(card);}details.append(services);
  const memory=data.technical.host_memory;if(memory){const used=memory.total_bytes-memory.available_bytes;details.append(element('p',memory.low_memory?'activity-memory-warning':'muted','Память сервера: доступно '+activityMemory(memory.available_bytes)+' из '+activityMemory(memory.total_bytes)));const meter=document.createElement('meter');meter.min=0;meter.max=memory.total_bytes;meter.value=used;meter.setAttribute('aria-label','Занятая память сервера');details.append(meter);}
  details.append(element('p','muted small',data.technical.note));root.append(details);
 }
}

function activityStatusItem(item){const row=element('div','activity-status-item');if(item.actor)row.append(element('small','activity-actor',item.actor.name));row.append(element('strong','',item.title),element('p','muted small',item.label));if(item.material_id){const button=element('button','button small','Открыть встречу');button.onclick=()=>openMeeting(item.material_id);row.append(button);}return row;}

function activityPager(state,onPage,label){
 const nav=element('nav','activity-pagination');nav.setAttribute('aria-label',label+' — страницы');
 const total=state.total,first=total?(state.page-1)*state.per_page+1:0,last=Math.min(state.page*state.per_page,total);
 if(!total){nav.hidden=true;return nav;}nav.append(element('small','muted',first+'–'+last+' из '+total));if(state.pages<=1)return nav;
 const controls=element('div','activity-page-buttons');
 function button(text,page,aria){const b=element('button','button activity-page-button',text);b.type='button';b.setAttribute('aria-label',aria);b.disabled=page<1||page>state.pages;if(page===state.page&&text!=='‹'&&text!=='›'){b.setAttribute('aria-current','page');b.disabled=true;}b.onclick=()=>onPage(page);controls.append(b);}
 button('‹',state.page-1,'Предыдущая страница');
 const pages=[...new Set([1,state.page-1,state.page,state.page+1,state.pages,state.page<=2?3:state.page,state.page>=state.pages-1?state.pages-2:state.page].filter(p=>p>=1&&p<=state.pages))].sort((a,b)=>a-b);let previous=0;
 for(const page of pages){if(previous&&page>previous+1)controls.append(element('span','muted','…'));button(String(page),page,'Страница '+page);previous=page;}
 button('›',state.page+1,'Следующая страница');nav.append(controls);return nav;
}
