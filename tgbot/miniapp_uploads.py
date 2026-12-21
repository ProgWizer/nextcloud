"""Private, durable sources for Mini App uploads in the existing media queue."""

from datetime import datetime
import logging
import re
import secrets
import shutil
import time

import display_dates
from media_limits import safe_filename
import media_jobs
import workflow_store as store


PREFIX = "miniapp:"


def root():
    return store.database_path().parent / "miniapp-uploads"


def source(job):
    file_id = job["file_id"]
    if not file_id.startswith(PREFIX):
        return None
    name = file_id.removeprefix(PREFIX)
    if not re.fullmatch(r"[0-9a-f]{32}", name):
        raise ValueError("Invalid local upload ID")
    return root() / name


def copy(job, destination):
    path = source(job)
    if path.is_symlink() or not path.is_file() or path.stat().st_size != job["file_size"]:
        raise ValueError("Local upload is missing or incomplete")
    shutil.copyfile(path, destination)


def release(job):
    path = source(job)
    if path is not None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logging.warning("Could not remove a saved Mini App upload")


def original(material_id, user):
    job = media_jobs.get(material_id, user)
    if job and job["state"] in {"done", "failed"}:
        path = source(job)
        if path is not None and path.is_file() and not path.is_symlink():
            return job
    return None


def prune():
    """Remove abandoned uploads, or copies already confirmed in Nextcloud."""
    folder = root()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    cutoff = time.time() - 86400
    with store._connect() as db:
        files = {row["file_id"].removeprefix(PREFIX): bool(row["recording_name"])
                 for row in db.execute("""SELECT j.file_id,m.recording_name FROM media_jobs j
                     JOIN materials m ON m.id=j.material_id WHERE j.file_id LIKE 'miniapp:%'""")}
    for path in folder.iterdir():
        if not re.fullmatch(r"[0-9a-f]{32}(?:\.part)?", path.name):
            continue
        if files.get(path.name) or (path.name not in files and path.stat().st_mtime < cutoff):
            path.unlink(missing_ok=True)


def enqueue(user, key, filename, size, path, *, kind="meeting", connection=None):
    stamp = datetime.now(display_dates.zone()).strftime("%Y-%m-%d_%H-%M-%S") + "_" + secrets.token_hex(3)
    return media_jobs.enqueue(user, submission_key=key, chat_id=0, file_id=PREFIX + path.name,
                              file_size=size, source_name=filename, kind=kind,
                              original_filename=filename, stamp=stamp, clear_input=False,
                              recording_target=stamp + "_" + safe_filename(filename),connection=connection)
