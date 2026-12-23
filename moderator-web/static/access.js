'use strict';
const el=id=>document.getElementById(id);
let state=null,busy=false;
const roleNames={admin:'Администратор',editor:'Редактор',viewer:'Просмотр'};
const current=()=>state?.users.find(u=>u.id===el('access-user').value);
const initials=name=>name.trim().split(/\s+/).slice(0,2).map(p=>p[0]||'').join('').toUpperCase();
const roleLabel=u=>u.roles.map(r=>roleNames[r]||r).join(', ')||'Роль не назначена';
async function request(path,options={}){
 const r=await fetch(path,{cache:'no-store',...options});
 if(r.status===401){location.assign('/auth/login');throw Error('Войдите снова.');}
 const data=await r.json();if(!r.ok)throw Error(data.error||'Не удалось сохранить доступ.');return data;
}
function message(text,error=false){el('access-message').textContent=text;el('access-toast').hidden=false;el('access-toast').classList.toggle('error',error);}
function targets(){
 const project=el('access-scope').value==='project';
 const rows=project?state.projects:state.meetings;
 el('access-target').replaceChildren(...rows.map(r=>new Option(r.title,r.id)));
 el('access-target').disabled=!rows.length;
 el('access-grant').querySelector('button').disabled=busy||!rows.length;
 el('access-load-projects').hidden=!project;
 el('access-target-empty').hidden=!!rows.length;
 el('access-target-empty').textContent=project?'Список проектов пуст. Загрузите его кнопкой выше.':'Встреч для выбора пока нет.';
}
function people(){
 el('access-count').textContent=state.users.length;
 el('access-no-users').hidden=!!state.users.length;
 el('access-people-list').replaceChildren(...state.users.map(u=>{
  const b=document.createElement('button');b.type='button';b.className='access-person';b.disabled=busy;
  b.setAttribute('aria-current',String(u.id===el('access-user').value));b.dataset.user=u.id;
  const icon=document.createElement('span');icon.className='person-initial';icon.textContent=initials(u.name);icon.setAttribute('aria-hidden','true');
  const body=document.createElement('span'),name=document.createElement('strong'),role=document.createElement('small');name.textContent=u.name;role.textContent=u.disabled?'Вход заблокирован':roleLabel(u);body.append(name,role);b.append(icon,body);
  b.onclick=()=>{el('access-user').value=u.id;render();};return b;
 }));
}
function render(){
 people();const u=current();el('access-detail').hidden=!u;el('access-select-hint').hidden=!!u;if(!u)return;
 el('access-name').textContent=u.name;el('access-avatar').textContent=initials(u.name);el('access-role').textContent=roleLabel(u);
 el('access-status').textContent=u.disabled?'Вход заблокирован':'Вход разрешён';el('access-status').classList.toggle('blocked',!!u.disabled);
 const admin=u.roles.includes('admin');
 el('access-role-help').textContent=u.disabled?'Доступ к сайту отключён. Разблокировать сотрудника можно в разделе ниже.':admin?'Полный доступ к встречам, настройкам и управлению доступом.':u.roles.includes('editor')?'Может просматривать и изменять встречи, к которым выдали доступ.':u.roles.includes('viewer')?'Может просматривать встречи, к которым выдали доступ.':'Пока роль не назначена, встречи недоступны. Сначала администратор корпоративных аккаунтов должен добавить сотрудника в нужную группу authentik.';
 if(u.site_status)el('access-role-help').textContent+=' '+u.site_status;
 el('access-groups').replaceChildren(...u.groups.map(g=>{const s=document.createElement('span');s.textContent=g;return s;}));
 if(!u.groups.length)el('access-groups').textContent='Группы не переданы.';
 let list=el('bitrix-staff-ids');
 if(!list){
  list=document.createElement('datalist');list.id='bitrix-staff-ids';
  el('access-bitrix').after(list);el('access-bitrix').setAttribute('list',list.id);
 }
 list.replaceChildren(...(state.directory?.people||[]).map(person=>new Option(person.name,person.bid)));
 el('access-bitrix').value=u.bitrix_id||'';el('access-nextcloud').value=u.nextcloud_uid||'';el('access-disabled').checked=!!u.disabled;
 el('access-admin-note').hidden=!admin;el('access-grant-controls').hidden=admin;
 el('access-grant-help').textContent=admin?'Этот сотрудник видит все встречи.':'Личный доступ к встрече открывает её на сайте без привязки к Битрикс24. Права проекта не открывают новые встречи.';
 const grants=state.grants.filter(g=>g.subject==='user:'+u.id);el('access-grant-count').textContent=grants.length;el('access-grants').replaceChildren();
 for(const grant of grants){
  const row=document.createElement('div'),body=document.createElement('div'),title=document.createElement('strong'),meta=document.createElement('small'),remove=document.createElement('button');row.className='access-grant-row';
  const records=grant.scope==='material'?state.meetings:state.projects;
  title.textContent=records.find(r=>String(r.id)===grant.target)?.title||'Объект больше недоступен';
  meta.textContent=(grant.scope==='material'?'Встреча':'Проект')+' · '+(grant.level==='edit'?'Просмотр и редактирование':'Просмотр');body.append(title,meta);
  remove.className='button';remove.textContent='Отозвать';remove.type='button';remove.disabled=busy;
  remove.onclick=()=>save({kind:'grant',user_id:u.id,scope:grant.scope,target:grant.target,level:'remove'},'Отозвать доступ сотрудника «'+u.name+'» к «'+title.textContent+'»?');
  row.append(body,remove);el('access-grants').append(row);
 }
 if(!grants.length){const p=document.createElement('p');p.className='access-empty';p.textContent=admin?'Отдельные разрешения не выдавались. Полный доступ уже включён ролью.':'Пока нет отдельных разрешений. Доступ через группы или участие во встречах может действовать дополнительно.';el('access-grants').append(p);}
 targets();
}
function policies(){
 const old=el('privacy-panel'), open=old?.querySelector('details[open]')?.id||location.hash.slice(1);
 const make=(tag,text,cls)=>{const n=document.createElement(tag);if(text)n.textContent=text;if(cls)n.className=cls;return n};
 const panel=make('section');panel.id='privacy-panel';
 panel.append(make('h2','Настройки доступа'));
 function section(id,title,info){
   const d=make('details'),head=make('summary'),box=make('div',null,'policy-body');
   d.id=id;d.name='access-section';d.open=open===id;
   head.append(make('strong',title),make('span',info));d.append(head,box);panel.append(d);return box;
 }
 function rows(box,captions,items){
   const table=make('div',null,'policy-table');
   function line(values,head){
     const tr=make('div',null,head?'policy-row policy-head':'policy-row');
     values.forEach((value,i)=>{const cell=make('div',value||'—');cell.dataset.label=captions[i];tr.append(cell)});table.append(tr);
   }
   line(captions,true);items.forEach(r=>line(r,false));box.append(table);
 }
 const dir=state.directory,entries=dir?.entries||[];
 const people=(dir?.people||entries).slice().sort((a,b)=>a.name.localeCompare(b.name,'ru'));
 const pairs=new Map(entries.map(e=>[e.bid,e]));
 const nameKey=n=>n.trim().toLowerCase().replaceAll('ё','е').split(/\s+/).sort().join(' ');
 const free=(dir?.cloud||[]).filter(x=>!entries.some(e=>e.uid===x.uid));
 const hints=new Map();
 for(const p of people){
   const key=nameKey(p.name);
   if(pairs.has(p.bid)||!key.includes(' '))continue;
   const matches=free.filter(x=>nameKey(x.name)===key);
   if(matches.length===1)hints.set(p.bid,matches[0]);
 }
 const directory=section('directory','Справочник сотрудников',dir?'Связано '+entries.length+' из '+people.length:'Ожидаем данные');
 directory.append(make('p','Битрикс24 → Nextcloud. Для новых встреч из Битрикс24 список заполняется автоматически. Менять его можно в «Участниках». Связь позволяет открыть ему папку этой встречи без входа на сайт. Отдельные права профиля действуют независимо.'));
 if(dir)directory.append(make('small','Сверка · '+new Date(dir.refreshed*1000).toLocaleString('ru-RU')+(Date.now()/1000-dir.refreshed>600?' · Данные устарели':'')+' · Получателей Nextcloud доступно боту — '+(dir.cloud||[]).length));
 const tools=make('div',null,'staff-tools'),search=make('input'),filter=make('select'),list=make('div'),editor=make('div');
 search.placeholder='Имя, ID или логин';search.setAttribute('aria-label','Поиск сотрудника');
 filter.add(new Option('Все сотрудники',''));filter.add(new Option('Без связи','missing'));filter.add(new Option('Со связью','linked'));filter.add(new Option('Совпало имя · '+hints.size,'hint'));
 const btn=(title,fn)=>{const b=make('button',title,'button');b.type='button';b.onclick=fn;return b};
 function edit(person){
   const old=pairs.get(person?.bid),left=make('select'),right=make('select');
   left.add(new Option('Выберите сотрудника Битрикс24',''));
   for(const p of people)if(!pairs.has(p.bid)||person===p)left.add(new Option(p.name+' · '+p.bid,p.bid));
   if(person)left.value=person.bid;
   left.disabled=!!old;
   right.add(new Option('Выберите аккаунт Nextcloud',''));
   for(const x of dir.cloud)if(!entries.some(e=>e.uid===x.uid&&e.bid!==person?.bid))right.add(new Option(x.name+' · '+x.uid,x.uid));
   if(old)right.value=old.uid;
   const submit=btn('Сохранить',()=>save({kind:'staff',bid:left.value,uid:right.value,before:old?.uid||null},'Связать '+left.selectedOptions[0].text+' с '+right.selectedOptions[0].text+'? Это влияет на доступ к файлам встреч.'));
   const field=(title,input)=>{const label=make('label',title);label.append(input);return label};
   const hint=make('div',null,'staff-hint');
   const refreshHint=()=>{
     const x=hints.get(left.value);
     hint.replaceChildren();hint.hidden=!x;
     if(x)hint.append(make('span','Совпало имя. Проверьте логин '+x.uid+' перед сохранением.'),btn('Выбрать '+x.uid,()=>{right.value=x.uid;right.onchange()}));
   };
   right.onchange=()=>submit.disabled=!left.value||!right.value||old?.uid===right.value;
   left.onchange=()=>{right.value='';refreshHint();right.onchange()};
   right.onchange();refreshHint();
   const fields=make('div',null,'staff-fields'),actions=make('div',null,'staff-actions');
   fields.append(field('Сотрудник Битрикс24',left),field('Аккаунт Nextcloud',right));
   actions.append(btn('Отмена',()=>{editor.replaceChildren();editor.hidden=true}),submit);
   editor.className='staff-editor';editor.hidden=false;
   editor.replaceChildren(make('strong',old?'Изменить связь':'Новая связь'),fields,hint,actions);
   editor.scrollIntoView({block:'nearest'});(left.value?right:left).focus();
 }
 editor.hidden=true;filter.setAttribute('aria-label','Статус связи');tools.append(search,filter);
 if(dir?.cloud)tools.append(btn('+ Добавить связь',()=>edit()));
 directory.append(tools,editor,list);
 let staffPage=0;
 function staffDraw(){
   const data=people.filter(p=>{
    const e=pairs.get(p.bid);
    return (!filter.value||(filter.value==='hint'?hints.has(p.bid):!!e===(filter.value==='linked')))&&[p.name,p.bid,e?.uid].join(' ').toLowerCase().includes(search.value.trim().toLowerCase());
   });
   list.replaceChildren();
   if(!data.length)list.append(make('p','Нет сотрудников по выбранным условиям.'));
   for(const p of data.slice(staffPage*8,staffPage*8+8)){
     const e=pairs.get(p.bid),row=make('div',null,'staff-row'),name=make('div'),account=make('div'),actions=make('div');
     name.append(make('strong',p.name),make('small','Битрикс24 · '+p.bid));
     account.append(make('span',e?.uid||'Нет связи'),make('small',e?(e.source||'Из файла')+(e.linked?' · Есть профиль сайта':''):hints.has(p.bid)?'Совпало имя · '+hints.get(p.bid).uid:'Выберите получателя'));
     if(dir.cloud){
       actions.append(btn(e?'Изменить':'Связать',()=>edit(p)));
       if(e)actions.append(btn('Удалить',()=>save({kind:'staff',bid:p.bid,before:e.uid,uid:null},'Удалить связь '+p.name+' с '+e.uid+'? Автосверка её не вернёт. Аккаунты сохранятся.')));
     }
     row.append(name,account,actions);list.append(row);
   }
   if(data.length>8){
    const pager=make('div',null,'policy-pages'),prev=btn('Назад',()=>{staffPage--;staffDraw()}),next=btn('Далее',()=>{staffPage++;staffDraw()});
    prev.disabled=!staffPage;next.disabled=(staffPage+1)*8>=data.length;
    pager.append(prev,make('span',(staffPage+1)+' из '+Math.ceil(data.length/8)),next);list.append(pager);
   }
 }
 search.oninput=filter.onchange=()=>{staffPage=0;staffDraw()};staffDraw();
 const box=section('visibility','Приватность проектов','Ранее созданные встречи');
 box.append(make('p','По умолчанию встречу видят администраторы, владелец, организатор, выбранные участники и сотрудники с индивидуальным доступом. Права на старые встречи сохраняются.'));
 const project=make('select'),mode=make('select'),button=make('button','Сохранить','button primary');
 const choices={private:['Приватный','Права на весь проект не открывают эту встречу.'],team:['Командный','Встречи дополнительно видят сотрудники с доступом к проекту.'],shared:['Общий','Встречи видят все пользователи сайта с назначенной ролью.']};
 const note=make('p');
 for(const p of state.projects)project.add(new Option(p.title,p.id));
 for(const [key,[title]] of Object.entries(choices))mode.add(new Option(title,key));
 const chosen=()=>state.projects.find(p=>p.id===project.value);
 mode.onchange=()=>{note.textContent=choices[mode.value][1];button.disabled=!chosen()||chosen().mode===mode.value};
 project.onchange=()=>{mode.value=chosen()?.mode||'private';mode.onchange()};project.onchange();
 button.onclick=()=>{const p=chosen();if(p&&p.mode!==mode.value)save({kind:'mode',target:p.id,before:p.mode,mode:mode.value},'Изменить видимость встреч проекта «'+p.title+'»? '+choices[p.mode][0]+' → '+choices[mode.value][0])};
 const controls=make('div',null,'policy-controls');
 for(const [title,field] of [['Проект',project],['Кто видит встречи',mode]]){const l=make('label',title);l.append(field);controls.append(l)}
 controls.append(button);
 box.append(make('p','Эти режимы действуют только для ранее созданных встреч. Для новых встреч измените список в «Участниках».'));if(state.projects.length)box.append(controls,note);else box.append(make('p','Загрузите список проектов в разделе выше.'));
 const log=section('access-history','История доступа','Последние изменения');
 const title=id=>[...state.users,...state.projects,...state.meetings].find(x=>String(x.id)===String(id));
 const label=id=>title(id)?.name||title(id)?.title||'Архив';
 const records=state.history.map(h=>{
   let v={};try{v=JSON.parse(h.value)||{}}catch{}
   const action={calendar_roster:'Участники из Битрикс24 · '+v.length,staff:'Связь · '+(v.before||'нет')+' → '+(v.uid||'нет'),grant:{view:'Выдан просмотр',edit:'Разрешено редактирование',remove:'Отозван доступ'}[v.level],auto_link:v.linked?'Автопривязка':'Связь снята',mode:choices[v.before]?.[0]+' → '+choices[v.mode]?.[0],participants:'Обновлены участники',links:'Изменены связи аккаунтов'}[h.kind]||h.kind;
   return [new Date(h.created*1000).toLocaleString('ru-RU'),h.name||'Система',action,h.kind==="staff"?v.name:label(h.target)+(v.target?' · '+label(v.target):'')];
 });
 let page=0;
 function draw(){
  log.replaceChildren();if(!records.length){log.append(make('p','Изменений пока нет.'));return}
  rows(log,['Когда','Кто','Действие','Для кого или чего'],records.slice(page*5,page*5+5));
  if(records.length>5){
   const pager=make('div',null,'policy-pages');
   for(const [text,step] of [['Назад',-1],['Далее',1]]){
    const b=make('button',text,'button');b.disabled=step<0?!page:(page+1)*5>=records.length;
    b.onclick=()=>{page+=step;draw()};pager.append(b);
    if(step<0)pager.append(make('span',(page+1)+' из '+Math.ceil(records.length/5)));
   }log.append(pager);
  }
 }draw();
 old?.remove();document.querySelector('.access-layout').after(panel);
 if(!old&&open==='directory')el('directory').scrollIntoView();
}
async function load(){
 const selected=el('access-user').value;state=await request('/api/access');policies();
 el('access-user').replaceChildren(...state.users.map(u=>new Option(u.name,u.id)));
 if(state.users.some(u=>u.id===selected))el('access-user').value=selected;render();
}
async function save(value,question){
 if(busy||!confirm(question))return;busy=true;
 document.querySelectorAll('button:not(#privacy-panel button)').forEach(b=>{if(b.id!=='access-toast-close')b.disabled=true;});
 try{await request('/api/access',{method:'POST',headers:{'Content-Type':'application/json','X-Requested-With':'Transcriber'},body:JSON.stringify(value)});await load();message('Настройка сохранена.');}
 catch(e){message(e.message,true);}
 finally{busy=false;document.querySelectorAll('button:not(#privacy-panel button)').forEach(b=>b.disabled=false);if(state)targets();}
}
el('access-toast-close').onclick=()=>el('access-toast').hidden=true;
el('access-user').onchange=render;el('access-scope').onchange=targets;
el('access-links').onsubmit=e=>{e.preventDefault();const u=current();if(!u)return;save({kind:'links',user_id:u.id,bitrix_id:el('access-bitrix').value.trim(),nextcloud_uid:el('access-nextcloud').value.trim(),disabled:el('access-disabled').checked},'Сохранить связи аккаунтов и состояние доступа для «'+u.name+'»?');};
el('access-grant').onsubmit=e=>{e.preventDefault();const u=current();if(!u||!el('access-target').value)return;save({kind:'grant',user_id:u.id,scope:el('access-scope').value,target:el('access-target').value,level:el('access-level').value},'Выдать выбранный доступ сотруднику «'+u.name+'»?');};
el('access-load-projects').onclick=async()=>{
 const button=el('access-load-projects');button.disabled=true;
 try{
  const bytes=crypto.getRandomValues(new Uint8Array(16)),key=[...bytes].map(x=>x.toString(16).padStart(2,'0')).join('');
  let row=await request('/api/commands/projects',{method:'POST',headers:{'Content-Type':'application/json','X-Requested-With':'Transcriber','Idempotency-Key':key},body:'{}'});
  for(let i=0;['queued','running'].includes(row.state)&&i<85;i++){await new Promise(r=>setTimeout(r,700));row=await request('/api/commands/'+row.id);}
  if(['queued','running'].includes(row.state))throw Error('Проекты ещё загружаются. Вернитесь на страницу немного позже.');
  if(row.state!=='done')throw Error(row.result?.error||'Не удалось получить проекты.');
  await load();message('Список проектов обновлён.');
 }catch(e){message(e.message,true);}finally{button.disabled=false;}
};
load().catch(e=>message(e.message,true));
