import asyncio,unittest,os,sys,subprocess,tempfile,ast,json
from pathlib import Path
from service_runtime import Worker,supervise,run_workers,telegram_worker,publish_states
class IsolationTests(unittest.IsolatedAsyncioTestCase):
 async def test_failure_does_not_cancel_sibling_and_retries(self):
  states={};ready=asyncio.Event();calls=0
  async def transport():
   nonlocal calls
   calls+=1
   if calls==1:raise ConnectionError('private exception detail')
   ready.set();await asyncio.Event().wait()
  async def media():await asyncio.Event().wait()
  a=asyncio.create_task(supervise(Worker('telegram',transport),states,retry_seconds=.01));b=asyncio.create_task(supervise(Worker('media',media),states))
  try:
   await asyncio.wait_for(ready.wait(),1);self.assertEqual(calls,2);self.assertFalse(b.done());self.assertEqual(states['media']['state'],'running')
  finally:
   a.cancel();b.cancel();await asyncio.gather(a,b,return_exceptions=True)
  self.assertEqual(states['telegram']['state'],'stopped')
 async def test_normal_return_is_not_busy_loop(self):
  states={};calls=0
  async def finished():
   nonlocal calls
   calls+=1
  task=asyncio.create_task(supervise(Worker('calendar',finished),states,retry_seconds=.05))
  try:
   await asyncio.sleep(.01);self.assertEqual(calls,1);self.assertEqual(states['calendar']['error_class'],'UnexpectedWorkerExit')
  finally:task.cancel();await asyncio.gather(task,return_exceptions=True)
 async def test_shutdown_stops_children(self):
  states={};started=asyncio.Event();stopped=asyncio.Event()
  async def child():
   try:started.set();await asyncio.Event().wait()
   finally:stopped.set()
  task=asyncio.create_task(run_workers([Worker('media',child)],states));await asyncio.wait_for(started.wait(),1);task.cancel();await asyncio.gather(task,return_exceptions=True);self.assertTrue(stopped.is_set())
 async def test_duplicate_names_rejected(self):
  async def child():pass
  with self.assertRaises(ValueError):await run_workers([Worker('x',child),Worker('x',child)],{})
 async def test_polling_restart_keeps_shared_session_and_resumes_once(self):
  class Dispatcher:
   resumed=0
   polled=0
   async def resume_received(self,bot):self.resumed+=1
   async def start_polling(self,bot,**kwargs):
    assert kwargs=={'handle_signals':False,'close_bot_session':False}
    self.polled+=1
    if self.polled==1:raise ConnectionError('private')
    ready.set();await asyncio.Event().wait()
  d=Dispatcher();ready=asyncio.Event();state={}
  task=asyncio.create_task(supervise(Worker('poll',telegram_worker(d,object())),state,retry_seconds=.01))
  try:
   await asyncio.wait_for(ready.wait(),1);self.assertEqual(d.resumed,1);self.assertEqual(d.polled,2)
  finally:task.cancel();await asyncio.gather(task,return_exceptions=True)
 async def test_shared_heap_exhaustion_is_not_retried(self):
  async def exhausted():raise MemoryError()
  with self.assertRaises(MemoryError):await supervise(Worker('memory',exhausted),{})
 async def test_status_snapshot_is_parseable_and_has_no_exception_body(self):
  with tempfile.TemporaryDirectory() as root:
   p=Path(root)/'workers.json';states={'transport':{'state':'retrying','error_class':'ConnectionError'}}
   task=asyncio.create_task(publish_states(states,str(p)))
   try:
    for _ in range(20):
     if p.exists():break
     await asyncio.sleep(.01)
    self.assertEqual(json.loads(p.read_text())['workers'],states)
   finally:task.cancel();await asyncio.gather(task,return_exceptions=True)
 async def test_private_exception_text_is_not_logged(self):
  async def failed():raise RuntimeError('secret-fixture-do-not-log')
  with self.assertLogs(level='WARNING') as logs:
   task=asyncio.create_task(supervise(Worker('test',failed),{},retry_seconds=1))
   await asyncio.sleep(.01);task.cancel();await asyncio.gather(task,return_exceptions=True)
  self.assertNotIn('secret-fixture-do-not-log',' '.join(logs.output))

class WiringTests(unittest.TestCase):
 def test_all_background_tasks_use_factories(self):
  p=Path(__file__).with_name('bot.py');tree=ast.parse(p.read_bytes())
  run=next(n for n in tree.body if isinstance(n,ast.AsyncFunctionDef) and n.name=='run')
  calls=[n for n in ast.walk(run) if isinstance(n,ast.Call)]
  launches={n.args[0].value for n in calls if isinstance(n.func,ast.Name) and n.func.id=='launch'}
  self.assertTrue({'media_processing','telegram_polling','bitrix_calendar','web_commands','protocol_delivery','runtime_status'}<=launches)
  self.assertEqual(sum(isinstance(n.func,ast.Attribute) and n.func.attr=='create_task' for n in calls),1)

@unittest.skipUnless(os.name=='posix','Linux signal integration')
class SignalTests(unittest.TestCase):
 def test_sigterm_while_transport_backoff_stops_other_workers_cleanly(self):
  import signal
  script="""import asyncio,os,signal
from service_runtime import Worker,supervise,ShutdownSignals,wait_for_workers
async def main():
 shutdown=ShutdownSignals();shutdown.install();states={}
 async def down():raise ConnectionError('private')
 async def media():
  try:await asyncio.Event().wait()
  finally:print('MEDIA_STOPPED',flush=True)
 tasks=[asyncio.create_task(supervise(Worker('transport',down),states,retry_seconds=30)),asyncio.create_task(supervise(Worker('media',media),states))]
 asyncio.get_running_loop().call_later(.1,os.kill,os.getpid(),signal.SIGTERM)
 try:await wait_for_workers(tasks,shutdown.event)
 finally:
  for t in tasks:t.cancel()
  await asyncio.gather(*tasks,return_exceptions=True);shutdown.close()
 print('CLEAN_EXIT',flush=True)
asyncio.run(main())
"""
  p=subprocess.run([sys.executable,'-c',script],capture_output=True,text=True,timeout=5)
  self.assertEqual(p.returncode,0,p.stderr);self.assertIn('MEDIA_STOPPED',p.stdout);self.assertIn('CLEAN_EXIT',p.stdout)
if __name__=='__main__':unittest.main()
