'use strict';
// Build DOM nodes; raw HTML and unsafe link schemes never become executable.
function markdownInline(text, root) {
  const pattern=/(`[^`\n]+`|\*\*[^*\n]+\*\*|__[^_\n]+__|\*[^*\n]+\*|\[[^\]\n]+\]\(https?:\/\/[^\s)]+\))/g;
  let start=0;
  for(const match of text.matchAll(pattern)) {
    root.append(document.createTextNode(text.slice(start,match.index)));
    const value=match[0];let node;
    if(value.startsWith('`')) {node=document.createElement('code');node.textContent=value.slice(1,-1);}
    else if(value.startsWith('[')) {const link=value.match(/^\[([^\]]+)\]\((.+)\)$/);node=document.createElement('a');node.textContent=link[1];node.href=link[2];node.target='_blank';node.rel='noopener noreferrer';}
    else {node=document.createElement(value.startsWith('**')||value.startsWith('__')?'strong':'em');node.textContent=value.slice(node.tagName==='STRONG'?2:1,node.tagName==='STRONG'?-2:-1);}
    root.append(node);start=match.index+value.length;
  }
  root.append(document.createTextNode(text.slice(start)));
}
function renderMarkdown(text, root) {
  root.replaceChildren();const lines=String(text||'').replace(/\r/g,'').split('\n');let list=null,quote=null;
  const block=(tag,value,parent=root)=>{const node=document.createElement(tag);markdownInline(value,node);parent.append(node);return node;};
  for(let i=0;i<lines.length;i++) {
    const line=lines[i];
    if(/^\s*```/.test(line)) {const code=[];while(++i<lines.length&&!/^\s*```/.test(lines[i]))code.push(lines[i]);const pre=document.createElement('pre'),node=document.createElement('code');node.textContent=code.join('\n');pre.append(node);root.append(pre);list=quote=null;continue;}
    if(!line.trim()) {list=quote=null;continue;}
    if(/^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/.test(line)) {root.append(document.createElement('hr'));list=quote=null;continue;}
    const heading=line.match(/^\s*(#{1,6})\s+(.+?)\s*#*$/);
    if(heading&&heading[1]==='##'&&heading[2]==='Основания по расшифровке') {
      const details=document.createElement('details'),summary=document.createElement('summary'),body=document.createElement('div');
      summary.textContent='Основания по расшифровке — таймкоды и цитаты';details.append(summary,body);root.append(details);
      const section=[];while(i+1<lines.length&&!/^##\s/.test(lines[i+1]))section.push(lines[++i]);
      renderMarkdown(section.join('\n'),body);list=quote=null;continue;
    }
    if(heading) {block('h'+Math.min(heading[1].length+1,6),heading[2]);list=quote=null;continue;}
    if(line.includes('|')&&i+1<lines.length&&/^\s*\|?\s*:?-{3,}[-:|\s]*$/.test(lines[i+1])) {
      const table=document.createElement('table'),head=document.createElement('thead'),body=document.createElement('tbody');
      const cells=row=>row.trim().replace(/^\||\|$/g,'').split('|').map(x=>x.trim());
      const tr=document.createElement('tr');for(const cell of cells(line))block('th',cell,tr);head.append(tr);i++;
      while(i+1<lines.length&&lines[i+1].includes('|')&&lines[i+1].trim()) {const tr=document.createElement('tr');for(const cell of cells(lines[++i]))block('td',cell,tr);body.append(tr);}
      table.append(head,body);const wrap=document.createElement('div');wrap.className='markdown-table';wrap.append(table);root.append(wrap);list=quote=null;continue;
    }
    const quoted=line.match(/^\s*>\s?(.*)$/);
    if(quoted) {if(!quote){quote=document.createElement('blockquote');root.append(quote);}block('p',quoted[1],quote);list=null;continue;}
    quote=null;const bullet=line.match(/^\s*(?:([-*+])|\d+[.)])\s+(.*)$/);
    if(bullet) {const tag=bullet[1]?'UL':'OL';if(!list||list.tagName!==tag){list=document.createElement(tag.toLowerCase());root.append(list);}block('li',bullet[2],list);continue;}
    list=null;block('p',line);
  }
}
