let folderRows=[],folderToDelete=null,folderTicket=0;
function folderMessage(text,error=false){$('folders-notice').hidden=false;$('folders-notice').textContent=text;$('folders-notice').classList.toggle('error',error);}
function folderRoute(){
 const active=location.hash==='#folders';document.querySelector('.breadcrumb strong').textContent=active?'Папки':location.hash.startsWith('#bookstack/')?'BookStack':'Встречи';$('folders-page').hidden=!active;
 $('nav-folders').classList.toggle('active',active);$('nav-meetings').classList.toggle('active',!active);
 if(active){$('meetings-page').hidden=true;$('bookstack-page').hidden=true;loadFolders();}
}
async function loadFolders(){
 const ticket=++folderTicket;$('folders-refresh').disabled=true;
 try{const data=await command('folders');if(ticket!==folderTicket)return;folderRows=data.folders;renderFolders();if($('folders-notice').classList.contains('error'))$('folders-notice').hidden=true;}
 catch(e){folderMessage(e.message,true);}finally{if(ticket===folderTicket)$('folders-refresh').disabled=false;}
}
function renderFolders(){
 const q=$('folders-search').value.trim().toLocaleLowerCase('ru');const rows=folderRows.filter(p=>p.title.toLocaleLowerCase('ru').includes(q));
 $('folders-count').textContent=folderRows.length;$('folders-list').replaceChildren();
 for(const p of rows){
  const card=element('article','folder-card'),head=element('div','folder-card-title');head.append(element('span','folder-icon','▱'),element('h2','',p.title));
  const actions=element('div','action-row');const meetings=element('button','button','Посмотреть встречи');
  meetings.onclick=async()=>{location.hash='';bookNavigation();$('project').replaceChildren(new Option('Все разделы',''),new Option(p.title,p.title));$('project').value=p.title;$('project').dataset.folder=p.title;page=1;await load();};
  const open=element('a','button','Открыть в Nextcloud ↗');open.href=p.url;open.target='_blank';open.rel='noopener';
  const del=element('button','button folder-delete','Удалить');del.disabled=p.protected||p.meetings>0;del.title=p.protected?'Общая папка для новых встреч':p.meetings?'Сначала перенесите встречи в другую папку':'Удалить пустую папку';
  del.onclick=()=>{folderToDelete=p;$('delete-folder-name').textContent=p.title;$('delete-folder-error').textContent='';$('delete-folder-dialog').showModal();};
  actions.append(meetings,open,del);card.append(head,element('p','muted',p.meetings+' '+(p.meetings%100>=11&&p.meetings%100<=14?'встреч':p.meetings%10===1?'встреча':p.meetings%10>=2&&p.meetings%10<=4?'встречи':'встреч')+(p.protected?' · Папка по умолчанию':'')),actions);$('folders-list').append(card);
 }
 if(!rows.length)$('folders-list').append(element('p','muted','Папки не найдены. Создайте новую или измените поиск.'));
}
$('nav-folders').onclick=()=>{location.hash='folders';};
$('folders-refresh').onclick=loadFolders;$('folders-search').oninput=renderFolders;
$('folder-create-form').onsubmit=e=>{e.preventDefault();busy($('folder-create-submit'),async()=>{const p=await command('create_project',{title:$('folder-create-title').value.trim()});$('folder-create-title').value='';folderMessage('Папка «'+p.label+'» создана.');await loadFolders();},folderMessage);};
$('cancel-delete-folder').onclick=()=>$('delete-folder-dialog').close();
$('confirm-delete-folder').onclick=()=>busy($('confirm-delete-folder'),async()=>{if(!folderToDelete)return;const p=folderToDelete;const result=await command('delete_folder',{folder_id:p.id,title:p.title,confirm:true});$('delete-folder-dialog').close();folderMessage(result.message);await loadFolders();},text=>$('delete-folder-error').textContent=text);
window.addEventListener('hashchange',folderRoute);folderRoute();

$('project').addEventListener('change',()=>delete $('project').dataset.folder,true);$('reset').addEventListener('click',()=>delete $('project').dataset.folder,true);
