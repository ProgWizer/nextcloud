"""Give the Bitrix event creator a private link to review meeting results."""
import logging
import re
from urllib.parse import quote

import aiohttp

import bitrix_access
import bitrix_schedule as schedule
import identity
import nextcloud_objects as nc
import protocol_storage
import workflow_store as store


class ChatUnavailable(ValueError):
    pass


EDITOR_FILE = "Итоги на проверку.md"


def review_markdown(protocol, sources):
    lines = ["# Итоги встречи на проверку", "",
             "Проверьте решения, сроки и поручения. Исправления сохраните в этом документе.", "",
             protocol.strip(), "", "## Материалы встречи", ""]
    for label in ("Оригинальная запись", "Проверенная расшифровка"):
        if link := sources.get(label):
            lines.append(f"- [{label}]({link})")
    lines.extend(["", "После сохранения продолжите работу с итогами на сайте транскрибатора. "
                      "В поручениях указывайте имя и фамилию исполнителя, как в Битрикс24."])
    return "\n".join(lines) + "\n"


async def prepare_review(row, location):
    from project_file_access import _SHARES, _shares

    creator = row["creator_id"]
    if not re.fullmatch(r"[1-9][0-9]{0,17}", creator or ""):
        raise ChatUnavailable("Создатель встречи не определён.")
    uid = await bitrix_access.review_uid(creator)
    folder = location["folder"]
    with identity.service_scope():
        props = await nc._file_properties(folder, EDITOR_FILE)
        credential = identity.credentials()
        path = f"/remote.php/dav/files/{quote(credential.uid, safe='')}/{nc._safe_path(folder, EDITOR_FILE)}"
        if not props:
            files = await nc.material_sources(row)
            sources = {file["label"]: file["url"] for file in files if file["url"]}
            if not all(label in sources for label in ("Оригинальная запись", "Проверенная расшифровка")):
                raise ChatUnavailable("Ссылки на запись и проверенную расшифровку пока не подтверждены.")
            await nc._request("PUT", path, data=review_markdown(row["protocol_text"], sources).encode(),
                              extra_headers={"Content-Type": "text/markdown; charset=utf-8", "If-None-Match": "*"},
                              expected=(201, 412))
            props = await nc._file_properties(folder, EDITOR_FILE)
        else:
            await clean_review_document(path, row["id"])
    file_id = props.get("{http://owncloud.org/ns}fileid")
    if file_id is None or not re.fullmatch(r"[0-9]+", file_id.text or ""):
        raise ChatUnavailable("Не удалось получить ссылку на документ с итогами в Nextcloud.")
    share_path = f"{folder}/{EDITOR_FILE}"
    existing = (await _shares(share_path)).get(uid) if uid else None
    if uid and not existing:
        with identity.service_scope():
            created = await nc._json("POST", _SHARES, json_data={
                "path": "/" + share_path, "shareType": 0, "shareWith": uid, "permissions": 3})
        with store._connect() as db:
            db.execute("INSERT OR REPLACE INTO bitrix_review_editors VALUES(?,?,?)",
                       (row["id"], uid, int(created["id"])))
        existing = (await _shares(share_path)).get(uid)
    if uid and (not existing or int(existing.get("permissions", 0)) & 3 != 3):
        raise ChatUnavailable("Nextcloud не подтвердил право создателя на редактирование итогов.")
    return nc.file_browser_url(file_id.text)


async def clean_review_document(path, material_id):
    _, body, headers = await nc._request("GET", path, response_limit=65536, include_headers=True)
    text = body.decode("utf-8")
    pattern = rf"(?m)^[ \t]*[-*+] \[[^\]\n]+\]\(https://t\.me/[A-Za-z0-9_]+\?start=br_(?:kb|summary|tasks)_{re.escape(material_id)}\)[ \t]*\r?\n?"
    updated = re.sub(pattern, "", text)
    updated = re.sub(r"(?m)^Для рассылки задач укажите ID [^\n]*«Исполнитель»[^\n]*\n?",
                     "В поручениях указывайте имя и фамилию исполнителя, как в Битрикс24.\n", updated)
    if updated == text:
        return
    etag = next((value for name, value in headers.items() if name.lower() == "etag"), None)
    if not etag or not etag.startswith('"'):
        raise ValueError("Nextcloud did not provide a strong document version")
    updated = re.sub(r"(?m)^## Действия с итогами[ \t]*\r?$",
                     "Действия с сохранёнными итогами доступны в личном чате Битрикс24.", updated)
    await nc._request("PUT", path, data=updated.encode(), extra_headers={
        "Content-Type": "text/markdown; charset=utf-8", "If-Match": etag,
    }, expected=(204,))


def transition(material_id, before, after):
    with store._connect() as db:
        return db.execute("""UPDATE bitrix_recording_events SET notify_state=?
            WHERE material_id=? AND notify_state=?""", (after, material_id, before)).rowcount == 1


