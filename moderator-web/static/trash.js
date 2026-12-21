'use strict';
(async()=>{
 const make=(tag,cls,text)=>{const n=document.createElement(tag);if(cls)n.className=cls;if(text)n.textContent=text;return n;};
 async function request(url,options={}){const r=await fetch(url,{cache:'no-store',...options});const v=await r.json();if(!r.ok)throw Error(v.error||'Не удалось выполнить действие.');return v;}
 let session;try{session=await request('/api/session');}catch{return;}if(!session.admin)return;
 const heading=document.querySelector('#meetings-page .page-heading');if(!heading)return;
 const open=make('button','button','Корзина');open.id='meeting-trash-open';heading.append(open);
 const del=make('button','button meeting-delete','Удалить встречу');del.id='meeting-delete';del.hidden=true;
 const anchor=document.getElementById('edit-protocol');if(!anchor)return;anchor.parentElement.append(del);
 const dialog=make('dialog','meeting-trash-dialog');dialog.id='meeting-delete-dialog';
 const h=make('h2','', 'Удалить встречу?'),title=make('p','trash-title'),note=make('p','muted','Карточка, расшифровка, протокол и его история будут скрыты в корзине. Встречу можно восстановить. Файлы Nextcloud, страницы BookStack, задачи и отправленные сообщения останутся.'),label=make('label','','Для подтверждения введите название встречи'),input=make('input'),error=make('p','trash-error'),buttons=make('div','trash-actions'),cancel=make('button','button','Отмена'),confirm=make('button','button meeting-delete','Переместить в корзину');input.autocomplete='off';label.append(input);buttons.append(cancel,confirm);dialog.append(h,title,note,label,error,buttons);document.body.append(dialog);
 const trash=make('dialog','meeting-trash-dialog');trash.id='meeting-trash-dialog';const th=make('h2','','Корзина встреч'),tn=make('p','muted','Встречу можно восстановить или удалить окончательно вместе с её файлами в Nextcloud.'),list=make('div'),te=make('p','trash-error'),close=make('button','button','Закрыть');trash.append(th,tn,list,te,close);document.body.append(trash);close.onclick=()=>trash.close();cancel.onclick=()=>dialog.close();
 const purgeDialog=make('dialog','meeting-trash-dialog');purgeDialog.id='meeting-purge-dialog';
 const ph=make('h2','','Удалить окончательно?'),pt=make('p','trash-title'),scope=make('p','muted'),path=make('p','purge-path'),pl=make('label','','Для подтверждения введите название встречи'),pi=make('input'),pe=make('p','trash-error'),pa=make('div','trash-actions'),pcancel=make('button','button','Отмена'),pconfirm=make('button','button meeting-delete','Удалить встречу и файлы');
 pl.append(pi);pa.append(pcancel,pconfirm);purgeDialog.append(ph,pt,scope,path,pl,pe,pa);document.body.append(purgeDialog);
 let purgeItem=null,purgePlan=null,purgeBusy=false,purgeTicket=0;
 const key=()=>Array.from(crypto.getRandomValues(new Uint8Array(16)),x=>x.toString(16).padStart(2,'0')).join('');
 function purgeAvailability(){pconfirm.disabled=purgeBusy||!purgePlan||pi.value!==purgeItem?.title;}
 async function purgeRequest(item,value){
  let r=await request('/api/meeting-trash/'+encodeURIComponent(item.material_id)+'/purge',{method:'POST',headers:{'Content-Type':'application/json','X-Requested-With':'Transcriber','Idempotency-Key':key()},body:JSON.stringify(value)});
  const end=Date.now()+180000;
  while(['purge_queued','purge_running'].includes(r.state)){
   if(Date.now()>end)throw Error('Удаление ещё выполняется. Позже откройте корзину и нажмите «Проверить и завершить».');
   await new Promise(resolve=>setTimeout(resolve,600));r=await request('/api/meeting-purge/'+r.id);
  }
  if(r.state!=='done')throw Error(r.result?.error||'Не удалось завершить удаление.');
  return r.result;
 }
 async function openPurge(item){
  const ticket=++purgeTicket;purgeItem=item;purgePlan=null;purgeBusy=true;pt.textContent=item.title;scope.textContent='Проверяем папку встречи в Nextcloud…';path.textContent='';pe.textContent='';pi.value='';pconfirm.textContent='Удалить встречу и файлы';purgeAvailability();purgeDialog.showModal();
  try{
   const plan=await purgeRequest(item,{operation:'preview'});if(ticket!==purgeTicket||!purgeDialog.open)return;
   purgePlan=plan;path.textContent=plan.folder;
   scope.textContent=(plan.already_missing?'Папка в Nextcloud уже отсутствует. ':'Будет удалена указанная папка Nextcloud со всеми файлами. ')+'Карточка, тексты и история протокола будут удалены с сайта. Восстановить их здесь будет нельзя. Страницы BookStack, задачи и отправленные сообщения останутся. Nextcloud может сохранить удалённые файлы в своей корзине.';
   if(plan.resume)pconfirm.textContent='Проверить и завершить';
   pi.focus();
  }catch(e){if(ticket===purgeTicket){scope.textContent='Не удалось подтвердить папку.';pe.textContent=e.message;}}finally{purgeBusy=false;purgeAvailability();}
 }
 pcancel.onclick=()=>{purgeTicket++;purgeDialog.close();};pi.oninput=purgeAvailability;
 pconfirm.onclick=async()=>{
  if(pconfirm.disabled)return;purgeBusy=true;pcancel.disabled=true;purgeAvailability();pe.textContent='';
  try{
   const result=await purgeRequest(purgeItem,{operation:'confirm',token:purgePlan.token,confirmation:pi.value});
   purgeDialog.close();await refreshTrash();if(typeof load==='function')await load();
   if(typeof notifyUser==='function')notifyUser(result.message);
  }catch(e){pe.textContent=e.message;pconfirm.textContent='Проверить и завершить';}
  finally{purgeBusy=false;pcancel.disabled=false;purgeAvailability();}
 };
 let selected=null;
 function availability(){const item=typeof current!=='undefined'?current:null;del.hidden=!item;del.disabled=!item||['recording','processing'].includes(item.state)||!!item.processing?.active||item.generation_state==='generating';del.title=del.disabled?'Удаление доступно после завершения записи и обработки':'Переместить встречу в корзину';}
 setInterval(availability,800);availability();
 del.onclick=()=>{selected={id:current.id,title:current.title};title.textContent=selected.title;input.value='';error.textContent='';confirm.disabled=true;dialog.showModal();input.focus();};input.oninput=()=>confirm.disabled=input.value!==selected?.title;
 confirm.onclick=async()=>{if(!selected||input.value!==selected.title)return;confirm.disabled=true;cancel.disabled=true;try{await request('/api/meeting-trash/'+encodeURIComponent(selected.id)+'/delete',{method:'POST',headers:{'Content-Type':'application/json','X-Requested-With':'Transcriber'},body:JSON.stringify({confirmation:input.value})});dialog.close();document.getElementById('detail').close();current=null;availability();if(typeof load==='function')await load();}catch(e){error.textContent=e.message;}finally{cancel.disabled=false;confirm.disabled=input.value!==selected?.title;}};
 async function refreshTrash(){te.textContent='';list.textContent='Загрузка…';try{const data=await request('/api/meeting-trash');list.replaceChildren();if(!data.items.length)list.append(make('p','muted','Корзина пуста.'));for(const item of data.items){const row=make('div','trash-row'),body=make('div'),name=make('strong','',item.title),date=make('small','muted','Удалена '+new Date(item.deleted_at*1000).toLocaleString('ru-RU')),restore=make('button','button','Восстановить');body.append(name,date);const remove=make('button','button meeting-delete','Удалить окончательно'),actions=make('div','trash-actions');remove.onclick=()=>openPurge(item);actions.append(restore,remove);row.append(body,actions);restore.onclick=async()=>{if(!window.confirm('Восстановить встречу «'+item.title+'»?'))return;restore.disabled=true;try{await request('/api/meeting-trash/'+encodeURIComponent(item.material_id)+'/restore',{method:'POST',headers:{'Content-Type':'application/json','X-Requested-With':'Transcriber'},body:JSON.stringify({confirmation:item.title})});await refreshTrash();if(typeof load==='function')await load();}catch(e){te.textContent=e.message;restore.disabled=false;}};list.append(row);}}catch(e){list.textContent='';te.textContent=e.message;}}
 open.onclick=()=>{trash.showModal();refreshTrash();};
})();
