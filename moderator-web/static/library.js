// Book-first management. Remote writes always require a server preview token.
let libraryTicket=0,libraryLoaded=false,librarySelected=null,libraryCanonical=null,libraryManage=null,libraryManageBusy=false;
const kindLabels={shelf:'Полка',book:'Книга',chapter:'Глава',page:'Страница'};
function libraryError(text){$('library-notice').hidden=false;$('library-notice').textContent=text;}
function libraryButton(text,handler,primary=false){const b=element('button','button'+(primary?' primary':''),text);b.onclick=handler;return b;}
function librarySelect(item){
 librarySelected=item;const root=$('library-selection');root.replaceChildren(element('div','eyebrow',kindLabels[item.kind]),element('h2','',item.name));
 const hint=item.kind==='page'?'Откройте страницу в BookStack, чтобы читать и редактировать её текст.':item.kind==='book'?'Главы и страницы этой книги показаны в дереве слева.':'Глава объединяет страницы внутри книги.';
 root.append(element('p','muted',hint));const actions=element('div','library-actions');
 if(item.kind==='book'){
  actions.append(libraryButton('+ Добавить главу',()=>libraryOpenManage('create_chapter',item),true));
  if(item.id!==libraryCanonical)actions.append(libraryButton('Переименовать',()=>libraryOpenManage('rename_book',item)),libraryButton('Удалить пустую книгу',()=>libraryOpenManage('delete_book',item)));
  else root.append(element('p','muted small','Общий сборник протоколов защищён от переименования и удаления в этой панели.'));
 }else if(item.kind==='chapter')actions.append(libraryButton('Переименовать',()=>libraryOpenManage('rename_chapter',item)),libraryButton('Удалить пустую главу',()=>libraryOpenManage('delete_chapter',item)));
 root.append(actions);const link=element('a','button','Открыть в BookStack ↗');link.href=item.url;link.target='_blank';link.rel='noopener';root.append(link);
 if(item.kind!=='page')root.append(element('p','muted small','Для публикации протокола откройте нужную встречу → BookStack. Непустые книги и главы сначала освободите через перенос страниц в BookStack.'));
}
function libraryNode(item,ticket){
 const branch=element('li','library-branch'),row=element('div','library-row'),label=element('button','library-label',item.name);label.title=kindLabels[item.kind]+': '+item.name;label.onclick=()=>librarySelect(item);
 if(item.kind==='page'){row.append(element('span','library-leaf','≡'),label);branch.append(row);return branch;}
 const toggle=element('button','library-toggle','›');toggle.setAttribute('aria-label','Раскрыть '+kindLabels[item.kind].toLowerCase()+' «'+item.name+'»');toggle.setAttribute('aria-expanded','false');
 const children=element('ul','library-children');children.hidden=true;let loaded=false;
 toggle.onclick=async()=>{
  if(toggle.disabled)return;const expanded=toggle.getAttribute('aria-expanded')==='true';toggle.setAttribute('aria-expanded',String(!expanded));toggle.textContent=expanded?'›':'⌄';children.hidden=expanded;
  if(expanded||loaded)return;toggle.disabled=true;children.replaceChildren(element('li','muted small','Загрузка…'));
  try{const result=await command('book_tree',{kind:item.kind,id:item.id,show_empty:true,manage:true});if(ticket!==libraryTicket)return;
   children.replaceChildren(...result.children.map(n=>libraryNode(n,ticket)));if(!result.children.length)children.append(element('li','muted small',item.kind==='book'?'Книга пока пустая. Выберите её название, чтобы добавить главу.':'В этой главе пока нет страниц.'));loaded=true;
  }catch(e){children.replaceChildren(element('li','error small',e.message));toggle.setAttribute('aria-expanded','false');toggle.textContent='›';}finally{toggle.disabled=false;}
 };
 row.append(toggle,label,element('span','library-kind',kindLabels[item.kind]));branch.append(row,children);return branch;
}
function libraryPending(operations){
 const root=$('library-pending');root.replaceChildren();
 for(const op of operations){const row=element('div','notice');row.append(element('strong','',op.title+' · '+op.name));
  if(op.state==='mapping_pending'){
   row.append(element('p','','Изменение в BookStack уже выполнено. Нужно завершить обновление каталога; повторного создания не будет.'));
   const b=libraryButton('Завершить обновление каталога',()=>busy(b,async()=>{const r=await command('book_manage_confirm',{token:op.token});if(!r.ok)throw Error(r.message);notifyUser(r.message,false,'book-manage');await loadLibrary();},libraryError));row.append(b);
  }else row.append(element('p','','Результат прежнего изменения не подтверждён. Проверьте книгу в BookStack перед новым действием. Автоматического повтора нет.'));
  root.append(row);
 }
}
async function loadLibrary(){
 const ticket=++libraryTicket;$('library-refresh').disabled=true;$('library-notice').hidden=true;$('library-tree').replaceChildren(element('p','muted','Загружаем рабочие книги…'));
 try{const [data,pending]=await Promise.all([command('book_tree',{show_empty:true,manage:true}),command('book_manage_pending')]);if(ticket!==libraryTicket)return;
  libraryCanonical=data.original_book_id;libraryPending(pending.operations||[]);const root=$('library-tree');root.replaceChildren(element('h2','library-group','Книги'));const list=element('ul','library-root');list.append(...data.books.map(n=>libraryNode(n,ticket)));if(!data.books.length)list.append(element('li','muted small','В рабочем каталоге пока нет книг.'));root.append(list);
  libraryLoaded=true;$('library-count').textContent=data.books.length;if(data.warning)libraryError(data.warning);
 }catch(e){if(ticket===libraryTicket){libraryError(e.message);$('library-tree').replaceChildren(element('p','muted','Книги не загружены. Нажмите «Обновить».'));}}finally{if(ticket===libraryTicket)$('library-refresh').disabled=false;}
}
function libraryOpenManage(operation,item=null){
 libraryManage={operation,id:item?.id,parent_id:operation==='create_chapter'?item.id:undefined,dirty:false};
 const labels={create_book:'Создать книгу',create_chapter:'Добавить главу',rename_book:'Переименовать книгу',rename_chapter:'Переименовать главу',delete_book:'Удалить пустую книгу',delete_chapter:'Удалить пустую главу'};
 $('library-manage-title').textContent=labels[operation];$('library-manage-edit').hidden=false;$('library-manage-review').hidden=true;$('library-manage-result').textContent='';
 $('library-name-label').hidden=operation.startsWith('delete_');$('library-manage-name').value=operation.startsWith('rename_')?item.name:operation==='create_chapter'?'Записи встреч':'';
 $('library-manage-name').maxLength=operation.endsWith('chapter')?100:160;$('library-description-label').hidden=operation!=='create_book';$('library-manage-description').value='';$('library-meeting-label').hidden=operation!=='create_chapter';$('library-manage-meeting').checked=true;
 $('library-manage-scope').textContent=item?kindLabels[item.kind]+': '+item.name:'Книга будет создана без обязательной полки и добавлена в рабочий каталог.';
 $('library-manage-back').hidden=false;$('library-delete-name').value='';$('library-manage-preview').textContent=operation.startsWith('delete_')?'Проверить удаление':'Продолжить';$('library-manage-dialog').showModal();
}
$('library-create-book').onclick=()=>libraryOpenManage('create_book');
for(const id of ['library-manage-name','library-manage-description'])$(id).oninput=()=>{if(libraryManage)libraryManage.dirty=true;};
$('library-manage-preview').onclick=()=>busy($('library-manage-preview'),async()=>{
 if(!libraryManage)return;const v={operation:libraryManage.operation,id:libraryManage.id,parent_id:libraryManage.parent_id,name:$('library-manage-name').value,description:$('library-manage-description').value,meeting_chapter:libraryManage.operation==='create_chapter'&&$('library-manage-meeting').checked};
 const result=await command('book_manage_preview',v);libraryManage.token=result.token;libraryManage.expected=result.previous_name;libraryManage.deleting=result.delete;
 $('library-manage-plan').textContent=result.title+': «'+result.name+'». '+result.message;$('library-delete-label').hidden=!result.delete;$('library-delete-name').value='';$('library-manage-edit').hidden=true;$('library-manage-review').hidden=false;$('library-manage-confirm').dataset.delete=String(result.delete);$('library-manage-confirm').textContent=result.delete?'Подтвердить удаление':'Подтвердить';$('library-manage-confirm').disabled=result.delete;
},text=>$('library-manage-result').textContent=text);
$('library-delete-name').oninput=()=>{$('library-manage-confirm').disabled=$('library-delete-name').value!==libraryManage?.expected;};
$('library-manage-back').onclick=()=>{libraryManage.token=null;$('library-manage-edit').hidden=false;$('library-manage-review').hidden=true;};
$('library-manage-confirm').onclick=()=>busy($('library-manage-confirm'),async()=>{
 if(!libraryManage?.token)return;libraryManageBusy=true;$('library-manage-close').disabled=true;
 try{
  const result=await command('book_manage_confirm',{token:libraryManage.token,typed_name:$('library-delete-name').value});
  if(!result.ok){$('library-manage-result').textContent=result.message;$('library-manage-confirm').textContent='Завершить обновление каталога';$('library-manage-back').hidden=true;await loadLibrary();return;}
  $('library-manage-dialog').close();notifyUser(result.message,false,'book-manage');await loadLibrary();
  if(result.url)librarySelect({id:result.id,name:result.name,kind:result.kind,book_id:result.book_id,url:result.url});
  else{librarySelected=null;$('library-selection').replaceChildren(element('p','muted','Элемент удалён. Выберите другую книгу или главу.'));}
 }finally{libraryManageBusy=false;$('library-manage-close').disabled=false;}
},text=>$('library-manage-result').textContent=text);
async function libraryCloseManage(){if(libraryManageBusy)return;if(libraryManage?.dirty&&!await taskConfirm('Закрыть окно? Изменения ещё не применены.'))return;$('library-manage-dialog').close();}
$('library-manage-close').onclick=libraryCloseManage;$('library-manage-dialog').addEventListener('cancel',e=>{e.preventDefault();libraryCloseManage();});
function libraryRoute(){const active=location.hash==='#library';$('library-page').hidden=!active;$('nav-library').classList.toggle('active',active);
 if(active){$('meetings-page').hidden=true;$('folders-page').hidden=true;$('bookstack-page').hidden=true;$('nav-meetings').classList.remove('active');document.querySelector('.breadcrumb strong').textContent='BookStack';if(!libraryLoaded)loadLibrary();}}
$('nav-library').onclick=()=>{location.hash='library';};$('library-refresh').onclick=loadLibrary;window.addEventListener('hashchange',libraryRoute);libraryRoute();
