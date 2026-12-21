import json,tempfile,unittest
from pathlib import Path
from service_status_export import export

class StatusExportTests(unittest.TestCase):
 def test_atomic_export_omits_errors_user_data_and_unknown_names(self):
  with tempfile.TemporaryDirectory() as root:
   export({'media_processing':{'state':'running','error_class':'SECRET'},'PRIVATE_USER':{'state':'running'}},root)
   data=(Path(root)/'status.json').read_text();self.assertNotIn('SECRET',data);self.assertNotIn('PRIVATE_USER',data)
   self.assertEqual(json.loads(data)['workers'],{'media_processing':{'state':'running'}})
   self.assertFalse((Path(root)/'status.tmp').exists())

if __name__=='__main__':unittest.main()
