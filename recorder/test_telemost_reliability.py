"""Real segment recovery and optional six-Chrome audio isolation, no meetings."""
import math
import os
from pathlib import Path
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
import threading

from telemost_audio import AudioBackup, AudioCapture, duration, recover
from telemost_bridge import RECORDING, read_json
from telemost_browser import CallMonitor, record_in_context


class CallMonitorTests(unittest.TestCase):
    def test_recording_is_not_gated_on_another_participant_or_native_record_button(self):
        monitor = CallMonitor()
        self.assertIsNone(monitor.observe(True,1,0))
        self.assertIsNone(monitor.observe(True,1,299))
        self.assertEqual(monitor.observe(True,1,300),'empty_meeting')
        self.assertFalse(monitor.seen_others)

    def test_late_arrival_clears_initial_empty_timer(self):
        monitor=CallMonitor()
        monitor.observe(True,1,0)
        self.assertIsNone(monitor.observe(True,2,590))
        self.assertIsNone(monitor.observe(True,2,8000))
        self.assertTrue(monitor.seen_others)

    def test_unknown_count_is_not_proof_of_empty_call(self):
        monitor=CallMonitor()
        monitor.observe(True,1,0)
        self.assertIsNone(monitor.observe(True,None,599))
        self.assertIsNone(monitor.observe(True,1,600))
        self.assertEqual(monitor.observe(True,1,1200),'empty_meeting')

    def test_return_during_departure_grace_keeps_recording(self):
        monitor=CallMonitor();monitor.observe(True,2,0)
        monitor.observe(True,1,1)
        self.assertIsNone(monitor.observe(True,2,59))
        self.assertIsNone(monitor.observe(True,1,60))
        self.assertEqual(monitor.observe(True,1,120),'participants_left')

    def test_brief_disconnect_recovers_without_ending_recording(self):
        monitor=CallMonitor()
        self.assertIsNone(monitor.observe(True,2,0))
        self.assertIsNone(monitor.observe(False,None,2))
        self.assertIsNone(monitor.observe(False,None,44))
        self.assertIsNone(monitor.observe(True,2,46))
        self.assertTrue(monitor.had_gap)

    def test_sustained_loss_finishes_as_partial(self):
        monitor=CallMonitor()
        self.assertIsNone(monitor.observe(False,None,0))
        self.assertEqual(monitor.observe(False,None,45),"connection_lost")

    def test_explicit_end_stops_without_marking_a_network_gap(self):
        monitor = CallMonitor()
        monitor.observe(True, 2, 0)
        self.assertEqual(monitor.observe(False, None, 1, ended=True), "meeting_ended")
        self.assertFalse(monitor.had_gap)

    def test_end_requires_observed_other_participant_and_stable_emptiness(self):
        monitor=CallMonitor()
        monitor.observe(True,2,0)
        self.assertIsNone(monitor.observe(True,1,1))
        self.assertIsNone(monitor.observe(True,1,60))
        self.assertEqual(monitor.observe(True,1,61),"participants_left")


@unittest.skipUnless(sys.platform == "linux" and shutil.which("ffmpeg"), "Linux FFmpeg process check")
class SegmentRecoveryTests(unittest.TestCase):
    def test_encoder_killed_mid_segment_preserves_audio_and_labels_partial(self):
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder) / uuid.uuid4().hex
            chunks = run / "chunks"
            chunks.mkdir(parents=True)
            process = subprocess.Popen(["ffmpeg", "-nostdin", "-v", "error", "-re", "-f", "lavfi", "-i",
                "sine=frequency=440:sample_rate=48000", "-c:a", "libopus", "-f", "segment",
                "-segment_time", "1", "-reset_timestamps", "1", "-segment_format", "matroska",
                str(chunks / "chunk-%06d.mka")], stdin=subprocess.DEVNULL, start_new_session=True)
            try:
                until = time.monotonic() + 12
                while len(list(chunks.glob("*.mka"))) < 4 and time.monotonic() < until:
                    time.sleep(.1)
                self.assertGreaterEqual(len(list(chunks.glob("*.mka"))), 4)
            finally:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
            result = recover(run, 5*1024*1024)
            self.assertTrue(result["partial"])
            self.assertEqual(result["reason"], "interrupted")
            self.assertGreater(duration(run / RECORDING), 1.8)
            self.assertGreaterEqual(len(list(chunks.glob("*.mka"))), 4)
            self.assertEqual(result["size"], (run / RECORDING).stat().st_size)

    def test_recovery_does_not_read_symlinked_audio(self):
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder) / uuid.uuid4().hex
            chunks = run / "chunks"
            chunks.mkdir(parents=True)
            (chunks / "chunk-000000.mka").symlink_to("/etc/passwd")
            self.assertIsNone(recover(run, 1024*1024))


