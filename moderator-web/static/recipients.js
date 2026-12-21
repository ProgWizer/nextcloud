// Recipients belong to a preview, never to the meeting's attendance list.
let sendPeople=[],sendMeeting=null,sendSeq=0,sendSearchSeq=0,sendOffset=0,sendQuery='',sendTimer,sendUpdateTimer;
function recipientChanged(){sendSeq++;clearTimeout(sendUpdateTimer);sendToken=null;$('confirm-send').disabled=true;$('send-selection-status').textContent='Обновляем список…';renderRecipients();sendUpdateTimer=setTimeout(()=>prepareSend(),350);}

function renderRecipients(){
 $('send-people').replaceChildren();
 for(const p of sendPeople){const b=element('button','chip',p.name+' ×');b.type='button';b.setAttribute('aria-label','Убрать получателя '+p.name);b.onclick=()=>{sendPeople=sendPeople.filter(x=>x.id!==p.id);recipientChanged();};$('send-people').append(b);}
 if(!sendPeople.length)$('send-people').append(element('span','muted','Выберите получателей ниже.'));
 document.querySelectorAll('[data-send-person]').forEach(c=>{c.checked=sendPeople.some(p=>p.id===c.dataset.sendPerson);c.closest('.person-row').classList.toggle('selected',c.checked);});
}
async function searchRecipients(append=false){
 const ticket=++sendSearchSeq,id=sendMeeting;if(!id)return;const q=$('send-query').value.trim();if(q.length===1){$('send-selection-status').textContent='Введите хотя бы два символа.';return;}
 if(!append){sendOffset=0;sendQuery=q;$('send-results').textContent='Загружаем сотрудников…';}else sendOffset+=30;
 try{const data=await command('people',{query:sendQuery,offset:sendOffset});if(ticket!==sendSearchSeq||id!==sendMeeting||!$('send-dialog').open)return;
  if(!append)$('send-results').replaceChildren();
  for(const p of data.people){const row=element('label','person-row'),c=element('input');c.type='checkbox';c.dataset.sendPerson=p.id;row.append(c,element('span','person-name',p.name));c.onchange=()=>{sendPeople=sendPeople.filter(x=>x.id!==p.id);if(c.checked)sendPeople.push(p);recipientChanged();};$('send-results').append(row);}
  if(!data.people.length&&!append)$('send-results').textContent='Сотрудники не найдены.';$('send-more').hidden=!data.more;renderRecipients();
 }catch(e){if(ticket===sendSearchSeq)$('send-results').textContent=e.message;}
}
async function prepareSend(initial=false){
 const seq=++sendSeq,id=sendMeeting;sendToken=null;$('confirm-send').disabled=true;$('send-selection-status').textContent='Обновляем список…';
 try{const data=await command('preview',{material_id:id,...(initial?{}:{recipients:sendPeople.map(p=>p.id)})});if(seq!==sendSeq||id!==sendMeeting)return;
  sendPeople=data.recipients;sendToken=sendPeople.length?data.token:null;renderRecipients();renderMarkdown(data.text,$('send-content'));
  $('send-selection-status').textContent=sendPeople.length?'Предпросмотр готов. Получателей: '+sendPeople.length:'Выберите хотя бы одного получателя.';$('send-result').textContent=data.message;$('confirm-send').disabled=!sendToken;
 }catch(e){if(seq===sendSeq){$('send-result').textContent=e.message;$('send-selection-status').textContent='Не удалось обновить список. Измените выбор, чтобы повторить.';}}
}
$('send-protocol').onclick=()=>{if(!current)return;clearTimeout(sendUpdateTimer);sendMeeting=current.id;sendPeople=[];sendToken=null;sendSeq++;sendSearchSeq++;
 $('send-title').textContent='Предпросмотр отправки';$('send-content').hidden=false;$('send-picker').hidden=false;$('confirm-send').hidden=false;$('confirm-send').disabled=true;$('confirm-send').textContent='Подтвердить отправку';$('cancel-send').textContent='Отмена';$('send-query').value='';$('send-results').replaceChildren();$('send-people').replaceChildren();$('send-result').classList.remove('delivery-warning','delivery-success');$('send-result').textContent='Готовим предпросмотр…';$('send-dialog').showModal();prepareSend(true).then(()=>searchRecipients());};
$('send-search-form').onsubmit=e=>{e.preventDefault();searchRecipients();};$('send-query').oninput=()=>{clearTimeout(sendTimer);sendTimer=setTimeout(()=>searchRecipients(),300);};$('send-more').onclick=()=>searchRecipients(true);
const priorConfirmSend=$('confirm-send').onclick;
$('confirm-send').onclick=async()=>{if(!sendToken||current?.id!==sendMeeting)return;$('send-picker').hidden=true;document.querySelectorAll('#send-people button').forEach(b=>b.disabled=true);await priorConfirmSend();};
$('close-send').onclick=$('cancel-send').onclick=()=>{clearTimeout(sendUpdateTimer);$('send-dialog').close();sendToken=null;sendMeeting=null;sendSeq++;sendSearchSeq++;};
