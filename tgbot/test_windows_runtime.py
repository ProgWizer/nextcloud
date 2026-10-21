"""Real Windows process/lock checks; no model, Telegram, or private data."""
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from asr_process import ASRProcess, worker_environment
from bot_lock import exclusive_state
from media_limits import MediaProcessingError

SOURCE = str(Path(__file__).parent.resolve())


def wait_for(path):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if path.exists() and path.stat().st_size:
            return path.read_text()
        time.sleep(0.025)
    raise AssertionError("Synthetic child did not start")


def alive(pid):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x100000, False, pid)
    if not handle:
        return False
    try:
        return kernel.WaitForSingleObject(handle, 0) == 258
    finally:
        kernel.CloseHandle(handle)


@unittest.skipUnless(os.name == "nt", "Native Windows process checks")
class WindowsRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.env = {**worker_environment(), "PYTHONPATH": SOURCE}

    def spawn_tree(self, *, parent_exits=False):
        from windows_job import spawn
        pidfile = self.folder/"grandchild.pid"
        worker = self.folder/"worker.py"
        worker.write_text(
            "import subprocess,sys,time\nfrom pathlib import Path\n"
            "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(90)'])\n"
            f"Path({str(pidfile)!r}).write_text(str(p.pid))\n"
            + ("" if parent_exits else "time.sleep(90)\n"), encoding="utf-8")
        process = spawn([sys.executable, str(worker)], env=self.env)
        def cleanup():
            process.worker_job.terminate()
            process.wait(timeout=5)
        self.addCleanup(cleanup)
        pid = int(wait_for(pidfile))
        return process, pid

    def assert_gone(self, pid):
        deadline = time.monotonic()+5
        while alive(pid) and time.monotonic() < deadline:
            time.sleep(0.025)
        self.assertFalse(alive(pid), "Descendant survived job termination")

    def test_job_termination_stops_real_child_and_grandchild(self):
        process, pid = self.spawn_tree()
        self.assertTrue(alive(pid))
        process.worker_job.terminate()
        process.wait(timeout=5)
        self.assert_gone(pid)
        process.worker_job.terminate()  # cleanup is idempotent

    def test_descendants_are_terminated_even_after_immediate_worker_exit(self):
        process, pid = self.spawn_tree(parent_exits=True)
        self.assertEqual(process.wait(timeout=5), 0)
        self.assertTrue(alive(pid))
        ASRProcess().kill(process)
        self.assert_gone(pid)

    def test_crashed_owner_closes_job_and_does_not_leave_descendants(self):
        pidfile = self.folder/"orphan.pid"
        owner = self.folder/"owner.py"
        code = f"import os,time; from pathlib import Path; Path({str(pidfile)!r}).write_text(str(os.getpid())); time.sleep(90)"
        owner.write_text(
            "import sys,time\nfrom windows_job import spawn\n"
            "from asr_process import worker_environment\n"
            f"code={code!r}\n"
            "process=spawn([sys.executable,'-c',code],env=worker_environment())\ntime.sleep(90)\n",
            encoding="utf-8")
        process = subprocess.Popen([sys.executable, str(owner)], env=self.env, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            pid = int(wait_for(pidfile))
            self.assertTrue(alive(pid))
            process.kill()
            process.wait(timeout=5)
            self.assert_gone(pid)
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)

    def test_asr_timeout_cleans_tree_and_temporary_output_directory(self):
        from windows_job import spawn
        pidfile, temp_path = self.folder/"asr.pid", self.folder/"temp-path.txt"
        worker = self.folder/"fake_asr.py"
        worker.write_text(
            "import subprocess,sys,time,os\nfrom pathlib import Path\n"
            "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(90)'])\n"
            f"Path({str(pidfile)!r}).write_text(str(p.pid))\n"
            f"Path({str(temp_path)!r}).write_text(os.environ['TMPDIR'])\n"
            "Path(os.environ['TMPDIR'],'decoded.wav').write_bytes(b'synthetic')\ntime.sleep(90)\n",
            encoding="utf-8")
        def spawn_synthetic(args, *, env):
            return spawn([sys.executable, str(worker)], env=env)
        with patch.dict(os.environ, {"ASR_TIMEOUT_SECONDS": "2"}), patch("windows_job.spawn", side_effect=spawn_synthetic):
            model = ASRProcess()
            with self.assertRaises(MediaProcessingError) as result:
                model.transcribe(self.folder/"synthetic.wav")
            self.assertEqual(result.exception.stage, "processing_timeout")
        self.assert_gone(int(wait_for(pidfile)))
        self.assertFalse(Path(wait_for(temp_path)).exists())
        self.assertIsNone(model.process)

    def test_lock_rejects_second_process_and_is_released_after_owner_dies(self):
        db = self.folder/"state.sqlite3"
        probe = [sys.executable, "-c",
                 "import sys\nfrom bot_lock import exclusive_state\n"
                 "try:\n with exclusive_state(sys.argv[1]): pass\n"
                 "except RuntimeError: sys.exit(17)\n", str(db)]
        with exclusive_state(db):
            self.assertEqual(subprocess.run(probe, env=self.env, creationflags=subprocess.CREATE_NO_WINDOW).returncode, 17)
        self.assertEqual(subprocess.run(probe, env=self.env, creationflags=subprocess.CREATE_NO_WINDOW).returncode, 0)
        ready = self.folder/"locked"
        owner = subprocess.Popen([sys.executable, "-c",
            "import sys,time\nfrom pathlib import Path\nfrom bot_lock import exclusive_state\n"
            "with exclusive_state(sys.argv[1]):\n Path(sys.argv[2]).write_text('ready')\n time.sleep(90)\n",
            str(db), str(ready)], env=self.env, creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            wait_for(ready)
            owner.kill()
            owner.wait(timeout=5)
            self.assertEqual(subprocess.run(probe, env=self.env, creationflags=subprocess.CREATE_NO_WINDOW).returncode, 0)
        finally:
            if owner.poll() is None:
                owner.kill()
            owner.wait(timeout=5)

    def test_worker_keeps_system_runtime_but_excludes_credentials(self):
        with patch.dict(os.environ, {"SystemRoot": os.environ["SYSTEMROOT"], "BOT_TOKEN": "synthetic",
                                     "NEXTCLOUD_PASSWORD": "synthetic", "OPENAI_API_KEY": "synthetic"}):
            env = worker_environment()
        self.assertIn("SYSTEMROOT", {key.upper() for key in env})
        self.assertFalse({"BOT_TOKEN", "NEXTCLOUD_PASSWORD", "OPENAI_API_KEY"} & set(env))


if __name__ == "__main__":
    unittest.main()
