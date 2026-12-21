'use strict';
function installGuide(){
 const dialog=$('help'),nav=$('guide-nav'),select=$('guide-select'),body=$('help-content'),search=$('guide-search');
 let sections=[],ticket=0;
 const norm=t=>t.toLocaleLowerCase('ru').replace(/ё/g,'е');
 function show(id){
   const section=sections[id];
   for(const b of nav.children)b.setAttribute('aria-current',String(+b.value===id));
   select.value=String(id);body.replaceChildren();
   if(!section){body.textContent='Раздел не найден. Попробуйте другое слово.';return}
   const heading=document.createElement('h3');heading.textContent=section.title;
   const content=document.createElement('div');renderMarkdown(section.source,content);
   body.append(heading,...content.childNodes);body.scrollTop=0;
 }
 function filter(){
   const words=norm(search.value).trim().split(/\s+/);
   nav.replaceChildren();select.replaceChildren();
   sections.forEach(({title,source},id)=>{
     const text=norm(title+' '+source);
     if(!words.every(w=>text.includes(w)))return;
     const b=document.createElement('button');b.type='button';b.textContent=title;b.value=id;
     b.onclick=()=>show(id);nav.append(b);select.add(new Option(title,String(id)));
   });
   select.disabled=!select.length;nav.scrollTop=0;
   show(nav.firstChild?Number(nav.firstChild.value):-1);
 }
 select.onchange=()=>show(Number(select.value));search.oninput=filter;
 $('close-help').onclick=()=>dialog.close();
 $('help-button').onclick=async()=>{
   const request=++ticket;
   sections=[];search.value='';search.disabled=true;select.disabled=true;nav.replaceChildren();select.replaceChildren();
   body.textContent='Загружаем инструкцию…';dialog.showModal();
   try{
     const r=await fetch('/assets/help.md',{cache:'no-store'});if(!r.ok)throw Error();
     const text=await r.text();if(request!==ticket)return;
     let code=false;
     for(const line of text.split(/\r?\n/)){
       if(line.trimStart().startsWith('```'))code=!code;
       const h=!code&&line.match(/^## (?:\d+\. )?(.+)$/);
       if(h)sections.push({title:h[1],source:''});
       else if(sections.length)sections.at(-1).source+=line+'\n';
     }
     if(!sections.length)throw Error();
     search.disabled=false;filter();
   }catch(e){if(request===ticket)body.textContent='Инструкция временно недоступна. Закройте окно и откройте его снова.'}
 };
}