@unittest.skipUnless(os.getenv("TELEMOST_AUDIO_ACCEPTANCE") == "1", "Dedicated PulseAudio/Chrome isolation check")
class ParallelChromeAudioTests(unittest.TestCase):
    def test_local_capture_starts_and_stops_without_any_provider_recording_controls(self):
        from playwright.sync_api import sync_playwright
        from telemost_audio import isolated_display
        from telemost_browser import launch_screen_browser
        html = """<!doctype html><meta charset="utf-8"><style>html,body{height:100%;margin:0}</style>
          <input aria-label="Имя"><button>Включить микрофон</button>
          <button>Включить камеру</button>
          <button onclick="document.body.innerHTML='<button>Выйти из встречи</button><button aria-label=Участники>2</button>';
          document.body.style.background='linear-gradient(90deg, red 50%, blue 50%)';
          window.ac=new AudioContext();let o=ac.createOscillator();o.frequency.value=740;
          o.connect(ac.destination);o.start();">Подключиться</button>"""
        with tempfile.TemporaryDirectory() as folder, isolated_display() as display, sync_playwright() as pw:
            run=Path(folder)/uuid.uuid4().hex;run.mkdir()
            with AudioCapture(run,10*1024*1024,display=display) as audio:
                browser=launch_screen_browser(pw, audio.environment)
                try:
                    context=browser.new_context(locale="ru-RU",accept_downloads=False,no_viewport=True)
                    context.route("https://telemost.yandex.ru/**",
                                  lambda route:route.fulfill(status=200,content_type="text/html",body=html))
                    cancelled=threading.Event()
                    def stop_after_audio():
                        deadline=time.monotonic()+40
                        while time.monotonic()<deadline and not cancelled.is_set():
                            path=run/"status.json"
                            if path.exists() and read_json(path).get("phase")=="recording":
                                time.sleep(3)
                                (run/"stop.json").write_text("{}")
                                return
                            time.sleep(.1)
                    stopper=threading.Thread(target=stop_after_audio,daemon=True);stopper.start()
                    try:
                        result=record_in_context(context,"https://telemost.yandex.ru/j/12345678901234",
                                                 run,25,10*1024*1024,audio)
                    finally:
                        cancelled.set();stopper.join(timeout=5)
                    self.assertEqual(result["capture"],"local_screen")
                    self.assertEqual(result["reason"],"user_stop")
                    self.assertFalse(result["partial"])
                    path = run / RECORDING
                    self.assertGreater(duration(path, video=True), 1)
                    frame = subprocess.check_output(["ffmpeg", "-v", "error", "-ss", "2", "-i", str(path),
                        "-an", "-vf", "scale=8:4", "-frames:v", "1", "-threads", "1", "-f", "rawvideo",
                        "-pix_fmt", "rgb24", "-"], timeout=15)
                    self.assertEqual(len(frame), 8*4*3)
                    for row in (1, 2, 3):
                        left = frame[(row*8)*3:(row*8)*3+3]
                        right = frame[(row*8+7)*3:(row*8+8)*3]
                        self.assertGreater(left[0], 170)
                        self.assertLess(left[2], 80)
                        self.assertGreater(right[2], 170, list(frame))
                        self.assertLess(right[0], 80)
                finally:
                    browser.close()

    def test_local_audio_starts_even_while_the_call_is_silent(self):
        with tempfile.TemporaryDirectory() as folder:
            run=Path(folder)/uuid.uuid4().hex;run.mkdir()
            with AudioCapture(run,10*1024*1024) as audio:
                audio.start()
                self.assertIsNone(audio.process.poll())
                time.sleep(1)
                audio.stop()
            result=recover(run,10*1024*1024,"user_stop",partial=False)
            self.assertIsNotNone(result)
            self.assertFalse(result["partial"])

    def test_parallel_chrome_sessions_have_separate_audio_and_recoverable_files(self):
        from contextlib import ExitStack
        from playwright.sync_api import sync_playwright
        from telemost_audio import isolated_display
        from telemost_browser import launch_screen_browser
        subprocess.run(["pactl", "info"], check=True, capture_output=True, timeout=5)
        count = int(os.getenv("TELEMOST_ACCEPTANCE_SESSIONS", "6"))
        self.assertIn(count, range(1, 13))
        frequencies = [420 + 200 * index for index in range(count)]
        with tempfile.TemporaryDirectory() as folder, ExitStack() as displays, sync_playwright() as pw:
            backups, browsers = [], []
            try:
                for frequency in frequencies:
                    run = Path(folder) / uuid.uuid4().hex
                    run.mkdir()
                    display = displays.enter_context(isolated_display())
                    backup = AudioBackup(run, 10*1024*1024, display=display).__enter__()
                    backups.append(backup)
                    browser = launch_screen_browser(pw, backup.environment)
                    browsers.append(browser)
                    page = browser.new_page()
                    page.set_content('<button onclick="const c=new AudioContext();'
                                     'const o=c.createOscillator();o.frequency.value='+str(frequency)+';'
                                     'o.connect(c.destination);o.start();">Play synthetic audio</button>')
                    page.get_by_role("button").click()
                    backup.start()
                time.sleep(4)
                self.assertEqual(len(browsers), count)
                for backup, expected in zip(backups, frequencies):
                    backup.stop()
                    result = recover(backup.run, 10*1024*1024, "synthetic_acceptance")
                    self.assertIsNotNone(result)
                    self.assertEqual(result['capture'], 'local_screen')
                    data = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(backup.run/RECORDING),
                        "-ac", "1", "-ar", "8000", "-f", "s16le", "-"], timeout=15)
                    values = struct.unpack("<"+"h"*(len(data)//2), data)
                    energies = []
                    for f in frequencies:
                        re = sum(x*math.cos(2*math.pi*f*i/8000) for i,x in enumerate(values))
                        im = sum(x*math.sin(2*math.pi*f*i/8000) for i,x in enumerate(values))
                        energies.append(re*re+im*im)
                    own = energies[frequencies.index(expected)]
                    other = max(e for i,e in enumerate(energies) if frequencies[i] != expected)
                    self.assertGreater(own, max(1, other)*20)
            finally:
                for browser in browsers:
                    browser.close()
                for backup in backups:
                    backup.__exit__(None,None,None)
