"""Real conversion bounds and child-process cleanup on synthetic recordings."""
import asyncio
import json
import os
import shutil
import sys
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock,Mock,patch
import wave
import bot
import asr_process
from asr_process import ASRProcess,worker_environment
from media_limits import MediaLimits,MediaProcessingError
from transcription import transcribe_file

class MediaLimitTests(unittest.TestCase):
    def setUp(self):
        ffmpeg = shutil.which('ffmpeg')
        path = str(Path(ffmpeg).parent) if ffmpeg else os.defpath
        self.environment = patch.dict(os.environ, {'PATH': path}, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.directory=tempfile.TemporaryDirectory();self.addCleanup(self.directory.cleanup);self.root=Path(self.directory.name)
        self.source=self.root/'synthetic.wav'
        with wave.open(str(self.source),'wb') as audio:
            audio.setnchannels(1);audio.setsampwidth(2);audio.setframerate(16000);audio.writeframes(b'\0\0'*48000)
        self.model=Mock()
    def test_duration_limit_rejects_entire_recording_before_inference(self):
        with patch.dict(os.environ,{'MAX_MEDIA_DURATION_SECONDS':'1'}):
            with self.assertRaises(MediaProcessingError) as caught:transcribe_file(self.model,self.source)
        self.assertEqual(caught.exception.stage,'duration');self.model.recognize.assert_not_called()
    def test_available_space_bounds_conversion_and_does_not_accept_prefix(self):
        free=64*1024**2+65536+32000*3
        with patch('media_limits.shutil.disk_usage',return_value=SimpleNamespace(free=free)):
            with self.assertRaises(MediaProcessingError) as caught:transcribe_file(self.model,self.source)
        self.assertEqual(caught.exception.stage,'space');self.model.recognize.assert_not_called()
    def test_insufficient_space_refuses_before_starting_conversion(self):
        with patch('media_limits.shutil.disk_usage',return_value=SimpleNamespace(free=1)),patch('transcription.subprocess.run') as run:
            with self.assertRaises(MediaProcessingError):transcribe_file(self.model,self.source)
            run.assert_not_called()
    def test_model_child_environment_excludes_service_secrets(self):
        with patch.dict(os.environ,{'BOT_TOKEN':'synthetic-private','OPENAI_API_KEY':'synthetic-private',
                                   'NEXTCLOUD_PASSWORD':'synthetic-private','ASR_CPU_THREADS':'1'}):
            env=worker_environment()
        self.assertNotIn('BOT_TOKEN',env);self.assertNotIn('OPENAI_API_KEY',env)
        self.assertNotIn('NEXTCLOUD_PASSWORD',env);self.assertEqual(env['ASR_CPU_THREADS'],'1')
    def test_invalid_limits_fail_before_conversion(self):
        for name in ['MAX_MEDIA_DURATION_SECONDS','ASR_TIMEOUT_SECONDS','MEDIA_TMP_RESERVE_MIB']:
            with patch.dict(os.environ,{name:'0'}),self.assertRaises(ValueError):MediaLimits.from_env()

@unittest.skipUnless(os.name=='posix','Production process-group checks require Linux')
class ASRGroupTests(unittest.TestCase):
    def setUp(self):
        self.environment=patch.dict(os.environ,{'ASR_TIMEOUT_SECONDS':'1'});self.environment.start();self.addCleanup(self.environment.stop)
        self.directory=tempfile.TemporaryDirectory();self.addCleanup(self.directory.cleanup);self.root=Path(self.directory.name)
        self.source=self.root/'fixture.json';self.pids=self.root/'pids.json'
        self.source.write_text(json.dumps({'pids':str(self.pids)}))
        (self.root/'asr_worker.py').write_text('''import json,os,subprocess,sys,time
from pathlib import Path
data=json.loads(Path(sys.argv[1]).read_text())
child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'])
Path(os.environ['TMPDIR'],'orphan.wav').write_bytes(b'synthetic decoded audio')
Path(data['pids']).write_text(json.dumps({'worker':os.getpid(),'child':child.pid,'tmp':os.environ['TMPDIR']}))
time.sleep(30)
''')
        self.file=patch.object(asr_process,'__file__',str(self.root/'controller.py'));self.file.start();self.addCleanup(self.file.stop)
    def assert_stopped(self):
        data=json.loads(self.pids.read_text());self.assertFalse(Path(data['tmp']).exists())
        for key in ['worker','child']:
            stat=Path('/proc')/str(data[key])/'stat'
            until=time.monotonic()+3
            while stat.exists() and stat.read_text().split()[2]!='Z' and time.monotonic()<until:time.sleep(.05)
            self.assertTrue(not stat.exists() or stat.read_text().split()[2]=='Z')
    def test_timeout_stops_asr_grandchild_and_removes_decoded_audio(self):
        worker=ASRProcess()
        with self.assertRaises(MediaProcessingError) as caught:worker._transcribe_single(self.source)
        self.assertEqual(caught.exception.stage,'processing_timeout');self.assert_stopped()
    def test_memory_guard_stops_and_reaps_worker_group(self):
        worker=ASRProcess()
        with patch('asr_resources.memory_ceiling_reached',side_effect=lambda rss:self.pids.exists()):
            with self.assertRaises(MediaProcessingError) as caught:worker._transcribe_single(self.source)
        self.assertEqual(caught.exception.stage,'memory')
        self.assert_stopped()
        self.assertIsNone(worker.process)

    def test_close_during_processing_stops_whole_group_and_frees_temp_space(self):
        from concurrent.futures import ThreadPoolExecutor
        worker=ASRProcess()
        with ThreadPoolExecutor(max_workers=1) as pool:
            result=pool.submit(worker._transcribe_single,self.source)
            until=time.monotonic()+3
            while not self.pids.exists() and time.monotonic()<until:time.sleep(.02)
            self.assertTrue(self.pids.exists());worker.close()
            with self.assertRaises(MediaProcessingError):result.result(timeout=5)
        self.assert_stopped()

class ProbeCleanupTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(os.name=='posix','Real probe cleanup requires Linux')
    async def test_real_hung_probe_is_gone_after_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);pids=root/'pid'
            executable=root/'ffprobe'
            executable.write_text('#!'+sys.executable+'\nimport os,time\nfrom pathlib import Path\nPath('+repr(str(pids))+').write_text(str(os.getpid()))\ntime.sleep(30)\n')
            executable.chmod(0o700)
            with patch.dict(os.environ,{'PATH':str(root)+os.pathsep+os.defpath,'MEDIA_PROBE_TIMEOUT_SECONDS':'1'}):
                self.assertIsNone(await bot.probe_duration(root/'synthetic.wav'))
            self.assertTrue(pids.exists())
            with self.assertRaises(ProcessLookupError):os.kill(int(pids.read_text()),0)
    async def test_timeout_kills_and_reaps_probe(self):
        process=SimpleNamespace(returncode=None,communicate=AsyncMock(side_effect=asyncio.TimeoutError),
                                kill=Mock(),wait=AsyncMock())
        with patch('bot.asyncio.create_subprocess_exec',new=AsyncMock(return_value=process)):
            self.assertIsNone(await bot.probe_duration(Path('synthetic.wav')))
        process.kill.assert_called_once();process.wait.assert_awaited_once()
    async def test_cancel_kills_probe_before_propagating_cancellation(self):
        process=SimpleNamespace(returncode=None,communicate=AsyncMock(side_effect=asyncio.CancelledError),
                                kill=Mock(),wait=AsyncMock())
        with patch('bot.asyncio.create_subprocess_exec',new=AsyncMock(return_value=process)):
            with self.assertRaises(asyncio.CancelledError):await bot.probe_duration(Path('synthetic.wav'))
        process.kill.assert_called_once();process.wait.assert_awaited_once()
