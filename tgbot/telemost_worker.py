"""Run one Chrome session at a time without bot or Nextcloud credentials."""
import fcntl
import os
from pathlib import Path
import time
import traceback

from telemost_bridge import MAX_BYTES, MAX_SECONDS, RUN_ID, read_json, room_id, write_json
from telemost_browser import CaptureError, capture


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
        # The marker makes an interrupted recording ineligible for replay.
        (run / "started").touch(exist_ok=False)
        capture(url, run, seconds, max_bytes)
    except CaptureError as error:
        write_json(run / "status.json", {"phase": "failed", "reason": str(error)})
    except Exception as error:
        location = traceback.extract_tb(error.__traceback__)[-1]
        attribute = error.name if isinstance(error, AttributeError) else None
        print(f"Telemost worker failed ({type(error).__name__}, {location.name}:{location.lineno}"
              f"{', ' + attribute if attribute else ''})", flush=True)
        write_json(run / "status.json", {"phase": "failed", "reason": "browser"})
    finally:
        (run / "recording.part").unlink(missing_ok=True)


def main():
    spool = Path(os.environ["TELEMOST_SPOOL"])
    with (spool / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for run in spool.iterdir():
            if not RUN_ID.fullmatch(run.name) or run.is_symlink() or not (run / "started").is_file():
                continue
            status = run / "status.json"
            if not status.exists() or read_json(status).get("phase") not in {"ready", "failed"}:
                write_json(status, {"phase": "failed", "reason": "interrupted"})
        while True:
            for run in spool.iterdir():
                if (RUN_ID.fullmatch(run.name) and not run.is_symlink() and (run / "request.json").is_file()
                        and not (run / "status.json").exists() and not (run / "started").exists()):
                    process(run)
            time.sleep(1)


if __name__ == "__main__":
    os.umask(0o007)
    main()
