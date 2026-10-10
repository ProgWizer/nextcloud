"""Exercise live Nextcloud actions with disposable test objects and an isolated DB."""
import json
import subprocess
from pathlib import Path

code=r'''import asyncio,json,os,secrets,tempfile,wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import quote
import bot,card_draft,nextcloud_objects as nc,object_actions as actions,review_ui as review,workflow_store as store
async def main():
 with tempfile.TemporaryDirectory(prefix='ux-objects-') as directory:
  os.environ['REVIEW_DB_PATH']=str(Path(directory)/'test.sqlite3')
  os.environ['ALLOWED_TELEGRAM_USER_IDS']='101'
  store.initialize()
  marker='[ТЕСТ] UX '+secrets.token_hex(6)
  board=None;collective=None;calendar_created=None;files=[];completed=[]
  def query(data):
   return SimpleNamespace(data=data,from_user=SimpleNamespace(id=101),answer=AsyncMock(),message=SimpleNamespace(answer=AsyncMock()))
  async def publish(draft_id,changes):
   item=store.list_items(draft_id,101)[0]
   store.change_payload(item['id'],101,changes)
   q=query('r:publish:'+item['id'])
   await review.publish_callback(q)
   result=store.get_item(item['id'],101)
   assert result['status']=='done', 'Synthetic publication failed: '+str(result.get('error_hint'))
   return result
  async def delete(item):
   q=query('o:item:'+item['id'])
   await actions.action_callback(q)
   args=q.message.answer.await_args
   buttons=args.kwargs.get('reply_markup')
   assert buttons, 'Synthetic delete preview missing'
   token=buttons.inline_keyboard[0][0].callback_data
   assert token.startswith('o:confirm:'), 'Synthetic deletion preview rejected: '+args.args[0]
   await actions.action_callback(query(token))
   assert store.get_item(item['id'],101)['deleted_at'], 'Synthetic deletion not confirmed'
   await actions.action_callback(query(token))
  try:
   board=await nc.create_board(marker)
   assert board.get('owner_access_confirmed'), 'New board owner access not confirmed'
   stack=await nc.create_stack(board['id'],'[ТЕСТ] Колонка')
   assignee=os.getenv('NEXTCLOUD_OWNER_USER')
   assert assignee, 'Synthetic assignment needs the configured owner'
   text=marker+'; исполнитель: '+assignee+'; срок: 2026-10-15.'
   draft=store.save_draft(101,'Поручение',text,card_draft.draft_from_text(text),source_kind='text')
   item=await publish(draft,{'board_id':board['id'],'board_name':marker,'stack_id':stack['id'],'stack_name':stack['title']})
   resource=actions.published_resource(item)
   current=await actions.snapshot(resource)
   assert current['card']['duedate'].startswith('2026-10-15'), 'Deadline missing from live card'
   assert item['payload'].get('assignee_uid')==assignee, 'Explicit account was not resolved automatically'
   def contains_assignee(value):
    if isinstance(value,dict): return any(contains_assignee(v) for v in value.values())
    if isinstance(value,list): return any(contains_assignee(v) for v in value)
    return value==assignee
   assert contains_assignee(current['card'].get('assignedUsers')), 'Native Deck assignment missing'
   await actions.stage_deck_edit(query('').message,101,resource,{'title':marker+' Изменено'})
   # Verify save through the same one-use callback, then delete the test card.
   current=await actions.snapshot(resource)
   token=store.stage_object_action(101,'edit',resource,{'version':current['version'],'changes':{'title':marker+' Изменено'}})
   await actions.action_callback(query('o:confirm:'+token))
   assert (await actions.snapshot(resource))['card']['title']==marker+' Изменено'
   await delete(item)
   completed.append('deck_create_date_auto_assign_edit_delete')
   raw='# [ТЕСТ]\n\n## Текст с таймкодами\n\n- **00:00–00:01** Подготовить тестовый баннер.\n'
   names={}
   for key,default,suffix in [('NEXTCLOUD_RECORDINGS_FOLDER','Записи встреч','.wav'),('NEXTCLOUD_RAW_FOLDER','Транскрибация встреч','.md')]:
    path=Path(directory)/(marker+suffix)
    if suffix=='.wav':
     with wave.open(str(path),'wb') as wav:
      wav.setnchannels(1);wav.setsampwidth(2);wav.setframerate(16000);wav.writeframes(b'\x00\x00'*8000)
    else: path.write_text(raw)
    folder=os.getenv(key,default)
    await bot.upload_to_nextcloud(path,folder)
    files.append({'name':path.name,'path':'/remote.php/dav/files/'+quote(os.getenv('NEXTCLOUD_USER'),safe='')+'/'+nc._safe_path(folder,path.name)})
    names[suffix]=path.name
   collective=await nc.create_collective(marker)
   assert collective.get('owner_access_confirmed'), 'Wiki section owner access not confirmed'
   draft=store.save_draft(101,names['.md'],raw,{'tasks':[],'wiki_draft':{'title':marker,'body':'[ТЕСТ] Решили подготовить баннер.'},'calendar_events':[]},source_recording_name=names['.wav'])
   wiki=await publish(draft,{'collective_id':collective['id'],'collective_name':collective['name']})
   current=await actions.snapshot(actions.published_resource(wiki))
   assert current['title']==marker
   await delete(wiki)
   completed.append('wiki_section_create_publish_delete')
   calendars=await nc.list_calendars(require_delete=True)
   calendar=next((c for c in calendars if '[ТЕСТ]' in c['name']),None)
   if calendar is None:
    calendar_created='/remote.php/dav/calendars/'+quote(os.getenv('NEXTCLOUD_USER'),safe='')+'/ux-'+secrets.token_hex(6)+'/'
    body=('<c:mkcalendar xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:set><d:prop><d:displayname>'+marker+'</d:displayname><c:supported-calendar-component-set><c:comp name="VEVENT"/></c:supported-calendar-component-set></d:prop></d:set></c:mkcalendar>').encode()
    await nc._request('MKCALENDAR',calendar_created,data=body,extra_headers={'Content-Type':'application/xml'},expected=(201,204))
    calendar=next(c for c in await nc.list_calendars(require_delete=True) if c['url_path']==calendar_created)
   draft=store.save_draft(101,names['.md'],raw,{'tasks':[],'wiki_draft':None,'calendar_events':[{'title':marker,'details':'[ТЕСТ]','start':'2026-10-15T10:00+03:00','end':'2026-10-15T11:00+03:00','evidence_quote':'Подготовить тестовый баннер.','timecode':'00:00'}]},source_recording_name=names['.wav'])
   event=await publish(draft,{'calendar_url':calendar['url_path'],'calendar_name':calendar['name']})
   current=await actions.snapshot(actions.published_resource(event))
   await delete(event)
   status,_=await nc._request('GET',current['path'],expected=(404,))
   assert status==404
   completed.append('calendar_create_delete_etag')
   print(json.dumps({'live_operations':completed,'telegram_messages_sent':0,'live_review_database_changed':False}))
  finally:
   for f in files:
    assert f['name'].startswith('[ТЕСТ] UX ') and '/' not in f['name']
    await nc._request('DELETE',f['path'],expected=(204,))
   if collective:
    assert collective['name']==marker
    await nc._request('DELETE',nc.COLLECTIVES_PATH+'/collectives/'+str(collective['id']),expected=(200,))
   if board:
    assert board['title']==marker
    await nc._request('DELETE',nc.DECK_PATH+'/boards/'+str(board['id']),expected=(200,204))
   if calendar_created:
    assert '/ux-' in calendar_created
    await nc._request('DELETE',calendar_created,expected=(204,))
asyncio.run(main())'''
result=subprocess.run(['docker','exec','nextcloud-tgbot','python','-c',code],capture_output=True,text=True)
print(result.stdout)
if result.returncode:
    print(result.stderr[-3500:])
else:
    Path('/root/tgbot-logic-fixes-20261010/live-objects.json').write_text(result.stdout)
raise SystemExit(result.returncode)
