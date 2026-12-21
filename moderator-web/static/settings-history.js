function settingsHistory(apply){
  const el=id=>document.getElementById('history-'+id);
  const node=(tag,text,cls='')=>{const n=document.createElement(tag);n.className=cls;n.textContent=text;return n};
  const titles={template:'Протокол',paths:'Папки Nextcloud',recording:'Запись встреч',processing:'Обработка файлов',speakers:'Спикеры',interface:'Интерфейс'};
  const names={choice:'Шаблон',recordings:'Папка встреч',templates:'Папка шаблонов',wait_for_people_seconds:'Ожидание участников',leave_empty_seconds:'Ожидание после выхода всех',max_seconds:'Предел длительности',automatic:'Автоопределение спикеров',suggestions:'Подсказки имён',tenths:'Десятые доли секунды',page_size:'Встреч на странице',first_tab:'Первая вкладка'};
  function format(key,v){
    if(typeof v==='boolean')return v?'Включено':'Выключено';
    if(key.endsWith('_seconds'))return v%60===0?v/60+' мин':v+' сек';
    if(key==='first_tab')return {auto:'Автоматически',raw_text:'Расшифровка',checked_text:'Проверенный текст',protocol_text:'Итоги'}[v];
    return String(v);
  }
  function diff(changes,extended=false){
    const box=node('div','','history-diff');
    for(const [section,key,a,b] of changes){
      const row=node('div','','history-change');
      row.append(node('span',(extended?titles[section]+' · ':'')+names[key]),node('span',format(key,a),'history-old'),node('span','→'),node('b',format(key,b)));
      box.append(row);
    }
    return box;
  }
  window.settingsDiff=diff;
  let page=1,selected,busy=false;
  async function load(number=1){
    if(busy)return;
    busy=true;
    const host=el('list');
    host.textContent='Загружаем историю…';
    el('pages').hidden=true;
    try{
      const data=await command('settings_read',{history_page:number});
      host.replaceChildren();page=data.page;
      if(!data.total)host.append(node('p','Пока изменений нет. После первого сохранения здесь появится предыдущая версия.','settings-hint'));
      for(const row of data.items){
        const date=new Date(row.created*1000).toLocaleString('ru-RU',{timeZone:'Europe/Moscow',day:'2-digit',month:'short',year:'numeric',hour:'2-digit',minute:'2-digit'})+' МСК';
        const card=node('article','','history-row'),left=node('div',''),button=node('button','Просмотр отката','button small');
        const groups=[...new Set(row.changes.map(c=>titles[c[0]]))].join(', ');
        left.append(node('strong',(row.restored?'Откат · ':'')+(groups||'Настройки сохранены')),node('div',(row.actor||'Автор неизвестен')+' · '+date,'history-meta'),diff(row.changes));
        button.type='button';
        if(!row.preview.length){button.disabled=true;button.textContent='Уже действует'}
        button.onclick=()=>{
          selected={id:row.id,version:data.version};
          el('target').textContent='Вернём настройки, которые действовали до изменения от '+date+'.';
          el('preview').replaceChildren(diff(row.preview,true));
          el('error').textContent='';
          el('dialog').showModal();
        };
        card.append(left,button);host.append(card);
      }
      el('pages').hidden=data.pages<2;el('prev').disabled=page===1;el('next').disabled=page===data.pages;
      el('page').textContent='Страница '+page+' из '+data.pages;
    }catch(error){host.textContent=error.message}finally{busy=false}
  }
  el('prev').onclick=()=>load(page-1);el('next').onclick=()=>load(page+1);
  el('refresh').onclick=()=>load();
  el('cancel').onclick=()=>el('dialog').close();
  el('dialog').oncancel=e=>{if(el('restore').disabled)e.preventDefault()};
  el('restore').onclick=async()=>{
    el('restore').disabled=el('cancel').disabled=true;
    el('error').textContent='Проверяем настройки…';
    try{
      await apply(selected);
      el('dialog').close();
      el('feedback').textContent='Настройки восстановлены. Этот откат можно отменить через историю.';
      await load();
    }catch(error){el('error').textContent=error.message}
    finally{el('restore').disabled=el('cancel').disabled=false}
  };
  return load;
}
