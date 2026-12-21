import tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace
from telemost_audio import recover
from telemost_bridge import RECORDING,read_json
from telemost_browser import participant_count

class EmptyRecoveryTests(unittest.TestCase):
    def test_recovery_keeps_file_but_never_requeues_empty_call(self):
        with tempfile.TemporaryDirectory() as folder:
            run=Path(folder);(run/RECORDING).write_bytes(b'preserved recording');(run/'empty-meeting').touch()
            with patch('telemost_audio.stop_orphan'),patch('telemost_audio.duration',return_value=3):
                result=recover(run,1024,reason='interrupted')
            self.assertEqual(result['phase'],'failed')
            self.assertEqual(result['reason'],'empty_meeting')
            self.assertTrue((run/RECORDING).exists())
            self.assertEqual(read_json(run/'status.json')['phase'],'failed')
    def test_counter_reads_text_or_accessible_label_without_guessing(self):
        for text,label,expected in [('1','Участники',1),('Участники (3)','Участники (3)',3),('','Участники: 4',4),('2','Участники 3',None),('','Участники',None)]:
            control=SimpleNamespace(inner_text=lambda **kw:text,get_attribute=lambda *a,**kw:label)
            with patch('telemost_browser.button',return_value=control):
                self.assertEqual(participant_count(None),expected)
if __name__=='__main__':unittest.main()
