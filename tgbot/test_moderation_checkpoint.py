import os,tempfile,unittest,sqlite3
from pathlib import Path
from unittest.mock import patch
from cryptography.fernet import Fernet
from test_moderation import ModelTransportTests
from moderation import moderate_transcript
from processing_failure import ModerationFailure
import moderation_checkpoint as cp
class CheckpointTests(ModelTransportTests):
 async def asyncSetUp(self):
  await super().asyncSetUp();self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
  root=Path(self.temp.name);key=root/'key';key.write_bytes(Fernet.generate_key());key.chmod(0o600)
  env=patch.dict(os.environ,{'REVIEW_DB_PATH':str(root/'main.sqlite3'),'IDENTITY_KEY_FILE':str(key)});env.start();self.addCleanup(env.stop)
 async def test_completed_fragment_reused_after_failure(self):
  def response(payload):
   if len(self.payloads)==2:raise RuntimeError('synthetic unavailable')
   return self.result
  self.result_factory=response
  with cp.scope(1,'meeting-a'):
   with self.assertRaises(ModerationFailure):await moderate_transcript('a'*8000,self.policy)
   self.result_factory=None
   result=await moderate_transcript('a'*8000,self.policy)
  self.assertEqual(result.status,'passed');self.assertEqual(len(self.payloads),3)
 async def test_split_tree_reused_and_user_isolated(self):
  def response(payload):
   size=len(payload['messages'][-1]['content'].split('\n\n',1)[1]);self.statistics={'prompt_eval_count':3000,'done_reason':'length' if size>4000 else 'stop'};return self.result
  self.result_factory=response
  with cp.scope(1,'meeting-a'):
   await moderate_transcript('a'*2500+'b'*2500,self.policy);self.assertEqual(len(self.payloads),3)
   await moderate_transcript('a'*2500+'b'*2500,self.policy);self.assertEqual(len(self.payloads),3)
  with cp.scope(2,'meeting-a'):
   await moderate_transcript('a'*2500+'b'*2500,self.policy);self.assertEqual(len(self.payloads),6)
  with cp.scope(1,'meeting-b'):
   await moderate_transcript('a'*2500+'b'*2500,self.policy);self.assertEqual(len(self.payloads),9)
 async def test_private_result_encrypted_and_policy_changes_key(self):
  payload={'model':'fixture','messages':[{'content':'PRIVATE-DATA-DO-NOT-STORE-RAW'}]};digest=cp.key(payload)
  with cp.scope(1,'m'):
   cp.save(digest,{'message':'PRIVATE-DATA-DO-NOT-STORE-RAW'});self.assertIsNotNone(cp.load(digest))
   self.assertIsNone(cp.load(cp.key({**payload,'model':'different'})))
  raw=(Path(self.temp.name)/'moderation-progress.sqlite3').read_bytes();self.assertNotIn(b'PRIVATE-DATA-DO-NOT-STORE-RAW',raw)
if __name__=='__main__':unittest.main()
