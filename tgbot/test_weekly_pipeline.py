"""Run against the patched production baseline in the candidate image."""
import asyncio,os,unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock,patch
import web_templates as styles
import openai_pipeline as api
import web_tasks,weekly_status
from test_weekly_status import report,SOURCE

class Integration(unittest.TestCase):
 def setUp(self):
  import tempfile,web_commands
  self.folder=tempfile.TemporaryDirectory();self.env=patch.dict(os.environ,{'WEB_STATE_PATH':self.folder.name});self.env.start();web_commands.initialize()
 def tearDown(self):self.env.stop();self.folder.cleanup()
 def test_selected_format_routes_and_resets_context_after_error(self):
  async def call(*args,**kwargs):
   self.assertEqual(styles.active_format.get(),'weekly_status')
   raise RuntimeError('fixture')
  backend=SimpleNamespace(create_meeting_draft=call)
  with patch.object(styles,'selected',return_value=weekly_status.NAME),patch.object(styles,'read',new=AsyncMock(return_value={'text':'style'})),patch('web_workflow.participant_ids',return_value=[]):
   with self.assertRaises(RuntimeError):asyncio.run(styles.generate(backend,{'id':'x','checked_text':SOURCE,'created_at':1}))
  self.assertEqual(styles.active_format.get(),'');self.assertEqual(styles.active_prompt.get(),'')
  self.assertEqual(styles.active_participants.get(),())
 def test_roster_is_context_only_and_does_not_add_mentioned_people(self):
  async def call(*args,**kwargs):
   self.assertEqual(styles.active_participants.get(),('Павел Максименко','Вадим Куликов'))
   return {},{}
  with patch.object(styles,'selected',return_value=weekly_status.NAME),patch.object(styles,'read',new=AsyncMock(return_value={'text':'style'})),patch('web_workflow.participant_ids',return_value=['1','2']),patch('web_workflow.names',new=AsyncMock(return_value={'1':'Павел Максименко','2':'Вадим Куликов'})):
   asyncio.run(styles.generate(SimpleNamespace(create_meeting_draft=call),{'id':'x','checked_text':SOURCE,'created_at':1}))
  self.assertEqual(styles.active_participants.get(),())
 def test_pipeline_uses_weekly_only_when_selected(self):
  token=styles.active_format.set('weekly_status')
  try:
   with patch.dict(os.environ,{'OPENAI_API_KEY':'fixture'}),patch.object(weekly_status,'generate',new=AsyncMock(return_value=({'weekly':True},{}))) as generate:
    result=asyncio.run(api.create_meeting_draft(SOURCE,recorded_at=1))
    self.assertTrue(result[0]['weekly']);generate.assert_awaited_once()
  finally:styles.active_format.reset(token)
 def test_render_and_task_extraction_preserve_deadline_exclude_plans(self):
  refs,_=weekly_status.sources(SOURCE);value=report();value['tasks'][0]['due_date']='2026-12-03'
  draft=weekly_status.adapt(value,refs)
  text=api.render_recording_summary(draft)
  self.assertEqual(text,api.render_draft_markdown(draft,{}))
  blocks=web_tasks.task_blocks(text)
  self.assertEqual(len(blocks),1);self.assertNotIn('Согласовать макеты',blocks[0])
  self.assertEqual(web_tasks.source_deadline(blocks[0]),'2026-12-03')
 def test_old_task_heading_still_supported(self):
  self.assertEqual(len(web_tasks.task_blocks('## Задачи встречи\n### Старое поручение\nОписание\n')),1)
if __name__=='__main__':unittest.main()
