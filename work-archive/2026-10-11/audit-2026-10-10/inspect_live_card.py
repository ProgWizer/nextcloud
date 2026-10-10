import subprocess
code='''import asyncio,os,secrets,json,re
import nextcloud_objects as nc
async def main():
 marker='[ТЕСТ] edit-probe-'+secrets.token_hex(6)
 board=await nc.create_board(marker)
 try:
  stack=await nc.create_stack(board['id'],'[ТЕСТ]')
  item={'id':secrets.token_hex(6),'source_kind':'text','source_name':'Поручение','payload':{'title':marker,'description':'[ТЕСТ]',
    'board_id':board['id'],'stack_id':stack['id'],'due_date':'2026-10-15','evidence_quote':'[ТЕСТ]'}}
  link=await nc.create_card(item)
  ident=int(re.search(r'/card/(\\d+)',link)[1])
  card=await nc.get_card(board['id'],stack['id'],ident)
  print(json.dumps({'owner_type':type(card.get('owner')).__name__,'owner_keys':list(card['owner'].keys()) if isinstance(card.get('owner'),dict) else [],'date_present':bool(card.get('duedate'))}))
  try:
   await nc.update_card(board['id'],stack['id'],card,{'title':marker+' changed'})
   print('EDIT_SUCCEEDED')
  except nc.NextcloudError as error: print(str(error))
 finally:
  assert board['title']==marker
  await nc._request('DELETE',nc.DECK_PATH+'/boards/'+str(board['id']),expected=(200,204))
asyncio.run(main())'''
subprocess.run(['docker','exec','nextcloud-tgbot','python','-c',code],check=True)
