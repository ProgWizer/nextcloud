import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
import wave
from cryptography.fernet import Fernet
import asr_checkpoint
from bounded_asr import transcribe, chunk_ranges
from media_limits import MediaLimits, MediaProcessingError
from transcription import Segment, TranscriptionInfo, TranscriptionSettings


class FakeController:
    def __init__(self):
        self.closed = False
        self.settings = TranscriptionSettings.from_env()
        self.limits = MediaLimits.from_env()
        self.calls = []
        self.failure = None

    def convert(self, source, wav, seconds):
        shutil.copyfile(source, wav)

    def _transcribe_single(self, source, *, labels=None, timeout=None):
        with wave.open(str(source), 'rb') as audio:
            seconds = audio.getnframes()/audio.getframerate()
        self.calls.append((seconds, labels is not None))
        if self.failure:
            self.failure(self)
        if labels is not None:
            return [Segment(**item) for item in labels], TranscriptionInfo(seconds)
        return [Segment(0, seconds, 'synthetic-only')], TranscriptionInfo(seconds)


class BoundedASRTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        key = self.root/'key'
        key.write_bytes(Fernet.generate_key())
        key.chmod(0o600)
        env = patch.dict(os.environ, {'REVIEW_DB_PATH':str(self.root/'main.sqlite3'),
                                      'IDENTITY_KEY_FILE':str(key), 'ASR_CHUNK_SECONDS':'60'})
        env.start()
        self.addCleanup(env.stop)
        self.source = self.root/'source.wav'
        with wave.open(str(self.source),'wb') as audio:
            audio.setnchannels(1);audio.setsampwidth(2);audio.setframerate(16000)
            audio.writeframes(b'\0\0'*16000*125)

    def test_exact_coverage_bounded_calls_and_absolute_timestamps(self):
        with wave.open(str(self.source),'rb') as audio:
            ranges = list(chunk_ranges(audio,60))
            self.assertEqual(ranges[0][0],0)
            self.assertEqual(ranges[-1][1],audio.getnframes())
            self.assertTrue(all(b==c for (a,b),(c,d) in zip(ranges,ranges[1:])))
            self.assertTrue(all(0<b-a<=60*16000 for a,b in ranges))
        worker = FakeController()
        result, info = transcribe(worker,self.source)
        self.assertTrue(all(s<=60 for s,_ in worker.calls))
        self.assertEqual(info.duration,125)
        self.assertEqual(result[0].start,0)
        self.assertEqual(result[-1].end,125)
        self.assertTrue(all(a.end==b.start for a,b in zip(result,result[1:])))

    def test_resume_reuses_only_completed_chunks_and_scopes_recording(self):
        worker = FakeController()
        def fail_second(controller):
            if len(controller.calls)==2:
                raise MediaProcessingError('transcription')
        worker.failure = fail_second
        with asr_checkpoint.scope(101,'fixture-a'):
            with self.assertRaises(MediaProcessingError):
                transcribe(worker,self.source)
            worker.failure = None
            before = len(worker.calls)
            result,_ = transcribe(worker,self.source)
            self.assertEqual(len(worker.calls)-before,len(result)-1)
            before = len(worker.calls)
            transcribe(worker,self.source)
            self.assertEqual(len(worker.calls),before)
        with asr_checkpoint.scope(101,'fixture-b'):
            transcribe(worker,self.source)
            self.assertGreater(len(worker.calls),before)

    def test_memory_splits_only_problematic_fragment(self):
        worker = FakeController()
        def fail_big_second(controller):
            seconds,_=controller.calls[-1]
            if len(controller.calls)>1 and seconds>35:
                raise MediaProcessingError('memory')
        worker.failure=fail_big_second
        with asr_checkpoint.scope(101,'fixture-a'):
            result,info=transcribe(worker,self.source)
            self.assertEqual(info.duration,125)
            self.assertEqual(result[-1].end,125)
            before=len(worker.calls)
            transcribe(worker,self.source)
            self.assertEqual(len(worker.calls),before)

    def test_diarization_failure_keeps_all_text_with_explicit_warning(self):
        worker=FakeController()
        def failure(controller):
            if controller.calls[-1][1]:
                raise MediaProcessingError('memory')
        worker.failure=failure
        result,info=transcribe(worker,self.source,diarize=True)
        self.assertEqual(result[-1].end,125)
        self.assertIn('предел памяти',info.warning)
        self.assertTrue(all(s.speaker=='Спикер не определён' for s in result))

    def test_memory_split_stops_at_minimum_size(self):
        worker=FakeController()
        worker.failure=lambda _: (_ for _ in ()).throw(MediaProcessingError('memory'))
        with self.assertRaises(MediaProcessingError):
            transcribe(worker,self.source)
        self.assertLessEqual(len(worker.calls),4)

    def test_public_timing_has_totals_and_resets_fresh_rate_on_cached_retry(self):
        worker=FakeController()
        with asr_checkpoint.scope(101,'fixture-a'):
            transcribe(worker,self.source)
            with asr_checkpoint.connect() as db:
                row=db.execute('SELECT stage,total,done,fresh_count,asr_seconds FROM timing WHERE material=?',('fixture-a',)).fetchone()
            self.assertEqual(row[:3],('done',125,125))
            self.assertGreaterEqual(row[3],3)
            self.assertGreaterEqual(row[4],0)
            transcribe(worker,self.source)
            with asr_checkpoint.connect() as db:
                self.assertEqual(db.execute('SELECT fresh_count FROM timing WHERE material=?',('fixture-a',)).fetchone()[0],0)

    def test_closed_controller_does_not_start_inference(self):
        worker=FakeController();worker.closed=True
        with self.assertRaises(MediaProcessingError):
            transcribe(worker,self.source)
        self.assertEqual(worker.calls,[])


if __name__=='__main__':
    unittest.main()
