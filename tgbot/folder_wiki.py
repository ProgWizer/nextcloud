"""One project Collective and a portable page tree for every processed meeting."""
import asyncio
import logging
import hashlib
import json
import re
from urllib.parse import quote,unquote,urlsplit
import xml.etree.ElementTree as ET

import identity
import nextcloud_objects as nc
import project_wiki as pw
import workflow_store as store
from protocol_links import markdown_label

_lock = asyncio.Lock()
INDEX = "## Встречи проекта"
NAVIGATION_VERSION = 2


async def folder_link(folder):
    """Resolve a folder's native ID; links keep working for shared mount names."""
    with identity.service_scope():
        credential=identity.credentials()
        path=f"/remote.php/dav/files/{quote(credential.uid,safe='')}/{nc._safe_path(folder)}"
        status,body=await nc._request('PROPFIND',path,
            data=b'<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns"><d:prop><d:resourcetype/><oc:fileid/></d:prop></d:propfind>',
            extra_headers={'Depth':'0','Content-Type':'application/xml'},expected=(207,404),response_limit=65536)
        if status==404:
            return None
        for response in ET.fromstring(body).findall('{DAV:}response'):
            href=urlsplit(response.findtext('{DAV:}href') or '').path
            if unquote(href).rstrip('/')!=unquote(urlsplit(credential.base).path.rstrip('/')+path).rstrip('/'):
                continue
            for propstat in response.findall('{DAV:}propstat'):
                if ' 200 ' not in (propstat.findtext('{DAV:}status') or ''):
                    continue
                props=propstat.find('{DAV:}prop')
                ident=props.findtext('{http://owncloud.org/ns}fileid') if props is not None else ''
                if props is not None and props.find('.//{DAV:}collection') is not None and re.fullmatch(r'[0-9]+',ident or ''):
                    return nc.file_browser_url(ident)
    return None


async def navigation_links(item):
    from meeting_storage import NEW_RECORDINGS_ROOT
    folder=str(item.get('storage_folder') or '')
    import meeting_storage
    root=meeting_storage.new_root_for(folder)
    if not root:
        return []
    project=root+'/'+folder[len(root)+1:].split('/')[0]
    links=[]
    for label,path in [('Папка проекта в Nextcloud',project),('Папка встречи в Nextcloud',folder)]:
        try:
            url=await folder_link(path)
            if url:links.append(f'- [{label}]({url})')
        except Exception as error:
            logging.warning('Wiki folder navigation deferred (%s)',type(error).__name__)
    return links


def target(key, collective, page):
    # Keep meeting projections independent of Deck/portal blocks on shared roots.
    return pw._target(key, collective, page, 1_000_000 + int(collective["id"]))


