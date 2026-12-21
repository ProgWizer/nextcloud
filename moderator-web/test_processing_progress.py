import asyncio,json,os,sqlite3,tempfile,time,unittest
from pathlib import Path
from contextlib import asynccontextmanager
from unittest.mock import patch,AsyncMock
import aiohttp
import web_commands as c
import web_workflow as wf
import web_action_errors as errors
import processing,activity

@asynccontextmanager
async def lock(_):yield

class ProgressTests(unittest.IsolatedAsyncioTestCase):
 async def asyncSetUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
  env=patch.dict(os.environ,{'WEB_STATE_PATH':self.tmp.name,'WEB_ADMIN_UID':'test'});env.start();self.addCleanup(env.stop);c.initialize()
  self.path=Path(self.tmp.name)/'materials.sqlite3'
  def connect():
   db=sqlite3.connect(self.path);db.row_factory=sqlite3.Row;return db
  self.connect=connect
  with connect() as db:
   db.executescript("CREATE TABLE materials(id TEXT,kind TEXT,status TEXT,checked_text TEXT,protocol_text TEXT,generation_state TEXT,updated_at INTEGER);CREATE TABLE media_jobs(material_id TEXT,state TEXT);INSERT INTO materials VALUES('m','meeting','passed','CHECKED','OLD','done',1);")
  patcher=patch.object(wf.store,'_connect',side_effect=connect);patcher.start();self.addCleanup(patcher.stop)
  import protocol_storage
  patcher=patch.object(protocol_storage,'material_lock',lock);patcher.start();self.addCleanup(patcher.stop)
  self.snapshot={'text':'OLD','version':wf.digest('OLD'),'_etag':'old','_path':'/test'}
 def item(self):
  with self.connect() as db:return dict(db.execute('SELECT * FROM materials').fetchone())
 def meeting(self):return {'id':'m','title':'Meeting','has_protocol':True,'generation_state':self.item()['generation_state'],'state':'ready'}
 async def test_proxy_failure_preserves_protocol_and_explains_retry(self):
  import web_templates
  c.enqueue('a','regenerate',{'material_id':'m','version':wf.digest('OLD')});c.claim()
  cause=aiohttp.ClientHttpProxyError(None,(),status=407,message='SECRET CREDENTIALS')
  with patch.object(wf,'snapshot',AsyncMock(return_value=self.snapshot)),patch.object(web_templates,'generate',AsyncMock(side_effect=cause)):
   with self.assertRaises(errors.SummaryPreparationError) as raised:await wf.regenerate(self.item(),{'version':wf.digest('OLD')},'a')
  msg=errors.message('regenerate',raised.exception);self.assertIn('Прокси отклонил',msg);self.assertNotIn('SECRET',msg)
  self.assertEqual(self.item()['protocol_text'],'OLD');self.assertEqual(self.item()['generation_state'],'done')
  c.finish('a','error',{'error':msg});m=processing.attach([self.meeting()])[0];self.assertTrue(m['processing']['retry']);self.assertFalse(m['processing']['active'])
 async def test_only_confirmed_save_replaces_protocol(self):
  import web_templates,openai_pipeline,protocol_history
  remote={};original=wf.save
  async def request(method,path,**kwargs):
   if method=='PUT':
    self.assertEqual(self.item()['generation_state'],'generating');self.assertEqual(self.item()['protocol_text'],'OLD');remote['text']=kwargs['data'];return 204,b''
   return 200,remote['text']
  c.enqueue('a','regenerate',{'material_id':'m'});c.claim()
  with patch.object(wf,'snapshot',AsyncMock(return_value=self.snapshot)),patch.object(web_templates,'generate',AsyncMock(return_value=({},{}))),patch.object(openai_pipeline,'render_recording_summary',return_value='NEW'),patch.object(wf.nc,'_request',side_effect=request),patch.object(protocol_history,'inherit'):
   await wf.regenerate(self.item(),{'version':wf.digest('OLD')},'a')
  self.assertEqual(self.item()['protocol_text'],'NEW');self.assertEqual(self.item()['generation_state'],'done')
  with c.connect() as db:self.assertIn('OLD',[r[0] for r in db.execute('SELECT content FROM versions')])
 async def test_failed_save_does_not_replace_database_protocol(self):
  import web_templates,openai_pipeline
  c.enqueue('a','regenerate',{'material_id':'m'});c.claim()
  with patch.object(wf,'snapshot',AsyncMock(return_value=self.snapshot)),patch.object(web_templates,'generate',AsyncMock(return_value=({},{}))),patch.object(openai_pipeline,'render_recording_summary',return_value='NEW'),patch.object(wf.nc,'_request',AsyncMock(side_effect=aiohttp.ClientConnectionError())):
   with self.assertRaises(aiohttp.ClientConnectionError):await wf.regenerate(self.item(),{'version':wf.digest('OLD')},'a')
  self.assertEqual(self.item()['protocol_text'],'OLD');self.assertEqual(self.item()['generation_state'],'done')
  c.finish('a','error',{'error':'Check save'});self.assertFalse(processing.attach([self.meeting()])[0]['processing']['retry'])
 async def test_duplicate_click_reuses_queued_and_running_command(self):
  value={'material_id':'m','version':'v'}
  self.assertEqual(c.enqueue('a','regenerate',value),'a');self.assertEqual(c.enqueue('b','regenerate',value),'a');c.claim();self.assertEqual(c.enqueue('c','regenerate',value),'a')
  with self.assertRaises(ValueError):c.enqueue('d','regenerate',dict(value,version='other'))
  c.finish('a','error',{'error':'failed'});self.assertEqual(c.enqueue('e','regenerate',value),'e')
 async def test_progress_visible_in_activity_without_duplicate(self):
  c.enqueue('a','regenerate',{'material_id':'m'});c.claim();c.progress('a','saving')
  meetings=processing.attach([self.meeting()]);self.assertEqual(meetings[0]['processing']['label'],'Сохраняем новый протокол')
  result=activity.data(meetings,{});self.assertEqual(result['pending_total'],1);self.assertIn('Сохраняем',result['pending'][0]['detail'])
 async def test_calendar_processing_appears_without_web_command(self):
  m=self.meeting();m.update(state='processing',stage='Проверяем текст',created_at=1)
  result=activity.data(processing.attach([m]),{});self.assertEqual(result['pending_total'],1);self.assertEqual(result['pending'][0]['label'],'Проверяем текст')
 async def test_new_success_clears_previous_failure(self):
  c.enqueue('a','regenerate',{'material_id':'m'});c.finish('a','error',{'error':'Failed'});c.enqueue('b','regenerate',{'material_id':'m'});c.finish('b','done',{})
  self.assertIsNone(processing.attach([self.meeting()])[0]['processing'])

 async def test_completed_audio_is_not_shown_as_incomplete_minutes(self):
  m=self.meeting();m.update(state='processing',stage='Распознаём речь',created_at=1,timing={'label':'Разделяем голоса','audio_done':5117.2,'audio_total':5117.2,'asr_seconds':1118})
  result=activity.data(processing.attach([m]),{})
  self.assertEqual(result['pending'][0]['label'],'Разделяем голоса')
  self.assertIn('18 мин 38 сек',result['pending'][0]['detail'])
  self.assertNotIn('из 86',result['pending'][0]['detail'])

if __name__=='__main__':unittest.main()
