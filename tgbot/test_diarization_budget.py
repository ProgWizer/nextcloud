import math,os,unittest
from unittest.mock import patch
from speaker_diarization import processing_budget,cpu_threads
from asr_process import worker_environment
from test_bounded_asr import BoundedASRTests,FakeController
from bounded_asr import transcribe

class BudgetTests(unittest.TestCase):
 def test_long_recording_is_not_cut_off_at_thirty_minutes(self):
  self.assertEqual(processing_budget(5117.25925),6517)
  self.assertEqual(processing_budget(14400),7200)
  self.assertEqual(processing_budget(5),300)
  self.assertEqual(processing_budget(5117,900),900)
  for n in [0,-1,float('inf'),float('nan')]:
   with self.assertRaises(ValueError):processing_budget(n)
 def test_threads_are_bounded_and_only_public_setting_is_forwarded(self):
  with patch.dict(os.environ,{'DIARIZATION_CPU_THREADS':'2','NOT_A_WORKER_SETTING':'secret'}):
   self.assertEqual(cpu_threads(),2)
   self.assertEqual(worker_environment()['DIARIZATION_CPU_THREADS'],'2')
   self.assertNotIn('NOT_A_WORKER_SETTING',worker_environment())
  for n in ['0','3','500']:
   with patch.dict(os.environ,{'DIARIZATION_CPU_THREADS':n}):
    with self.assertRaises(ValueError):cpu_threads()

class IndependentClockTests(BoundedASRTests):
 def test_diarization_has_separate_clock_after_slow_asr(self):
  worker=FakeController();clock=[0.0];timeouts=[];original=worker._transcribe_single
  def infer(source,*,labels=None,timeout=None):
   if labels is None:clock[0]+=2305
   else:timeouts.append(timeout)
   return original(source,labels=labels,timeout=timeout)
  worker._transcribe_single=infer
  with patch('bounded_asr.time.monotonic',side_effect=lambda:clock[0]):
   result,info=transcribe(worker,self.source,diarize=True)
  self.assertEqual(timeouts,[300])
  self.assertEqual(result[-1].end,125)
  self.assertFalse(info.warning)

 def test_timeout_remains_a_visible_failure_and_keeps_transcript(self):
  from media_limits import MediaProcessingError
  worker=FakeController()
  def fail(controller):
   if controller.calls[-1][1]:raise MediaProcessingError('processing_timeout')
  worker.failure=fail
  segments,info=transcribe(worker,self.source,diarize=True)
  self.assertIn('превышено время',info.warning)
  self.assertTrue(all(s.speaker=='Спикер не определён' for s in segments))
  self.assertEqual(segments[-1].end,125)
  self.assertTrue(all(s.text=='synthetic-only' for s in segments))

if __name__=='__main__':unittest.main()