def initialize():
    pw.initialize()
    with store._connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS folder_meeting_wiki (
            server TEXT NOT NULL, material_id TEXT NOT NULL, project TEXT NOT NULL,
            collective_id INTEGER NOT NULL, page_id INTEGER NOT NULL, title TEXT NOT NULL,
            url TEXT NOT NULL, PRIMARY KEY(server,material_id))""")
        if "edited" not in {r[1] for r in db.execute("PRAGMA table_info(folder_meeting_wiki)")}:
            db.execute("ALTER TABLE folder_meeting_wiki ADD COLUMN edited INTEGER NOT NULL DEFAULT 0")
        if "source_version" not in {r[1] for r in db.execute("PRAGMA table_info(folder_meeting_wiki)")}:
            db.execute("ALTER TABLE folder_meeting_wiki ADD COLUMN source_version TEXT NOT NULL DEFAULT ''")


def meeting_link(item):
    return None


def meeting_url(collective_id, page_id):
    # Native Collectives ID routes avoid percent-encoded project and meeting titles.
    raise ValueError("Collectives больше не используется. Откройте материалы встречи.")


async def reviewed_text(item):
    import protocol_storage
    from bitrix_notifications import EDITOR_FILE
    folder = protocol_storage.info(item)["folder"]
    with identity.service_scope():
        base = "/remote.php/dav/files/" + quote(identity.credentials().uid, safe="")
        path = base + "/" + nc._safe_path(folder, EDITOR_FILE)
        status, raw = await nc._request("GET", path, expected=(200, 404), response_limit=262144)
    return raw.decode("utf-8") if status == 200 else item["protocol_text"]


def sections(protocol):
    result = {}
    for block in re.split(r"(?m)^## ", protocol)[1:]:
        title, _, body = block.partition("\n")
        title = title.strip()
        if title in {'Материалы встречи', 'Страницы встречи', 'База знаний', 'Действия с итогами'}:
            break
        if title and title not in {'Итоги встречи', 'Итоги встречи на проверку'}:
            if title in result:
                raise ValueError('Заголовки разделов протокола должны быть уникальными.')
            result[title] = body.strip()
    return result


async def _check():
    # The service must still own the target. Publishing no longer waits for identity mappings.
    return


def editable(collective):
    if "canEdit" in collective:
        return collective["canEdit"] is True
    try:
        return int(collective.get("level", 0)) >= int(collective.get("editLevel", 1))
    except (TypeError, ValueError):
        return False


async def _project_collective(key, project, name):
    collectives = await nc.list_collectives(include_readonly=True)
    # Exact project names win; historical numbered aliases are never routing rules.
    for desired in dict.fromkeys((project.casefold(), name.casefold())):
        matches = [c for c in collectives if str(c.get("name", "")).casefold() == desired and editable(c)]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ValueError("Название Wiki проекта неоднозначно. Проверьте разделы Nextcloud.")
    for desired in ("Входящие", "Входящие транскрибатора"):
        existing = [c for c in collectives if c.get("name") == desired and editable(c)]
        if len(existing) == 1:
            return existing[0]
    trash = await nc._json("GET", nc.COLLECTIVES_PATH + "/collectives/trash")
    trashed = trash.get("collectives", []) if isinstance(trash, dict) else []
    occupied = {str(c.get("name", "")).casefold() for c in collectives + trashed}
    for desired in ("Входящие", "Входящие транскрибатора"):
        if desired.casefold() in occupied:
            continue
        return await pw._ensure(key, "folder-inbox", desired, collectives,
            lambda title: nc.create_collective(title, include_owner=False), _check)
    raise ValueError("Нет доступной Wiki проекта или раздела «Входящие». Предоставьте боту право редактирования.")

async def _members(collective, item, key):
    import bitrix_access
    from project_file_access import _shares

    current = {str(m.get("userId") or "") for m in await pw._circle_members(collective)}
    wanted = current | bitrix_access.admin_uids(key[0])
    try:
        wanted.update(await _shares(item["storage_folder"]))
    except Exception as error:
        logging.warning("Project Wiki folder members deferred (%s)", type(error).__name__)
    with store._connect() as db:
        owner = db.execute("SELECT uid FROM identities WHERE telegram_id=? AND status='active'",
                           (item["user_id"],)).fetchone()
    if owner:
        wanted.add(owner[0])
    import access_groups
    if access_groups.current(key[0]) is not None:
        file_members = set(await _shares(item['storage_folder']))
        wanted = await access_groups.wiki_members(collective, item, key, current, file_members)
        if owner:
            wanted.add(owner[0])
    wanted.discard(key[1])
    wanted.discard("")
    synced = await pw._sync_circle_members(collective, *key, -int(collective["id"]), wanted, allow_extras=True)
    if synced and access_groups.current(key[0]) is not None:
        with store._connect() as db:
            for uid in access_groups.wiki_owned(key[0], collective['id']) - wanted:
                db.execute('DELETE FROM access_group_wiki WHERE server=? AND collective_id=? AND uid=?',
                           (key[0], int(collective['id']), uid))


async def _archive_legacy(item, key, target):
    # Historical sections are retained exactly where the user left them.
    return

async def _refresh_index(key, collective):
    pages = await pw._pages(int(collective["id"]))
    root = pw._unique([p for p in pages if p.get("parentId") == 0 and p.get("fileName") == "Readme.md"])
    if not root:
        raise ValueError("Главная страница проекта Wiki не найдена.")
    with store._connect() as db:
        records = db.execute("""SELECT w.title,w.url,m.storage_folder FROM folder_meeting_wiki w
            JOIN materials m ON m.id=w.material_id
            WHERE w.server=? AND w.collective_id=? ORDER BY m.created_at DESC""", (key[0], collective["id"])).fetchall()
    body = INDEX + "\n\n" + ("\n".join(f"- [{markdown_label(r['title'])}]({r['url']})" for r in records)
                              or "Встречи перенесены в другой проект.")
    from meeting_storage import NEW_RECORDINGS_ROOT
    folders=sorted({'/'.join(r['storage_folder'].split('/')[:3]) for r in records if str(r['storage_folder']).startswith(NEW_RECORDINGS_ROOT+'/')})
    navigation=[]
    for folder in folders:
        try:
            link=await folder_link(folder)
            if link:navigation.append(f"- [Папка проекта «{markdown_label(folder.rsplit('/',1)[-1])}»]({link})")
        except Exception as error:
            logging.warning('Project Wiki folder link deferred (%s)',type(error).__name__)
    if navigation:body=INDEX+'\n\n'+'\n'.join(navigation)+body[len(INDEX):]
    await pw._write(target(key, collective, root), body, INDEX, _check)


async def _write_edited_meeting(target, project, children, files):
    """Preserve the organiser's edits; refresh only navigation and project metadata."""
    snap = await pw.summary.wiki_snapshot(target["entry"])
    text = re.sub(r"(?m)^Проект: \*\*[^\n]*\*\*", lambda _: f"Проект: **{markdown_label(project)}**", snap["text"])
    for label, lines in (("Страницы встречи", children), ("Материалы встречи", files)):
        section = "## " + label + "\n\n" + "\n".join(lines) + "\n\n"
        pattern = r"(?ms)^## " + re.escape(label) + r"\s*\n.*?(?=^## |\Z)"
        text = re.sub(pattern, lambda _: section, text, count=1) if re.search(pattern, text) else text.rstrip() + "\n\n" + section
    if text != snap["text"]:
        pw.recordings.save_block(target, snap["text"], pending=text,
            before=pw.recordings._hash(snap["text"]), after=pw.recordings._hash(text))
        await nc._request("PUT", snap["path"], data=text.encode(), extra_headers={
            "If-Match": snap["version"], "Content-Type": "text/markdown; charset=utf-8"}, expected=(200, 204))
        if (await pw.summary.wiki_snapshot(target["entry"]))["text"] != text:
            raise ValueError("Правки Wiki пока не подтверждены.")
    pw.recordings.save_block(target, text)


async def synchronize_one(item):
    return None


async def synchronize_all(allowed):
    return None


async def review_document_link(item):
    import protocol_storage
    from bitrix_notifications import EDITOR_FILE
    with identity.service_scope():
        folder = protocol_storage.info(item)["folder"]
        props = await nc._file_properties(folder, EDITOR_FILE)
        if not props and item.get("protocol_text"):
            from bitrix_notifications import review_markdown
            sources = {f["label"]: f["url"] for f in await nc.material_sources(item) if f.get("url")}
            path = "/remote.php/dav/files/" + quote(identity.credentials().uid, safe="") + "/" + nc._safe_path(folder, EDITOR_FILE)
            await nc._request("PUT", path, data=review_markdown(item["protocol_text"], sources).encode(),
                extra_headers={"If-None-Match": "*", "Content-Type": "text/markdown; charset=utf-8"}, expected=(201, 412))
            props = await nc._file_properties(folder, EDITOR_FILE)
        ident = props.get("{http://owncloud.org/ns}fileid") if props else None
        if ident is not None and re.fullmatch(r"[0-9]+", ident.text or ""):
            return nc.file_browser_url(ident.text)
    return None