async def api(session, base, method, params):
    async with session.post(f"{base}/{method}.json", json=params, allow_redirects=False) as response:
        data = await response.json()
        if response.status != 200 or not isinstance(data, dict) or data.get("error"):
            raise ChatUnavailable("Битрикс24 отклонил запрос к чату встречи.")
        return data.get("result")


async def send(session, base, row, link):
    from bitrix_simple import legacy_keyboard as keyboard
    import bookstack_access

    creator = row["creator_id"]
    if not re.fullmatch(r"[1-9][0-9]{0,17}", creator or ""):
        raise ChatUnavailable("Не удалось определить получателя личного сообщения.")
    account = await api(session, base, "profile", {})
    if not isinstance(account, dict) or str(account.get("ID")) != str(schedule.OWNER):
        raise ChatUnavailable("Не удалось подтвердить учётку «Транскрибатор» в Битриксе24.")
    allow_kb=await bookstack_access.allowed(creator,row['id'])
    if not transition(row["id"], "pending", "sending"):
        return
    try:
        title = row.get("source_name", "").removeprefix("Телемост · ").replace("[", "［").replace("]", "］")
        import bitrix_self
        with store._connect() as db:
            available = {value[0] for value in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            direct = None
            if 'bitrix_self_drafts' in available:
                columns = {r[1] for r in db.execute('PRAGMA table_info(bitrix_self_drafts)')}
                if 'material_id' in columns:
                    direct = db.execute('SELECT token FROM bitrix_self_drafts WHERE material_id=? AND dialog_id=?',
                                        (row['id'],creator)).fetchone()
                if not direct and {'telemost_inputs','telemost_jobs'} <= available:
                    direct = db.execute("""SELECT d.token FROM bitrix_self_drafts d
                        JOIN telemost_inputs i ON i.receipt_key=? || d.token
                        JOIN telemost_jobs j ON j.id=i.run_id WHERE j.material_id=?""",
                        (bitrix_self.RECEIPT,row['id'])).fetchone()
        if direct:
            actions=bitrix_self.ready_keyboard(direct['token'],row['id'],link,allow_kb=allow_kb)
            saved=bitrix_self.draft(direct['token'])
            sent = await bitrix_self.update_card(session,base,direct['token'],
                bitrix_self.card_text(saved,row,'Запись завершена. Расшифровка и протокол готовы. Откройте сайт для работы с итогами.'),
                keyboard=actions,status='review_ready')
            if not sent:
                raise ValueError('Recording status card delivery is uncertain')
            import bitrix_simple
            await bitrix_simple.notify(bitrix_self,session,base,saved,'ready','Запись завершена. Расшифровка и протокол готовы. Откройте сайт для работы с итогами.',row['id'])
            transition(row['id'],'sending','sent')
            return
        result = await api(session, base, "im.message.add", {
            "DIALOG_ID": creator,
            "MESSAGE": f"Готовы итоги встречи «{title}»." if title else "Итоги встречи готовы к проверке.",
            "KEYBOARD": keyboard(row["id"], link,allow_kb=allow_kb),
            "URL_PREVIEW": "N",
        })
        if not re.fullmatch(r"[1-9][0-9]{0,17}", str(result)):
            raise ValueError("Bitrix did not confirm delivery")
    except ChatUnavailable:
        transition(row["id"], "sending", "blocked")
        raise
    except Exception:
        transition(row["id"], "sending", "uncertain")
        raise ChatUnavailable("Битрикс24 не подтвердил доставку. Проверьте чат встречи.") from None
    transition(row["id"], "sending", "sent")


async def notify_ready(allowed, bot):
    if not schedule.enabled():
        return
    profile = schedule._profile()
    user = int(profile["user"])
    if user not in allowed():
        return
    with store._connect() as db:
        rows = [dict(row) for row in db.execute("""SELECT m.*, e.event_id, e.occurrence
            , e.creator_id FROM bitrix_recording_events e JOIN materials m ON m.id=e.material_id
            JOIN meeting_protocol_files p ON p.material_id=m.id AND p.user_id=m.user_id
            WHERE m.user_id=? AND e.notify_state='pending' AND m.generation_state='done'
            AND m.cloud_saved=1 AND m.cloud_access=1 AND p.status='saved'
            ORDER BY m.created_at LIMIT 10""", (user,))]
    if not rows:
        return
    base = schedule._endpoint(profile["url"]).rsplit("/", 1)[0]
    with identity.acting_as(user):
        account = await identity.validate_current()
        if not schedule._matches(profile, user, account):
            return
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as session:
            for row in rows:
                try:
                    location = protocol_storage.info(row)
                    if not location["saved"] or not bitrix_access.private_folder(row["storage_folder"]) or not await bitrix_access.sync(row, account.uid):
                        continue
                    await send(session, base, row, await prepare_review(row, location))
                except ChatUnavailable as error:
                    transition(row["id"], "pending", "blocked")
                    await bot.send_message(user, f"Уведомление Битрикс24 · {row['source_name']}\n{error}")
                except Exception as error:
                    logging.warning("Bitrix meeting notification deferred (%s)", type(error).__name__)
