import json,os,tempfile,time,unittest
from pathlib import Path
from unittest.mock import patch
import workflow_store as store
import web_commands as commands
import status_overview as overview


class OverviewTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
  env=patch.dict(os.environ,{'REVIEW_DB_PATH':str(Path(self.tmp.name)/'reviews.sqlite3'),'WEB_STATE_PATH':self.tmp.name,'SERVICE_STATUS_ROOT':self.tmp.name},clear=True);env.start();self.addCleanup(env.stop)
  store.initialize();commands.initialize()
  self.user={'id':'viewer','groups_json':'["clerk-viewer"]'};self.admin={'id':'admin','groups_json':'["clerk-admin"]'}
  for ident in ['mine','hidden']:
   with store._connect() as db:db.execute("INSERT INTO materials(id,user_id,source_name,kind,status,created_at,updated_at) VALUES(?,101,?,'meeting','passed',1,1)",(ident,ident))
  self.meetings=[{'id':'mine','title':'My meeting','state':'ready','generation_state':'ready'}]
 def test_counts_and_names_never_include_inaccessible_meetings(self):
  for ident in ['mine','hidden']:
   commands.enqueue(ident,'regenerate',{'material_id':ident,'text':'SECRET'})
  value=overview.build(self.meetings,self.user,{'pending':[]})
  self.assertEqual(value['counts']['queued'],1)
  self.assertNotIn('hidden',json.dumps(value));self.assertNotIn('SECRET',json.dumps(value));self.assertNotIn('technical',value)
 def test_active_media_and_summary_are_visible_without_web_commands(self):
  with store._connect() as db:
   db.execute("INSERT INTO media_jobs(material_id,user_id,submission_key,chat_id,file_id,original_filename,stamp,recording_target,created_at,updated_at,state) VALUES('mine',101,'fixture',101,'file','x.wav','test','x.wav',1,1,'running')")
  value=overview.build(self.meetings,self.user,{'pending':[]});self.assertEqual(value['counts']['active'],1)
 def test_no_read_mutations(self):
  commands.enqueue('request','regenerate',{'material_id':'mine'})
  before=commands.result('request');overview.build(self.meetings,self.user,{'pending':[]});self.assertEqual(commands.result('request'),before)
 def test_general_queue_requires_command_ownership_or_admin(self):
  commands.enqueue('unowned','template_save',{'name':'SECRET'})
  self.assertEqual(overview.build(self.meetings,self.user,{'pending':[]})['counts']['queued'],0)
  self.assertEqual(overview.build(self.meetings,self.admin,{'pending':[]})['counts']['queued'],1)
 def test_only_admin_gets_sanitized_technical_data(self):
  root=Path(self.tmp.name)/'core';root.mkdir();(root/'status.json').write_text(json.dumps({'updated':time.time(),'workers':{'media_processing':{'state':'running','secret':'SECRET'}},'memory_bytes':123,'memory_limit_bytes':1024,'token':'SECRET'}))
  value=overview.build(self.meetings,self.admin,{'pending':[]})
  self.assertEqual(value['technical']['services'][0]['state'],'ready');self.assertNotIn('SECRET',json.dumps(value))
  self.assertNotIn('technical',overview.build(self.meetings,self.user,{'pending':[]}))
 def test_stale_or_missing_telemetry_never_claims_healthy(self):
  root=Path(self.tmp.name)/'core';root.mkdir();(root/'status.json').write_text(json.dumps({'updated':1,'workers':{'x':{'state':'running'}}}))
  self.assertTrue(all(x['state']=='unknown' for x in overview.technical(time.time())['services']))
 def test_error_meeting_deduplicates_command_attention(self):
  self.meetings[0].update(state='attention',error_detail='Needs review')
  pending={'pending':[{'id':'x','material_id':'mine','title':'My meeting','state':'error','detail':'Error'}]}
  self.assertEqual(overview.build(self.meetings,self.user,pending)['counts']['attention'],1)


if __name__=='__main__':unittest.main()
