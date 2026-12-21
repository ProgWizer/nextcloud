"""Idempotent WebDAV writes for generated meeting transcripts."""
import asyncio
import logging

import nextcloud_objects as nc
from project_folders import path


class ArchiveConflict(RuntimeError):
    """The destination already contains a different document."""


async def save_text(folder, name, content):
    if not content:
        raise ValueError("Empty transcript")
    target = path(folder + "/" + name)

    async def read():
        return await nc._request("GET", target, expected=(200, 404),
                                 response_limit=max(65536, len(content) + 1))

    for attempt in range(3):
        try:
            status, data = await read()
            if status == 404:
                await nc._request("MKCOL", path(folder), expected=(201, 405), response_limit=65536)
                # A concurrent editor or an earlier timed-out PUT can win.
                await nc._request("PUT", target, data=content, expected=(201, 204, 412),
                                  extra_headers={"If-None-Match": "*", "Content-Type": "text/markdown; charset=utf-8"},
                                  response_limit=65536)
                status, data = await read()
            if status != 200:
                raise nc.NextcloudError("Transcript not visible after upload")
            if data != content:
                raise ArchiveConflict("Nextcloud transcript differs")
            return
        except ArchiveConflict:
            raise
        except Exception as exc:
            status = getattr(exc, "status", None)
            logging.warning("Transcript sync %s attempt=%d error=%s HTTP=%s",
                            name, attempt + 1, type(exc).__name__, status)
            if attempt == 2 or status in (400, 401, 403, 413, 429, 507):
                raise
            await asyncio.sleep((2, 6)[attempt])
