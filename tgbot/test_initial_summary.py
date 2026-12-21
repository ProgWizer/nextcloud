import os,sqlite3,tempfile,unittest
from pathlib import Path
from unittest.mock import patch,AsyncMock
import web_workflow as wf,workflow_store as store,web_commands as commands
import nextcloud_objects as nc

class InitialSummaryTests(unittest.IsolatedAsyncioTestCase):
 async def asyncSetUp(self):
  self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
  root=Path(self.temp.name);(root/'web').mkdir()
  e=patch.dict(os.environ,{'REVIEW_DB_PATH':str(root/'main.sqlite3'),'WEB_STATE_PATH':str(root/'web'),'WEB_ADMIN_UID':'fixture','NEXTCLOUD_BASE_URL':'https://nextcloud.invalid','NEXTCLOUD_PUBLIC_URL':'https://nextcloud.invalid','NEXTCLOUD_USER':'fixture','NEXTCLOUD_PASSWORD':'synthetic-only'})
  e.start();self.addCleanup(e.stop)
  for kind,path in [('main',root/'main.sqlite3'),('web',root/'web/commands.sqlite3')]:
   with sqlite3.connect(path) as db:db.executescript('BEGIN;'+Path(__file__).with_name('purge-fixture-'+kind+'.sql').read_text(encoding='utf-8')+'COMMIT;')
  with store._connect() as db:
   db.execute("INSERT INTO materials(id,user_id,source_name,kind,status,created_at,updated_at,raw_text,checked_text,policy_hash,protocol_text,generation_state,storage_folder,capture_partial) VALUES('m',101,'Fixture','meeting','passed',1,1,'RAW','CHECKED','policy','','ready','Транскрибатор_тест/Записи и встречи/A/08-12-2026/Fixture',1)")
  self.remote=None;self.fail_put=False;self.put_headers=[]
  async def request(method,path,**kw):
   if method=='MKCOL':return 201,b''
   if method=='PUT':
    self.put_headers.append(kw['extra_headers'])
    if self.fail_put:raise nc.NextcloudError('fixture',status=412)
    self.remote=kw['data'];return 201,b''
   status=200 if self.remote is not None else 404
   value=(status,self.remote or b'')
   return (*value,{'ETag':'"fixture-etag"'}) if kw.get('include_headers') else value
  p=patch.object(wf.nc,'_request',AsyncMock(side_effect=request));p.start();self.addCleanup(p.stop)
  p=patch('web_templates.generate',AsyncMock(return_value=({'fixture':True},{})));self.generate=p.start();self.addCleanup(p.stop)
  p=patch('openai_pipeline.render_recording_summary',return_value='NEW PROTOCOL');p.start();self.addCleanup(p.stop)
 def item(self):return store.get_material('m',101)
 def value(self):
  m=self.item();return {'version':wf.digest(''),'create':True,'partial_ack':True,'create_version':store.generation_version(m)}
 async def test_first_protocol_with_explicit_partial_ack_creates_only_once(self):
  value=self.value()
  result=await wf.regenerate(self.item(),value)
  self.assertIn('создан',result['message'])
  self.assertEqual(self.item()['protocol_text'],'NEW PROTOCOL');self.assertEqual(self.item()['generation_state'],'done')
  self.assertEqual(self.item()['capture_partial'],1);self.assertEqual(self.item()['checked_text'],'CHECKED')
  self.assertEqual(self.put_headers[0]['If-None-Match'],'*')
  with self.assertRaises(ValueError):await wf.regenerate(self.item(),value)
  self.assertEqual(self.generate.await_count,1)
 async def test_root_document_does_not_block_meeting_without_protocol(self):
  original=wf.nc._request.side_effect
  with wf.identity.service_scope():
   expected=wf.projects.path(__import__('protocol_storage')._target(self.item())[0]+'/'+__import__('bitrix_notifications').EDITOR_FILE)
   root=wf.projects.path('/'+__import__('bitrix_notifications').EDITOR_FILE)
  self.assertNotEqual(root,expected)
  async def scoped(method,path,**kwargs):
   if method=='MKCOL':
    self.assertEqual(path,expected.rsplit('/',1)[0]);return 201,b''
   if method=='HEAD':
    if path==root:return 200,b''
    self.assertEqual(path,expected)
    return 404,b''
   self.assertEqual(path,expected)
   return await original(method,path,**kwargs)
  wf.nc._request.side_effect=scoped
  await wf.regenerate(self.item(),self.value())
  self.assertEqual(self.item()['protocol_text'],'NEW PROTOCOL')
  self.generate.assert_awaited_once()
 async def test_partial_without_ack_never_calls_model(self):
  value=self.value();value['partial_ack']=False
  with self.assertRaises(ValueError):await wf.regenerate(self.item(),value)
  self.generate.assert_not_awaited()
 async def test_changed_checked_version_never_calls_model(self):
  value=self.value()
  with store._connect() as db:db.execute("UPDATE materials SET checked_text='CHANGED' WHERE id='m'")
  with self.assertRaises(ValueError):await wf.regenerate(self.item(),value)
  self.generate.assert_not_awaited()
 async def test_existing_remote_file_is_never_overwritten(self):
  self.fail_put=True;self.remote=b'USER DOCUMENT'
  with self.assertRaises(ValueError):await wf.regenerate(self.item(),self.value())
  self.generate.assert_not_awaited()
  self.assertEqual(self.remote,b'USER DOCUMENT')
  self.assertEqual(self.item()['protocol_text'],'')
 async def test_unchecked_text_never_calls_model(self):
  value=self.value()
  with store._connect() as db:db.execute("UPDATE materials SET status='failed' WHERE id='m'")
  with self.assertRaises(ValueError):await wf.regenerate(self.item(),value)
  self.generate.assert_not_awaited()
 async def test_existing_protocol_still_uses_version_guard(self):
  with store._connect() as db:db.execute("UPDATE materials SET protocol_text='OLD',generation_state='done' WHERE id='m'")
  self.remote=b'OLD'
  await wf.regenerate(self.item(),{'version':wf.digest('OLD')})
  self.assertEqual(self.item()['protocol_text'],'NEW PROTOCOL')
  self.assertEqual(self.put_headers[0]['If-Match'],'"fixture-etag"')

if __name__=='__main__':unittest.main()
