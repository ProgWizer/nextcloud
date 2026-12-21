import asyncio,os,tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, main
from unittest.mock import patch,AsyncMock
import workflow_store as store
import automatic_summary as automatic
import media_jobs


class AutomaticIsolationTests(IsolatedAsyncioTestCase):
 def setUp(self):
  temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
  env=patch.dict(os.environ,{'REVIEW_DB_PATH':str(Path(temp.name)/'reviews.sqlite3'),'OPENAI_API_KEY':'synthetic-only'},clear=True);env.start();self.addCleanup(env.stop)
  store.initialize();automatic.initialize()
 def ready(self,key='fixture'):
  job,_=media_jobs.enqueue(101,submission_key=key,chat_id=101,file_id='fixture',file_size=10,source_name=key,kind='meeting',original_filename='x.wav',stamp='test',recording_target='x.wav')
  ident=job['material_id'];store.update_material(ident,101,status='passed',checked_text='Test words',policy_hash='p',cloud_saved=1,cloud_access=1)
  with store._connect() as db:db.execute("UPDATE media_jobs SET state='done' WHERE material_id=?",(ident,))
  automatic.enroll(ident);return ident
 def test_owner_claim_atomic_and_recovery_never_replays(self):
  ident=self.ready();item=store.get_material(ident,101)
  claim=store.claim_generation(ident,101,store.generation_version(item),claim_prefix='auto:summary:')
  self.assertTrue(claim['generation_nonce'].startswith('auto:summary:'))
  self.assertIsNone(store.claim_generation(ident,101,store.generation_version(item),claim_prefix='auto:summary:'))
  store.recover_interrupted_materials(external_actions=False)
  self.assertEqual(store.get_material(ident,101)['generation_state'],'generating')
  automatic.recover()
  self.assertEqual(store.get_material(ident,101)['generation_state'],'attention')
  self.assertEqual(store.get_material(ident,101)['checked_text'],'Test words')
 def test_recovery_does_not_touch_other_summary_owners(self):
  ident=self.ready()
  with store._connect() as db:db.execute("UPDATE materials SET generation_state='generating',generation_nonce='web:summary:other' WHERE id=?",(ident,))
  automatic.recover()
  self.assertEqual(store.get_material(ident,101)['generation_state'],'generating')
 def test_recovery_preserves_successful_protocol(self):
  ident=self.ready()
  with store._connect() as db:db.execute("UPDATE materials SET generation_state='done',generation_nonce='auto:summary:old',protocol_text='saved' WHERE id=?",(ident,))
  automatic.recover()
  self.assertEqual(store.get_material(ident,101)['protocol_text'],'saved')
  self.assertEqual(store.get_material(ident,101)['generation_state'],'done')
 def test_unknown_claim_owner_refused(self):
  ident=self.ready()
  with self.assertRaises(ValueError):store.claim_generation(ident,101,'x',claim_prefix='arbitrary')
 async def test_notifications_continue_while_automatic_model_is_waiting(self):
  import bitrix_schedule,bitrix_notifications
  ident=self.ready();started,release,notified=asyncio.Event(),asyncio.Event(),asyncio.Event()
  async def generate(item,channel):
   started.set();await release.wait()
   with store._connect() as db:db.execute("UPDATE materials SET generation_state='done',protocol_text='synthetic' WHERE id=?",(ident,))
  async def notify(*args):notified.set()
  backend=SimpleNamespace(allowed_user_ids=lambda:{101},generate_protocol=AsyncMock(side_effect=generate))
  with patch('identity.validate_current',new=AsyncMock()),patch.object(bitrix_schedule,'generate_ready',new=AsyncMock()),patch.object(bitrix_notifications,'notify_ready',new=notify):
   tasks=[asyncio.create_task(automatic.serve(backend,None))]
   try:
    await asyncio.wait_for(started.wait(),3)
    tasks.append(asyncio.create_task(bitrix_schedule.serve_protocols(backend,None,generation=False)))
    await asyncio.wait_for(notified.wait(),3)
    self.assertFalse(release.is_set());backend.generate_protocol.assert_awaited_once()
    release.set();await asyncio.sleep(.05)
   finally:
    for task in tasks:task.cancel()
    await asyncio.gather(*tasks,return_exceptions=True)


if __name__=='__main__':main()
