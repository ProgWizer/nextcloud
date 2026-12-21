import secrets
from test_meeting_trash import TrashTests
import web_commands as commands

class PurgeAPITests(TrashTests):
 async def test_only_admin_with_csrf_can_queue_and_main_worker_does_not_claim(self):
  await self.client.post('/api/meeting-trash/mine/delete',headers=self.headers('admin'),json={'confirmation':'mine'})
  url='/api/meeting-trash/mine/purge';key='a'*32
  self.assertEqual((await self.client.post(url,headers=self.headers('alice'),json={'operation':'preview'})).status,403)
  self.assertEqual((await self.client.post(url,headers={'Cookie':self.headers('admin')['Cookie']},json={'operation':'preview'})).status,403)
  headers=dict(self.headers('admin'));headers['Idempotency-Key']=key
  r=await self.client.post(url,headers=headers,json={'operation':'preview'});self.assertEqual(r.status,202)
  self.assertIsNone(commands.claim())
  self.assertEqual(commands.result(key)['state'],'purge_queued')
  self.assertEqual((await self.client.get('/api/meeting-purge/'+key,headers=self.headers('alice'))).status,403)
 async def test_queue_request_is_bound_to_owner_and_exact_payload(self):
  await self.client.post('/api/meeting-trash/mine/delete',headers=self.headers('admin'),json={'confirmation':'mine'})
  headers=dict(self.headers('admin'));headers['Idempotency-Key']='b'*32
  url='/api/meeting-trash/mine/purge'
  self.assertEqual((await self.client.post(url,headers=headers,json={'operation':'preview'})).status,202)
  self.assertEqual((await self.client.post(url,headers=headers,json={'operation':'preview'})).status,202)
  self.assertEqual((await self.client.post(url,headers=headers,json={'operation':'confirm','token':'different','confirmation':'mine'})).status,409)

 async def test_cannot_read_other_action_through_purge_status(self):
  key='c'*32
  commands.enqueue(key,'save',{'material_id':'mine'},self.users['admin'])
  self.assertEqual((await self.client.get('/api/meeting-purge/'+key,headers=self.headers('admin'))).status,404)
 async def test_completed_request_replays_after_trash_row_removed(self):
  await self.client.post('/api/meeting-trash/mine/delete',headers=self.headers('admin'),json={'confirmation':'mine'})
  headers=dict(self.headers('admin'));headers['Idempotency-Key']='d'*32
  url='/api/meeting-trash/mine/purge'
  await self.client.post(url,headers=headers,json={'operation':'preview'})
  commands.finish('d'*32,'done',{'token':'fixture'})
  with commands.connect() as db:db.execute("DELETE FROM web_meeting_trash WHERE material_id='mine'")
  r=await self.client.post(url,headers=headers,json={'operation':'preview'})
  self.assertEqual(r.status,200);self.assertEqual((await r.json())['result']['token'],'fixture')
