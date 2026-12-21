import tempfile,unittest,time,os,sqlite3
from pathlib import Path
from unittest.mock import patch
import timing

class TimingTests(unittest.TestCase):
 def test_missing_database_does_not_create_it(self):
  with tempfile.TemporaryDirectory() as root,patch.dict(os.environ,{'REVIEW_DB_PATH':str(Path(root)/'main')}):
   self.assertEqual(timing.read_all(),{})
   self.assertFalse((Path(root)/'asr-progress.sqlite3').exists())
 def test_invalid_numeric_metadata_is_ignored(self):
  self.assertIsNone(timing.describe({}, {}, {'total':'bad','done':1}))
 def row(self):
  return {'stage':'recognition','started':100,'stage_started':110,'updated':190,'total':600,
          'done':180,'fresh_count':3,'fresh_audio':180,'fresh_seconds':36,'asr_seconds':None}
 def test_eta_is_current_stage_only_and_requires_samples(self):
  row=self.row();job={'state':'running','phase':'transcription'}
  result=timing.describe({},job,row,now=200)
  self.assertEqual((result['eta_low'],result['eta_high']),(67,110))
  self.assertEqual(result['percent'],30)
  row['fresh_count']=2
  self.assertIsNone(timing.describe({},job,row,now=200)['eta_low'])
 def test_stale_and_next_stage_do_not_show_old_estimate(self):
  row=self.row()
  self.assertIsNone(timing.describe({},{'state':'running','phase':'transcription'},row,now=500)['eta_low'])
  result=timing.describe({},{'state':'running','phase':'checking'},row,now=200)
  self.assertIsNone(result['label']);self.assertIsNone(result['eta_low'])
 def test_completed_duration_remains_without_active_label(self):
  row=self.row();row.update(stage='done',done=600,asr_seconds=120)
  result=timing.describe({},{'state':'done','phase':'finalizing'},row,now=500)
  self.assertEqual(result['asr_seconds'],120);self.assertIsNone(result['label'])
 def test_total_covers_following_stages_and_stops_at_job_finish(self):
  row=self.row()
  active=timing.describe({}, {'state':'running','phase':'checking','updated_at':250},row,now=500)
  self.assertEqual(active['total_seconds'],400)
  done=timing.describe({}, {'state':'done','phase':'finalizing','updated_at':350},row,now=900)
  self.assertEqual(done['total_seconds'],250)
 def test_protocol_duration_is_added_without_counting_idle_time(self):
  row=self.row();row['stages']={'protocol':{'started':1000,'ended':1030,'seconds':30,'state':'done'}}
  result=timing.describe({'has_protocol':True},{'state':'done','updated_at':350},row,now=2000)
  self.assertEqual(result['total_seconds'],280)
  self.assertEqual(result['stages'][-1]['seconds'],30)
 def test_diarization_does_not_inherit_recognition_eta(self):
  row=self.row();row['stage']='diarization'
  result=timing.describe({},{'state':'running','phase':'transcription'},row,now=200)
  self.assertEqual(result['label'],'Разделяем голоса');self.assertIsNone(result['eta_low'])

if __name__=='__main__':unittest.main()
