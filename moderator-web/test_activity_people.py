import json,os,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import activity,status_overview as overview,web_commands as c,workflow_store as store

class ActivityPeopleTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
  env=patch.dict(os.environ,{'REVIEW_DB_PATH':str(Path(self.tmp.name)/'db.sqlite3'),'WEB_STATE_PATH':self.tmp.name},clear=True);env.start();self.addCleanup(env.stop)
  store.initialize();c.initialize()
  self.user={'id':'u','token_hash':'test-only','groups_json':'["clerk-editor"]'};self.admin={'id':'admin','groups_json':'["clerk-admin"]'}
  with c.connect() as db:db.execute("INSERT INTO web_users(id,issuer,subject,name,groups_json,checked) VALUES('u','issuer','subject','Алиса','[]',1)")
  self.meetings=[{'id':'mine','title':'Visible','state':'ready','created_at':1}]
 def command(self,key='c',mid='mine',owner=True):
  c.enqueue(key,'save',{'material_id':mid,'actor':'Fake Author','text':'SECRET'},self.user if owner else None);c.finish(key,'done',{'message':'saved'})
 def test_actor_is_verified_owner_not_payload(self):
  self.command();data=activity.data(self.meetings,{},self.user)
  self.assertEqual(data['items'][0]['actor'],{'name':'Алиса','kind':'user'})
  self.assertNotIn('Fake Author',json.dumps(data));self.assertNotIn('SECRET',json.dumps(data))
  self.assertEqual(activity.data(self.meetings,{'q':'алиса'},self.user)['total'],1)
 def test_legacy_actor_not_guessed(self):
  self.command(owner=False);self.assertEqual(activity.data(self.meetings,{})['items'][0]['actor']['kind'],'unknown')
 def test_hidden_meeting_actor_not_returned_even_when_search_matches(self):
  self.command(mid='hidden');self.assertEqual(activity.data(self.meetings,{'q':'алиса'},self.user)['total'],0)
 def test_system_activity_explicitly_labeled(self):
  self.meetings[0]['processing']={'active':True,'label':'Проверяем текст'}
  self.assertEqual(activity.data(self.meetings,{})['items'][0]['actor']['kind'],'system')
 def test_every_attention_item_reachable_across_pages(self):
  meetings=[{'id':'m'+str(i),'title':'Meeting '+str(i),'state':'attention','created_at':i} for i in range(23)]
  ids=[]
  for page in range(1,9):
   value=overview.build(meetings,None,{'pending':[]},{'attention_page':str(page)})
   self.assertEqual(value['counts']['attention'],23);self.assertEqual(value['pagination']['attention']['pages'],8)
   self.assertLessEqual(len(value['attention']),3);ids.extend(x['material_id'] for x in value['attention'])
  self.assertEqual(len(ids),23);self.assertEqual(len(set(ids)),23)
  self.assertEqual(overview.build(meetings,None,{'pending':[]},{'attention_page':'999'})['pagination']['attention']['page'],8)
 def test_pending_errors_not_cut_off_at_twenty_for_overview(self):
  for i in range(23):
   c.enqueue(str(i),'create_project',{'title':'Project '+str(i)},self.user);c.finish(str(i),'error',{'error':'Failure'})
  value=activity.data([],{},self.admin,include_pending=True)
  self.assertEqual(len(value['pending']),20)
  pending=value.pop('_pending_all');self.assertEqual(len(pending),23)
  self.assertEqual(overview.build([],self.admin,dict(value,pending=pending),{'attention_page':'8'})['counts']['attention'],23)
 def test_access_changes_only_visible_to_admin(self):
  with c.connect() as db:db.execute("INSERT INTO web_access_audit(created,actor,target,kind,value) VALUES(1,'u','u','grant',?)",(json.dumps({'scope':'material','target':'mine','level':'edit'}),))
  self.assertEqual(activity.data(self.meetings,{},self.user)['total'],0)
  row=activity.data(self.meetings,{},self.admin)['items'][0];self.assertEqual(row['actor']['name'],'Алиса');self.assertIn('Редактирование',row['detail'])
 def test_invalid_page_is_explicit_error(self):
  from aiohttp.web import HTTPBadRequest
  with self.assertRaises(HTTPBadRequest):overview.build([],None,{'pending':[]},{'queued_page':'invalid'})

if __name__=='__main__':unittest.main()
