"""Provision read-only access to bot-produced files for the configured owner."""

from __future__ import annotations

import base64
import json
import os
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


def _request(method: str, url: str, username: str, password: str, *, form: dict | None = None) -> dict:
    headers = {
        "Authorization": "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode(),
        "OCS-APIRequest": "true",
        "Accept": "application/json",
    }
    data = urlencode(form).encode() if form is not None else None
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    request = Request(url, data=data, headers=headers, method=method)
    with urlopen(request, timeout=30) as response:
        result = json.loads(response.read())
    ocs = result.get("ocs", {})
    meta = ocs.get("meta", {})
    if meta.get("status") != "ok":
        raise RuntimeError(f"Nextcloud OCS returned status {meta.get('statuscode', 'error')}")
    return ocs.get("data", {})


def configure_read_shares() -> list[str]:
    base = os.getenv("NEXTCLOUD_BASE_URL", "").rstrip("/")
    bot_user = os.getenv("NEXTCLOUD_USER", "").strip()
    bot_password = os.getenv("NEXTCLOUD_PASSWORD", "")
    owner = os.getenv("NEXTCLOUD_OWNER_USER", "admin").strip()
    if not all((base, bot_user, bot_password, owner)):
        raise RuntimeError("Nextcloud bot/owner access is not configured")

    folders = [
        os.getenv("NEXTCLOUD_RECORDINGS_FOLDER", "Записи встреч"),
        os.getenv("NEXTCLOUD_RAW_FOLDER", "Транскрибация встреч"),
        os.getenv("NEXTCLOUD_PROCESSED_FOLDER", "Выгрузка встреч"),
    ]
    share_api = base + "/ocs/v2.php/apps/files_sharing/api/v1/shares"
    dav_root = base + "/remote.php/dav/files/" + quote(bot_user, safe="")
    completed: list[str] = []
    for folder in dict.fromkeys(folders):
        path = "/" + folder.strip("/")
        if not folder.strip('/') or any(part in {'','.','..'} for part in folder.strip('/').split('/')):
            raise RuntimeError('Invalid configured output folder')
        # Fresh installations support nested configured folders too.
        for prefix in range(1,len(folder.strip('/').split('/'))):
            parent='/'.join(folder.strip('/').split('/')[:prefix])
            request=Request(dav_root+'/'+quote(parent,safe='/'),headers={
                'Authorization':'Basic '+base64.b64encode(f'{bot_user}:{bot_password}'.encode()).decode()
            },method='MKCOL')
            try:
                with urlopen(request,timeout=20): pass
            except Exception as exc:
                if getattr(exc,'code',None)!=405: raise RuntimeError('Cannot create configured parent folder') from exc
        folder_url = dav_root + "/" + quote(folder.strip("/"), safe="/")
        try:
            request = Request(folder_url, headers={
                "Authorization": "Basic " + base64.b64encode(
                    f"{bot_user}:{bot_password}".encode()
                ).decode()
            }, method="MKCOL")
            with urlopen(request, timeout=20):
                pass
        except Exception as exc:
            # 405 means the folder already exists; other responses are checked by OCS below.
            if getattr(exc, "code", None) != 405:
                check = Request(folder_url, headers={
                    "Authorization": "Basic " + base64.b64encode(
                        f"{bot_user}:{bot_password}".encode()
                    ).decode()
                }, method="PROPFIND")
                check.add_header("Depth", "0")
                try:
                    with urlopen(check, timeout=20) as response:
                        if response.status != 207:
                            raise
                except Exception as check_error:
                    raise RuntimeError(f"Cannot access output folder: {folder}") from check_error

        query = urlencode({"path": path, "reshares": "true", "subfiles": "false", "format": "json"})
        existing = _request("GET", share_api + "?" + query, bot_user, bot_password)
        if not isinstance(existing, list):
            raise RuntimeError(f"Unexpected share list for folder: {folder}")
        matches = [share for share in existing
                   if str(share.get("share_type")) == "0" and share.get("share_with") == owner]
        if matches:
            share = matches[0]
            permissions = int(share.get("permissions") or 0)
            if permissions & 1:
                completed.append(folder)
                continue
            raise RuntimeError('Existing owner share needs manual inspection; permissions were preserved')
        else:
            _request("POST", share_api, bot_user, bot_password, form={
                "path": path, "shareType": "0", "shareWith": owner, "permissions": "1",
            })
        completed.append(folder)
    return completed


if __name__ == "__main__":
    for folder_name in configure_read_shares():
        print(f"Read-only access confirmed for output folder: {folder_name}")
