// Persistent, dismissible notifications. User content is always text, never HTML.
const notificationHost=document.createElement('aside');
notificationHost.id='notifications';notificationHost.setAttribute('aria-label','Уведомления');
notificationHost.setAttribute('popover','manual');document.body.append(notificationHost);
// A body-level popover is visible above a modal but remains inert outside it.
// Keep it inside the current modal so its close button can receive input.
function placeNotifications(){
 const dialogs=[...document.querySelectorAll('dialog[open]')].filter(d=>d.matches(':modal'));
 const parent=dialogs.at(-1)||document.body;
 if(notificationHost.parentElement!==parent){
  if(notificationHost.matches(':popover-open'))notificationHost.hidePopover();
  parent.append(notificationHost);
 }
 if(notificationHost.children.length&&notificationHost.showPopover&&!notificationHost.matches(':popover-open'))notificationHost.showPopover();
}
new MutationObserver(placeNotifications).observe(document.body,{subtree:true,attributes:true,attributeFilter:['open']});
function saveNotifications(){try{sessionStorage.setItem('transcriber-notifications',JSON.stringify([...notificationHost.children].map(n=>({key:n.dataset.key,message:n.firstChild.textContent,error:n.classList.contains('notification-error')}))));}catch(e){}}
function notifyUser(message,error=false,key=''){
 if(!message?.trim())return;
 let card=key?[...notificationHost.children].find(n=>n.dataset.key===key):null;
 if(!card){card=element('section','notification');card.dataset.key=key;const text=element('p');const close=element('button','icon-button','×');close.type='button';close.setAttribute('aria-label','Закрыть уведомление');close.onclick=()=>{card.remove();saveNotifications();if(!notificationHost.children.length&&notificationHost.hidePopover)notificationHost.hidePopover();};card.append(text,close);notificationHost.append(card);}
 card.classList.toggle('notification-error',error);card.firstChild.textContent=message;
 card.setAttribute('role',error?'alert':'status');saveNotifications();
 placeNotifications();
}
for(const id of ['action-notice','tasks-notice','tasks-confirm-result','send-result','folders-notice','library-notice','project-error','new-status','template-result','book-result']){
 const node=$(id);if(!node)continue;
 new MutationObserver(()=>{const text=node.textContent.trim();if(text&&node.getClientRects().length){notifyUser(text,node.classList.contains('error')||/не удалось|ошибка|не подтвержден/i.test(text),id);}}).observe(node,{childList:true,subtree:true,characterData:true,attributes:true,attributeFilter:['hidden','class']});
}

try{const saved=JSON.parse(sessionStorage.getItem("transcriber-notifications")||"[]");for(const n of saved)notifyUser(n.message,n.error,n.key);}catch(e){}
