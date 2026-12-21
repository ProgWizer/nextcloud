import os,tempfile,unittest,time
from pathlib import Path
from unittest.mock import patch
import stage_metrics as metrics
class StageMetricTests(unittest.TestCase):
 def test_durations_are_scoped_and_failure_is_recorded(self):
  with tempfile.TemporaryDirectory() as root,patch.dict(os.environ,{'REVIEW_DB_PATH':str(Path(root)/'main')}):
   with metrics.measure(101,'m','checking'):pass
   with self.assertRaises(ValueError):
    with metrics.measure(102,'m','checking'):raise ValueError('fixture')
   with metrics.connect() as db:
    rows=db.execute('SELECT user,state,seconds FROM stage_metrics ORDER BY user').fetchall()
   self.assertEqual([r[1] for r in rows],['done','error'])
   self.assertTrue(all(r[2]>=0 for r in rows))
   metrics.reset(101,'m')
   with metrics.connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM stage_metrics').fetchone()[0],1)
 def test_timing_storage_failure_does_not_stop_processing(self):
  with patch.object(metrics,'connect',side_effect=OSError('synthetic')):
   with metrics.measure(101,'m','checking'):
    self.assertTrue(True)
if __name__=='__main__':unittest.main()
