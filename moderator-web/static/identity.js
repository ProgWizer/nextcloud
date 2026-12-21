'use strict';
// Presentation only: the backend authorizes every API and worker action.
(async()=>{
 try{
  const response=await fetch('/api/session',{cache:'no-store'});if(response.status===401){location.assign('/auth/login');return;}
  const session=await response.json();if(session.access!=='oidc')return;
  window.clerkSession=session;
  const container=document.querySelector('.top-right');
  const label=document.createElement('span');label.className='muted';
  const role=session.admin?'Администратор':session.roles.includes('editor')?'Редактор':session.roles.includes('viewer')?'Просмотр':'Доступ не назначен';
  label.textContent=session.user.name+' · '+role;container?.append(label);
  if(session.admin){const link=document.createElement('a');link.className='button';link.href='/access';link.textContent='Доступы';container?.append(link);}
  const logout=document.createElement('button');logout.className='button';logout.textContent='Выйти';
  logout.title='Выйти только из Транскрибатора';
  logout.onclick=async()=>{
   logout.disabled=true;
   try{
    const response=await fetch('/auth/logout',{method:'POST',headers:{'X-Requested-With':'Transcriber'}});
    if(!response.ok)throw new Error('logout');
    location.assign('/');
   }catch{logout.disabled=false;const notice=document.getElementById('notice');if(notice){notice.hidden=false;notice.textContent='Не удалось выйти. Попробуйте ещё раз.';}}
  };container?.append(logout);
  if(!session.roles.length){const notice=document.getElementById('notice');if(notice){notice.hidden=false;notice.textContent='Вы вошли. Администратор должен назначить группу доступа и разрешённые встречи или проекты.';}}
  const viewer=!session.admin&&!session.roles.includes('editor');
  document.body.dataset.clerkRole=viewer?'viewer':session.admin?'admin':'editor';
  const adminOnly=['participants-button','create-project','edit-template','book-rules-open','library-create-book','library-rules-open','folder-create-form','book-create-chapter','book-original-create-chapter'];
  const editOnly=['edit-protocol','send-protocol','stop-recording','move-project','regenerate-summary','new-meeting','tasks-new','tasks-import','tasks-preview','book-preview','book-confirm','summary-template'];
  function permissions(){for(const id of [...(!session.admin?adminOnly:[]),...(viewer?editOnly:[])]){const node=document.getElementById(id);if(node)node.hidden=!(id==='participants-button' && node.dataset.rosterOwner==='yes');}}
  permissions();new MutationObserver(permissions).observe(document.body,{childList:true,subtree:true});
 }catch{/* API errors are displayed by the page's ordinary error handling. */}
})();
