import os,tempfile,unittest
from unittest.mock import patch
import web_commands,protocol_history as h,weekly_status as w
from test_weekly_status import report,SOURCE

class History(unittest.TestCase):
 def setUp(self):
  self.folder=tempfile.TemporaryDirectory();self.env=patch.dict(os.environ,{'WEB_STATE_PATH':self.folder.name});self.env.start();web_commands.initialize()
 def tearDown(self):self.env.stop();self.folder.cleanup()
 def test_selected_next_template_does_not_change_origin(self):
  h.record('a','text',{'name':'Рабочее совещание','manual':False})
  self.assertEqual(h.origin('a','text')['name'],'Рабочее совещание')
  self.assertIsNone(h.origin('a','different text'))
 def test_manual_edit_keeps_generated_template(self):
  h.record('a','before',{'name':'Еженедельный статус','manual':False})
  h.inherit('a','before','after')
  self.assertTrue(h.origin('a','after')['manual'])
  self.assertEqual(h.origin('a','after')['name'],'Еженедельный статус')
 def test_old_unknown_versions_are_not_guessed_and_duplicates_hidden(self):
  rows=[{'id':i,'created':i,'digest':h.digest(text),'content':text} for i,text in [(4,'now'),(3,'old'),(2,'old'),(1,'first')]]
  values=h.history('a','now',rows)
  self.assertEqual([x['id'] for x in values],[3,1]);self.assertIsNone(values[0]['origin'])
 def test_other_meeting_cannot_borrow_metadata(self):
  h.record('a','same',{'name':'A'});self.assertIsNone(h.origin('b','same'))
 def test_new_generation_does_not_inherit_previous_template(self):
  h.record('a','old',{'name':'Old'});h.record('a','new',{'name':'New'})
  h.inherit('a','old','new');self.assertEqual(h.origin('a','new')['name'],'New')
 def test_each_profile_has_own_heading_and_fields(self):
  refs,_=w.sources(SOURCE)
  for name,profile in w.PROFILES.items():
   draft=w.adapt(report(),refs,profile=profile['kind']);text=w.render(draft)
   self.assertTrue(text.startswith('# '+name))
   if name!=w.NAME:self.assertNotIn('- Отчётный:',text);self.assertIn('## Темы встречи',text)
 def test_stamp_stays_bound_to_generated_document(self):
  self.assertEqual(h.origin('a',h.stamp('body',{'name':'Рабочее совещание'}))['name'],'Рабочее совещание')
if __name__=='__main__':unittest.main()
