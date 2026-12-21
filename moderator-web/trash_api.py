"""Administrator-only reversible removal from the website."""
import asyncio
import re,json,time,secrets
from aiohttp import web
import web_access as access
import web_commands as commands
import meeting_trash as trash
from actions import csrf

def admin(request):
 if not access.enabled() or not access.is_admin(request['principal']):raise web.HTTPForbidden(text='Удаление и восстановление доступны только администратору.')

async def listing(request):
 admin(request)
 with commands.connect() as db:
  exists=db.execute("SELECT 1 FROM sqlite_master WHERE name='web_meeting_trash'").fetchone()
  rows=[dict(r) for r in db.execute('SELECT material_id,title,deleted_at FROM web_meeting_trash ORDER BY deleted_at DESC')] if exists else []
 return web.json_response({'items':rows})

async def update(request):
 admin(request);csrf(request)
 if request.content_length and request.content_length>4096:raise web.HTTPBadRequest(text='Слишком большой запрос.')
 value=await request.json()
 if not isinstance(value,dict):raise web.HTTPBadRequest(text='Некорректный запрос.')
 ident=request.match_info['ident'];restore=request.match_info['operation']=='restore'
 from server import connect,rows
 try:
  if restore:
   with commands.connect() as db:
    found=db.execute("SELECT 1 FROM sqlite_master WHERE name='web_meeting_trash'").fetchone()
    item=db.execute('SELECT title FROM web_meeting_trash WHERE material_id=?',(ident,)).fetchone() if found else None
   if not item:raise ValueError('Встреча не найдена в корзине.')
   title=item['title']
  else:
   item=next((m for m in rows() if m['id']==ident),None)
   if not item:raise ValueError('Встреча не найдена.')
   title=item['title']
  if value.get('confirmation')!=title:raise ValueError('Введите точное название встречи для подтверждения.')
  with connect() as db:trash.assert_idle(db,ident)
  await asyncio.to_thread(trash.change,ident,title,request['principal']['id'],restore=restore)
 except ValueError as e:raise web.HTTPConflict(text=str(e))
 return web.json_response({'ok':True,'message':'Встреча восстановлена.' if restore else 'Встреча перемещена в корзину. Файлы и публикации не удалены.'})

async def purge_submit(request):
 admin(request);csrf(request)
 if request.content_length and request.content_length>4096:raise web.HTTPBadRequest(text='Слишком большой запрос.')
 value=await request.json()
 if not isinstance(value,dict) or value.get('operation') not in {'preview','confirm'}:raise web.HTTPBadRequest(text='Некорректное действие.')
 ident=request.match_info['ident'];user=request['principal']
 payload={'material_id':ident}
 if value['operation']=='confirm':
  if not isinstance(value.get('token'),str) or not isinstance(value.get('confirmation'),str):raise web.HTTPBadRequest(text='Подтвердите удаление.')
  payload.update(token=value['token'],confirmation=value['confirmation'])
 key=request.headers.get('Idempotency-Key','')
 if not re.fullmatch('[0-9a-f]{32}',key):raise web.HTTPBadRequest(text='Обновите страницу и повторите действие.')
 action='meeting_purge_'+value['operation']
 with commands.connect() as db:
  db.execute('BEGIN IMMEDIATE')
  old=db.execute('SELECT action,payload FROM commands WHERE id=?',(key,)).fetchone()
  owner=db.execute('SELECT user_id FROM web_command_owners WHERE command_id=?',(key,)).fetchone() if old else None
  if old:
   if not owner or owner[0]!=user['id'] or old['action']!=action or json.loads(old['payload'])!=payload:raise web.HTTPConflict(text='Этот запрос уже использован.')
  else:
   if not db.execute("SELECT 1 FROM sqlite_master WHERE name='web_meeting_trash'").fetchone() or not db.execute('SELECT 1 FROM web_meeting_trash WHERE material_id=?',(ident,)).fetchone():raise web.HTTPConflict(text='Встреча не найдена в корзине.')
   db.execute("INSERT INTO commands(id,action,payload,state,created) VALUES(?,?,?,'purge_queued',?)",(key,action,json.dumps(payload),int(time.time())))
   db.execute('INSERT INTO web_command_owners VALUES(?,?,?)',(key,user['token_hash'],user['id']))
 result=commands.result(key)
 return web.json_response(result,status=202 if result['state'] in {'purge_queued','purge_running'} else 200)

async def purge_status(request):
 admin(request)
 ident=request.match_info['command']
 if not re.fullmatch('[0-9a-f]{32}',ident) or not access.command_owner(ident,request['principal']):raise web.HTTPNotFound()
 with commands.connect() as db:
  action=db.execute('SELECT action FROM commands WHERE id=?',(ident,)).fetchone()
 if not action or action[0] not in {'meeting_purge_preview','meeting_purge_confirm'}:raise web.HTTPNotFound()
 row=commands.result(ident)
 if not row:raise web.HTTPNotFound()
 return web.json_response(row)

def routes(app):
 app.router.add_get('/api/meeting-trash',listing)
 app.router.add_post('/api/meeting-trash/{ident}/purge',purge_submit)
 app.router.add_get('/api/meeting-purge/{command}',purge_status)
 app.router.add_post('/api/meeting-trash/{ident}/{operation:delete|restore}',update)
