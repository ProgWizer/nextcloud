"""Persist generated meeting protocols beside their Nextcloud source files."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import tempfile
import time
from pathlib import Path

import workflow_store as store

SUMMARY_FILES = ("Краткие итоги.md", "Задачи встречи.md")
WIKI_FILE = "Wiki встречи.md"

_locks: dict[str, asyncio.Lock] = {}


def material_lock(material_id):
    return _locks.setdefault(str(material_id), asyncio.Lock())


def initialize() -> None:
    with store._connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS meeting_protocol_files (
            material_id TEXT PRIMARY KEY REFERENCES materials(id),
            user_id INTEGER NOT NULL,
            folder TEXT NOT NULL,
            file_name TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('pending','saved')),
            updated_at INTEGER NOT NULL
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS meeting_folder_wikis (
            material_id TEXT PRIMARY KEY, folder TEXT NOT NULL, content_hash TEXT NOT NULL
        )""")


def _target(material: dict) -> tuple[str, str, bool]:
    folder = str(material.get("storage_folder") or "").strip(" /\\")
    if folder:
        from meeting_storage import artifact_folder

        if material.get("transcript_name") == "Расшифровка.md":
            folder = artifact_folder(folder, "Протокол.md")
        return folder, "Протокол.md", True

    folder = os.getenv("NEXTCLOUD_PROCESSED_FOLDER", "Выгрузка встреч").strip(" /\\")
    if not folder or any(part in {".", ".."} for part in folder.replace("\\", "/").split("/")):
        raise ValueError("Invalid legacy protocol folder")
    source = Path(str(material.get("source_name") or "Встреча")).stem
    source = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', " ", source)
    source = re.sub(r"\s+", " ", source).strip(" .")[:100] or "Встреча"
    suffix = re.sub(r"[^A-Za-z0-9_-]", "", str(material["id"]))[:12]
    return folder, f"Протокол - {source} ({suffix}).md", False


def info(material: dict) -> dict:
    """Return the protocol's remote location and whether its current text is saved."""
    if not material.get("protocol_text"):
        return {"folder": "", "file_name": "", "saved": False}
    folder, file_name, _ = _target(material)
    digest = hashlib.sha256(str(material["protocol_text"]).encode("utf-8")).hexdigest()
    with store._connect() as db:
        row = db.execute("""SELECT folder,file_name,content_hash,status FROM meeting_protocol_files
            WHERE material_id=? AND user_id=?""", (material["id"], material["user_id"])).fetchone()
    saved = bool(row and row["folder"] == folder and row["file_name"] == file_name
                 and row["content_hash"] == digest and row["status"] == "saved")
    return {"folder": folder, "file_name": file_name, "saved": saved}


async def sync_one(material_id: str, user_id: int) -> bool:
    """Upload the latest protocol; a failed upload remains queued for retry."""
    async with material_lock(material_id):
        material = store.get_material(material_id, user_id)
        if not material or material.get("kind") != "meeting" or not material.get("protocol_text"):
            return False
        try:
            folder, file_name, service_account = _target(material)
            text = str(material["protocol_text"])
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
            now = int(time.time())
            with store._connect() as db:
                db.execute("""INSERT INTO meeting_protocol_files
                    (material_id,user_id,folder,file_name,content_hash,status,updated_at)
                    VALUES(?,?,?,?,?,'pending',?)
                    ON CONFLICT(material_id) DO UPDATE SET
                    user_id=excluded.user_id,folder=excluded.folder,file_name=excluded.file_name,
                    status=CASE WHEN meeting_protocol_files.content_hash!=excluded.content_hash
                        OR meeting_protocol_files.folder!=excluded.folder
                        OR meeting_protocol_files.file_name!=excluded.file_name
                        THEN 'pending' ELSE meeting_protocol_files.status END,
                    content_hash=excluded.content_hash,updated_at=excluded.updated_at""",
                    (material_id, user_id, folder, file_name, digest, now))
                row = db.execute("SELECT status FROM meeting_protocol_files WHERE material_id=? AND user_id=?",
                                 (material_id, user_id)).fetchone()
            if row and row["status"] == "saved":
                await sync_folder_wiki(material, digest)
                return True

            import bot
            import identity
            import meeting_storage

            with tempfile.TemporaryDirectory(prefix="meeting-protocol-") as temporary:
                source = Path(temporary) / "protocol.md"
                source.write_text(text.rstrip() + "\n", encoding="utf-8")
                with identity.acting_as(user_id):
                    if service_account:
                        meeting_storage.require_service_account()
                        with identity.service_scope():
                            await bot.upload_to_nextcloud(source, folder, remote_name=file_name,
                                                          timeout_seconds=180)
                            from bitrix_access import private_folder
                            if meeting_storage.department_storage(folder) or private_folder(folder):
                                overview, separator, tasks = text.partition("\n## Задачи встречи\n")
                                summary = overview.split("\n## Краткие итоги\n", 1)[-1]
                                for name, content in zip(SUMMARY_FILES, (summary, tasks if separator else "Задачи не указаны.")):
                                    source.write_text("# " + name.removesuffix(".md") + "\n\n" + content.strip() + "\n",
                                                      encoding="utf-8")
                                    await bot.upload_to_nextcloud(source, folder, remote_name=name, timeout_seconds=180)
                    else:
                        await bot.upload_to_nextcloud(source, folder, remote_name=file_name,
                                                      timeout_seconds=180)

            with store._connect() as db:
                db.execute("""UPDATE meeting_protocol_files SET status='saved',updated_at=?
                    WHERE material_id=? AND user_id=? AND folder=? AND file_name=? AND content_hash=?""",
                    (int(time.time()), material_id, user_id, folder, file_name, digest))
            latest = store.get_material(material_id, user_id)
            if latest and hashlib.sha256(str(latest.get("protocol_text") or "").encode("utf-8")).hexdigest() != digest:
                # A newer edit arrived while the previous version was uploading.
                return False
            await sync_folder_wiki(material, digest)
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logging.warning("Meeting protocol upload deferred (%s)", type(exc).__name__)
            return False


async def sync_folder_wiki(material, digest):
    return None


async def sync_pending(allowed_users) -> None:
    """Retry changed or previously failed protocol uploads in the background."""
    from meeting_storage import NEW_RECORDINGS_ROOT

    with store._connect() as db:
        rows = [dict(row) for row in db.execute("""SELECT m.id,m.user_id FROM materials m
            LEFT JOIN meeting_protocol_files p ON p.material_id=m.id AND p.user_id=m.user_id
            WHERE m.kind='meeting' AND m.protocol_text!=''
            AND (p.material_id IS NULL OR p.status!='saved' OR m.updated_at>p.updated_at)
            ORDER BY COALESCE(p.updated_at,0),m.updated_at DESC LIMIT 1000""")]
    allowed = allowed_users()
    processed = 0
    for material in rows:
        if material["user_id"] not in allowed:
            continue
        await sync_one(material["id"], material["user_id"])
        processed += 1
        if processed >= 20:
            break
