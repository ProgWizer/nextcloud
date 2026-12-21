import sqlite3,unittest
from unittest.mock import patch
from test_oidc_access import Access
import meeting_trash as trash,web_access as access
class TrashTests(Access):
 async def asyncSetUp(self):
  await super().asyncSetUp()
  with sqlite3.connect(self.temp.name+'/main.sqlite') as db:
   db.execute("ALTER TABLE materials ADD COLUMN status TEXT DEFAULT 'passed'")
   db.execute("ALTER TABLE materials ADD COLUMN generation_state TEXT DEFAULT 'done'")
 async def test_delete_restore_and_old_links(self):
  url='/api/meeting-trash/mine/delete'
  self.assertEqual((await self.client.post(url,headers=self.headers('alice'),json={'confirmation':'mine'})).status,403)
  self.assertEqual((await self.client.post(url,headers=self.headers('admin'),json={'confirmation':'wrong'})).status,409)
  self.assertEqual((await self.client.post(url,headers=self.headers('admin'),json={'confirmation':'mine'})).status,200)
  self.assertIn('mine',trash.deleted_ids())
  self.assertFalse(access.can_view(self.users['admin'],'mine'))
  self.assertEqual((await self.client.get('/api/meetings/mine',headers=self.headers('admin'))).status,404)
  with self.assertRaises(access.Denied):access.authorize(self.users['admin'],'save',{'material_id':'mine'})
  rows=(await (await self.client.get('/api/meeting-trash',headers=self.headers('admin'))).json())['items'];self.assertEqual(rows[0]['title'],'mine')
  self.assertEqual((await self.client.post('/api/meeting-trash/mine/restore',headers=self.headers('admin'),json={'confirmation':'mine'})).status,200)
  self.assertNotIn('mine',trash.deleted_ids());self.assertTrue(access.can_view(self.users['admin'],'mine'))
  with sqlite3.connect(self.temp.name+'/main.sqlite') as db:self.assertEqual(db.execute('SELECT count(*) FROM materials').fetchone()[0],2)
 async def test_processing_cannot_be_deleted(self):
  with sqlite3.connect(self.temp.name+'/main.sqlite') as db:db.execute("UPDATE materials SET status='checking' WHERE id='mine'")
  self.assertEqual((await self.client.post('/api/meeting-trash/mine/delete',headers=self.headers('admin'),json={'confirmation':'mine'})).status,409)
  self.assertFalse(trash.deleted_ids())
 async def test_pending_action_and_csrf(self):
  import web_commands as c
  c.enqueue('b'*32,'save',{'material_id':'mine'},self.users['admin'])
  self.assertEqual((await self.client.post('/api/meeting-trash/mine/delete',headers=self.headers('admin'),json={'confirmation':'mine'})).status,409)
  self.assertEqual((await self.client.post('/api/meeting-trash/mine/delete',headers={'Cookie':self.headers('admin')['Cookie']},json={'confirmation':'mine'})).status,403)
if __name__=='__main__':unittest.main()
