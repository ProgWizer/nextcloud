"""Isolated call processes, bounded concurrency and durable partial recovery."""
import fcntl
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import traceback

from telemost_bridge import MAX_BYTES, MAX_SECONDS, RUN_ID, read_json, room_id, write_json
from telemost_browser import CaptureError, capture
from telemost_audio import recover


def capacity():
    count = int(os.getenv("TELEMOST_MAX_ACTIVE", "6"))
    if not 1 <= count <= 12:
        raise ValueError("TELEMOST_MAX_ACTIVE must be 1..12")
    return count


def process(run):
    try:
        request = read_json(run / "request.json")
        url, seconds, max_bytes = request["url"], request["seconds"], request["max_bytes"]
        room_id(url)
        if not (type(seconds) is int and 1 <= seconds <= MAX_SECONDS
                and type(max_bytes) is int and 1 <= max_bytes <= MAX_BYTES
                and 0 <= time.time() - request["created"] <= 300):
            raise CaptureError("expired")
        if (run / "stop.json").exists():
            raise CaptureError("cancelled")
        (run / "started").touch(exist_ok=False)
        settings=request.get('presence_settings',{})
        if not isinstance(settings,dict):raise CaptureError('expired')
        for key,default,low,high in [('wait_for_people_seconds',300,60,1800),('leave_empty_seconds',60,30,300)]:
            value=settings.get(key,default)
            if type(value) is not int or not low<=value<=high:raise CaptureError('expired')
        capture(url, run, seconds, max_bytes,presence_settings=settings)
    except CaptureError as error:
        if not recover(run, MAX_BYTES, str(error)):
            write_json(run / "status.json", {"phase": "failed", "reason": str(error)})
    except Exception as error:
        location = traceback.extract_tb(error.__traceback__)[-1]
        print(f"Telemost worker failed ({type(error).__name__}, {location.name}:{location.lineno})", flush=True)
        if not recover(run, MAX_BYTES, "interrupted"):
            write_json(run / "status.json", {"phase": "failed", "reason": "browser"})


def candidates(spool):
    return sorted((run for run in spool.iterdir() if RUN_ID.fullmatch(run.name)
                   and run.is_dir() and not run.is_symlink() and (run / "request.json").is_file()),
                  key=lambda run: (run / "request.json").stat().st_mtime)


def main():
    spool = Path(os.environ["TELEMOST_SPOOL"])
    slots = capacity()
    stopping = False
    active = {}
    def stop(*_):
        nonlocal stopping
        stopping = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    with (spool / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for run in candidates(spool):
            if (run / "started").is_file():
                result = read_json(run / "status.json") if (run / "status.json").exists() else {}
                if result.get("phase") not in {"ready", "failed"}:
                    if not recover(run, MAX_BYTES):
                        write_json(run / "status.json", {"phase": "failed", "reason": "interrupted"})
        try:
            while not stopping:
                for key, (child, run) in list(active.items()):
                    if child.poll() is None:
                        continue
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    result = read_json(run / "status.json") if (run / "status.json").exists() else {}
                    if result.get("phase") not in {"ready", "failed"}:
                        if not recover(run, MAX_BYTES):
                            write_json(run / "status.json", {"phase": "failed", "reason": "interrupted"})
                    del active[key]
                for run in candidates(spool):
                    if len(active) >= slots:
                        break
                    if run.name in active or (run / "started").exists() or (run / "status.json").exists():
                        continue
                    child = subprocess.Popen([sys.executable, "-m", "telemost_worker", "--run", str(run)],
                                             stdin=subprocess.DEVNULL, start_new_session=True)
                    active[run.name] = child, run
                write_json(spool / "worker-status.json", {"updated_at": int(time.time()), "capacity": slots,
                                                        "active": len(active), "capture": "local_screen"})
                time.sleep(1)
        finally:
            for child, run in active.values():
                if child.poll() is None:
                    child.terminate()
            for child, run in active.values():
                try:
                    child.wait(timeout=45)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait(timeout=5)
                result = read_json(run / "status.json") if (run / "status.json").exists() else {}
                if result.get("phase") not in {"ready", "failed"}:
                    if not recover(run, MAX_BYTES):
                        write_json(run / "status.json", {"phase": "failed", "reason": "interrupted"})


if __name__ == "__main__":
    os.umask(0o007)
    if len(sys.argv) == 3 and sys.argv[1] == "--run":
        run = Path(sys.argv[2])
        assert RUN_ID.fullmatch(run.name) and not run.is_symlink()
        assert run.parent.resolve() == Path(os.environ["TELEMOST_SPOOL"]).resolve()
        def interrupted(*_):
            raise CaptureError("interrupted")
        signal.signal(signal.SIGTERM, interrupted)
        process(run)
    else:
        main()
