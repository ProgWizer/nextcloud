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
