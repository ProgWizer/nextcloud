"""Local capture with durable segments and recovery, including legacy audio runs."""
from contextlib import contextmanager
import os
from pathlib import Path
import re
import select
import signal
import stat
import subprocess
import time

from telemost_bridge import RECORDING, RUN_ID, write_json

SEGMENT_SECONDS = 15
SCREEN_SIZE = "1280x720"
SCREEN_FPS = 8


@contextmanager
def isolated_display():
    """Allocate a private virtual screen without choosing a shared DISPLAY number."""
    read_fd, write_fd = os.pipe()
    display = None
    try:
        try:
            display = subprocess.Popen([
                "Xvfb", "-displayfd", str(write_fd), "-screen", "0", SCREEN_SIZE + "x24",
                "-nolisten", "tcp", "-noreset"], pass_fds=(write_fd,),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        finally:
            os.close(write_fd)
        number = os.read(read_fd, 32).strip() if select.select([read_fd], [], [], 8)[0] else b""
        if not number.isdigit():
            raise RuntimeError("Cannot start meeting display")
        yield ":" + number.decode("ascii")
    finally:
        os.close(read_fd)
        if display is not None and display.poll() is None:
            display.terminate()
            try:
                display.wait(timeout=5)
            except subprocess.TimeoutExpired:
                display.kill()
                display.wait(timeout=5)


def stop_orphan(run):
    path = run / "audio-process.json"
    if not path.is_file() or path.is_symlink():
        return
    try:
        import json
        value = json.loads(path.read_text())
        pid = value["pid"]
        process = Path("/proc") / str(pid)
        args = (process / "cmdline").read_bytes().split(b"\0")
        if (type(pid) is int and pid > 1 and args and Path(os.fsdecode(args[0])).name == "ffmpeg"
                and os.fsencode("tm_" + run.name + ".monitor") in args
                and str(run / "chunks" / "chunk-%06d.mka").encode() in args):
            os.killpg(pid, signal.SIGINT)
            until = time.monotonic() + 10
            while process.exists() and time.monotonic() < until:
                time.sleep(.1)
            if process.exists():
                os.killpg(pid, signal.SIGKILL)
    except (OSError, ValueError, KeyError):
        pass


def command(args, timeout=20):
    result = subprocess.run(args, capture_output=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError("Audio process failed")
    return result.stdout


def duration(path, *, video=False):
    if path.is_symlink() or not path.is_file():
        return 0
    try:
        value = command(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type:format=duration",
                         "-of", "default=noprint_wrappers=1:nokey=1", str(path)], 10).splitlines()
        if b"audio" not in value or (video and b"video" not in value):
            return 0
        result = float(value[-1])
        return result if 0 < result < 86400 else 0
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        return 0


def save_recovery_status(run,result):
    if (run/'empty-meeting').is_file():
        result.update(phase='failed',reason='empty_meeting',seen_others=False)
    write_json(run/'status.json',result)
    return result


def recover(run, max_bytes, reason="interrupted", *, partial=True):
    """Never delete source segments. Invalid/incomplete tails are excluded."""
    stop_orphan(run)
    if (run / "prejoin-audio").exists() and not (run / "admitted").is_file():
        return None
    video = (run / "screen-required").is_file()
    mode = "local_screen" if video else "local_audio"
    final = run / RECORDING
    if final.is_file() and not final.is_symlink() and 0 < final.stat().st_size <= max_bytes and duration(final, video=video):
        result = {"phase": "ready", "size": final.stat().st_size, "partial": partial, "reason": reason,
                  "capture": mode}
        save_recovery_status(run,result)
        return result
    chunks = run / "chunks"
    if chunks.is_symlink() or not chunks.is_dir():
        return None
    paths = [p for p in sorted(chunks.glob("chunk-*.mka"))
             if re.fullmatch(r"chunk-[0-9]{6}\.mka", p.name) and not p.is_symlink()
             and stat.S_ISREG(p.stat().st_mode) and p.stat().st_size > 256]
    # Only the tail can still be open after a crash. Avoid hundreds of probe
    # subprocesses for a four-hour capture.
    while paths and not duration(paths[-1], video=video):
        paths.pop()
    if paths and not duration(paths[0], video=video):
        return None
    if not paths or sum(p.stat().st_size for p in paths) > max_bytes:
        return None
    listing = run / "segments.txt"
    listing.write_text("".join("file 'chunks/" + p.name + "'\n" for p in paths), encoding="utf-8")
    listing.chmod(0o660)
    temporary = run / "recovered.part"
    try:
        mapping = ["-map", "0:v:0"] if video else []
        command(["ffmpeg", "-nostdin", "-v", "error", "-y", "-fflags", "+discardcorrupt", "-f", "concat", "-safe", "1",
                 "-i", str(listing), *mapping, "-map", "0:a:0", "-c", "copy", "-f", "webm", str(temporary)], 60)
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return None
    seconds = duration(temporary, video=video)
    if not seconds or not 0 < temporary.stat().st_size <= max_bytes:
        return None
    with temporary.open("rb") as stream:
        os.fsync(stream.fileno())
    temporary.chmod(0o660)
    temporary.replace(final)
    result = {"phase": "ready", "size": final.stat().st_size, "partial": partial,
              "reason": reason, "duration": seconds, "segments": len(paths), "capture": mode}
    save_recovery_status(run,result)
    return result


class AudioCapture:
    def __init__(self, run, max_bytes, *, display=None):
        if not RUN_ID.fullmatch(run.name):
            raise ValueError("Invalid recording directory")
        self.run, self.max_bytes = run, max_bytes
        self.display = display
        self.sink = "tm_" + run.name
        self.module = None
        self.process = None
        self.synced = set()

    @property
    def environment(self):
        env = dict(os.environ, PULSE_SINK=self.sink)
        if self.display:
            env.pop("XAUTHORITY", None)
            env["DISPLAY"] = self.display
        return env

    @property
    def mode(self):
        return "local_screen" if self.display else "local_audio"

    def __enter__(self):
        self.module = command(["pactl", "load-module", "module-null-sink",
                               "sink_name=" + self.sink, "rate=48000", "channels=1"]).decode().strip()
        if not self.module.isdigit():
            raise RuntimeError("Cannot isolate meeting audio")
        return self

    def start(self):
        chunks = self.run / "chunks"
        chunks.mkdir(mode=0o2770, exist_ok=True)
        if chunks.is_symlink():
            raise RuntimeError("Invalid segment directory")
        screen_input, screen_output = [], ["-vn"]
        if self.display:
            (self.run / "screen-required").touch()
            screen_input = ["-thread_queue_size", "16", "-f", "x11grab", "-draw_mouse", "0",
                            "-video_size", SCREEN_SIZE, "-framerate", str(SCREEN_FPS), "-i", self.display + ".0"]
            screen_output = ["-map", "1:v:0", "-pix_fmt", "yuv420p", "-filter_threads", "1", "-c:v", "libvpx",
                             "-deadline", "realtime", "-cpu-used", "8", "-threads:v", "1", "-b:v", "200k",
                             "-maxrate", "240k", "-bufsize", "480k", "-g", str(SCREEN_FPS * SEGMENT_SECONDS),
                             "-force_key_frames", f"expr:gte(t,n_forced*{SEGMENT_SECONDS})"]
        self.process = subprocess.Popen([
            "ffmpeg", "-nostdin", "-v", "error", "-thread_queue_size", "128", "-f", "pulse", "-i", self.sink + ".monitor",
            *screen_input, "-map", "0:a:0", *screen_output, "-ac", "1", "-ar", "48000", "-c:a", "libopus", "-b:a", "32k",
            "-f", "segment", "-segment_time", str(SEGMENT_SECONDS), "-reset_timestamps", "1",
            "-segment_format", "matroska", str(chunks / "chunk-%06d.mka")],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True, env=self.environment)
        write_json(self.run / "audio-process.json", {"pid": self.process.pid})
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError("Local audio capture failed to start")
            if any(p.is_file() for p in chunks.glob("chunk-*.mka")):
                return
            time.sleep(.1)
        raise RuntimeError("Local audio capture did not produce a segment")

    def checkpoint(self):
        if self.process is None:
            return
        if self.process.poll() is not None:
            raise RuntimeError("Local audio capture stopped")
        paths = sorted((self.run / "chunks").glob("chunk-*.mka"))
        # The newest segment is still open; flush only finalized segments.
        for path in paths[:-1]:
            if path.name in self.synced:
                continue
            if path.is_symlink():
                raise RuntimeError("Invalid audio segment")
            with path.open("rb") as stream:
                os.fsync(stream.fileno())
            path.chmod(0o660)
            self.synced.add(path.name)
        if sum(p.stat().st_size for p in paths) > self.max_bytes:
            raise RuntimeError("Local audio capture size limit")

    def stop(self):
        if self.process is not None:
            if self.process.poll() is None:
                os.killpg(self.process.pid, signal.SIGINT)
                try:
                    self.process.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    os.killpg(self.process.pid, signal.SIGKILL)
                    self.process.wait(timeout=5)
            self.process = None
            (self.run / "audio-process.json").unlink(missing_ok=True)

    def __exit__(self, *args):
        try:
            self.stop()
        finally:
            if self.module:
                try:
                    command(["pactl", "unload-module", self.module], 5)
                except Exception:
                    pass


# Compatibility for pre-existing operational tests and recovery tooling.
AudioBackup = AudioCapture
