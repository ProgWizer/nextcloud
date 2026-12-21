"""Preview edits from Nextcloud and deliver once per action and recipient."""
import hashlib
import json
import logging
import re
from urllib.parse import quote

import aiohttp

import bitrix_access
import bitrix_notifications as notices
import bitrix_schedule as schedule
import identity
import nextcloud_objects as nc
import workflow_store as store
import bookstack_access
from bitrix_format import markdown

ACTIONS = {"kb": "Выгрузить в базу знаний", "summary": "Уведомить участников"}
COMMAND = re.compile(r"/итоги (kb|summary|tasks) ([A-Za-z0-9_-]{12})(?: ([a-f0-9]{24}))?")


def action_button(label, command):
    return {"TEXT": label, "ACTION": "SEND", "ACTION_VALUE": command}


def keyboard(material_id, link, *, allow_kb=False):
    buttons = [{"TEXT": "Открыть встречу в Nextcloud", "LINK": link}]
    for action, label in ACTIONS.items():
        if action=='kb' and not allow_kb:
            continue
        buttons.extend([{"TYPE": "NEWLINE"}, action_button(label, f"/итоги {action} {material_id}")])
    return {"BUTTONS": buttons}


def private_command(event):
    if event.get("type") != "ONIMV2MESSAGEADD":
        return None
    data = event.get("data") or {}
    message, chat = data.get("message") or {}, data.get("chat") or {}
    author = str(message.get("authorId") or "")
    if (chat.get("type") != "private" or str(chat.get("dialogId")) != author
            or not re.fullmatch(r"[1-9][0-9]{0,17}", author)):
        return None
    command = COMMAND.fullmatch(str(message.get("text") or "").strip())
    return (author, *command.groups()) if command else None


async def review_data(author, material_id, *, allow_admin=False):
    from project_file_access import _shares

    with store._connect() as db:
        row = db.execute("""SELECT m.*, p.folder AS review_folder, e.creator_id, e.attendees_json
            FROM materials m JOIN bitrix_recording_events e ON e.material_id=m.id
            JOIN meeting_protocol_files p ON p.material_id=m.id AND p.user_id=m.user_id
            WHERE m.id=? AND (e.creator_id=? OR ?=1) AND e.notify_state='sent'
            AND m.generation_state='done' AND m.cloud_saved=1 AND p.status='saved'""",
                         (material_id, author, int(allow_admin))).fetchone()
    if not row or not bitrix_access.private_folder(row["storage_folder"]):
        return None
    folder = row["review_folder"]
    if not (folder == row["storage_folder"] or folder.startswith(row["storage_folder"] + "/")):
        return None
    with identity.service_scope():
        credential = identity.credentials()
        path = f"/remote.php/dav/files/{quote(credential.uid, safe='')}/{nc._safe_path(folder, notices.EDITOR_FILE)}"
        _, content = await nc._request("GET", path, response_limit=65536)
    import folder_wiki
    return dict(row), await folder_wiki.reviewed_text(dict(row))


def meeting_recipients(row):
    owner = str(schedule.OWNER)
    attendees = sorted(set(json.loads(row["attendees_json"] or "[]")) - {owner})
    if not attendees and row.get("creator_id") == owner:
        attendees = [owner]
    if not attendees or any(not re.fullmatch(r"[1-9][0-9]{0,17}", uid) for uid in attendees):
        raise ValueError("Для встречи не подтверждён список участников Битрикс24.")
    return attendees


def delivery_plan(row, content, action, names=None):
    attendees = meeting_recipients(row)
    names = names or {}
    sections = {}
    for section in re.split(r"(?m)^## ", content):
        title, _, body = section.partition("\n")
        title = title.strip()
        if title in sections:
            raise ValueError("Заголовки разделов в документе должны быть уникальными.")
        sections[title] = body.strip()
    heading = row["source_name"].removeprefix("Телемост · ")
    if action == "summary":
        summary = sections.get("Краткие итоги", "")
        if not summary:
            raise ValueError("Заполните раздел «Краткие итоги» в Nextcloud.")
        decisions = sections.get("Решения")
        body = f"Итоги встречи «{heading}»\n\n{summary}"
        if decisions:
            body += f"\n\nРешения\n{decisions}"
        for section in ('Задачи встречи', 'Нерешённые вопросы', 'Открытые вопросы'):
            if sections.get(section):
                body += f'\n\n{section}\n{sections[section]}'
        return {uid: body for uid in attendees}

    grouped = {}
    intro, *blocks = re.split(r"(?m)^### ", sections.get("Задачи встречи", ""))
    if intro.strip() and blocks:
        raise ValueError("Оформите каждое поручение отдельным заголовком третьего уровня.")
    for block in blocks:
        assignment = r"(?m)^(?:[-*+] )?Исполнитель:[ \t]*([^\n]*)\n?"
        assignments = re.findall(assignment, block)
        if len(assignments) != 1 or not assignments[0].strip():
            raise ValueError("Укажите имя исполнителя в каждом поручении в Nextcloud.")
        entered = " ".join(assignments[0].casefold().split())
        matches = [uid for uid in attendees if " ".join(names.get(uid, "").casefold().split()) == entered]
        if entered in attendees:
            matches = [entered]  # Older drafts used an explicit participant ID.
        if len(matches) != 1:
            raise ValueError("Не удалось однозначно определить исполнителя. Сверьте имя с участниками встречи в Битрикс24.")
        grouped.setdefault(matches[0], []).append(re.sub(assignment, "", block).strip())
    if not grouped:
        raise ValueError("В разделе «Задачи встречи» нет поручений для рассылки.")
    return {uid: f"Ваши задачи по встрече «{heading}»\n\n" + "\n\n".join(blocks)
            for uid, blocks in sorted(grouped.items())}


def fingerprint(plan):
    return hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()[:24]


def claim(material_id, action, recipient):
    with store._connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS bitrix_review_dispatch (
            material_id TEXT NOT NULL, action TEXT NOT NULL, recipient TEXT NOT NULL, state TEXT NOT NULL,
            PRIMARY KEY (material_id, action, recipient))""")
        return db.execute("INSERT OR IGNORE INTO bitrix_review_dispatch VALUES(?,?,?,'sending')",
                          (material_id, action, recipient)).rowcount == 1


async def deliver(material_id, action, plan):
    profile = schedule._profile()
    base = schedule._endpoint(profile["url"]).rsplit("/", 1)[0]
    counts = dict(sent=0, skipped=0, uncertain=0)
    counts['recipients']={state:[] for state in ('sent','skipped','uncertain')}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as session:
        account = await notices.api(session, base, "profile", {})
        if not isinstance(account, dict) or str(account.get("ID")) != str(schedule.OWNER):
            raise ValueError("Не подтверждена учётная запись «Транскрибатор».")
        for recipient, body in plan.items():
            if not claim(material_id, action, recipient):
                with store._connect() as db:
                    old=db.execute('SELECT state FROM bitrix_review_dispatch WHERE material_id=? AND action=? AND recipient=?',
                                   (material_id,action,recipient)).fetchone()
                state='skipped' if old and old['state']=='sent' else 'uncertain'
                counts[state]+=1
                counts['recipients'][state].append(recipient)
                continue
            state = "uncertain"
            try:
                result = await notices.api(session, base, "im.message.add", {
                    "DIALOG_ID": recipient, "MESSAGE": body, "URL_PREVIEW": "N",
                })
                if re.fullmatch(r"[1-9][0-9]{0,17}", str(result)):
                    state = "sent"
            except Exception as error:
                logging.warning("Bitrix review delivery unconfirmed (%s)", type(error).__name__)
            with store._connect() as db:
                db.execute("""UPDATE bitrix_review_dispatch SET state=?
                    WHERE material_id=? AND action=? AND recipient=?""",
                           (state, material_id, action, recipient))
            counts[state] += 1
            counts['recipients'][state].append(recipient)
    return counts


def delivery_result(counts, names=None):
    if names is not None and 'recipients' in counts:
        sections=[]
        for state,title in [('sent','Протокол отправлен:'),('skipped','Протокол уже отправлен ранее:'),
                            ('uncertain','Не удалось подтвердить доставку:')]:
            recipients=counts['recipients'][state]
            if recipients:
                sections.append(title+'\n'+'\n'.join('• '+names.get(uid,'Участник встречи') for uid in recipients))
        if counts['uncertain']:
            sections.append('Проверьте чаты перед повторной отправкой.')
        return '\n\n'.join(sections)
    if counts['uncertain']:
        return (f"Протокол отправлен получателям: {counts['sent']}.\n" if counts['sent'] else '') + (
            f"Не удалось подтвердить доставку получателям: {counts['uncertain']}. Проверьте чаты перед повторной отправкой.")
    if counts['sent']:
        return 'Протокол отправлен.' + (' Остальные получатели уже получили его ранее.' if counts['skipped'] else '')
    return 'Этот протокол уже отправлен. Повторных сообщений не отправлял.'


async def recipient_names(session, base, recipients):
    ids = list(recipients)
    names = {}
    for offset in range(0, len(ids), 50):
        batch = ids[offset:offset + 50]
        users = await notices.api(session, base, "im.user.list.get", {
            "ID": [int(uid) for uid in batch], "RESULT_TYPE": "array",
        })
        if isinstance(users,dict):
            users=list(users.values())
        for user in users or []:
            uid = str(user.get("id", ""))
            name = " ".join(str(user.get("name") or "").split())
            if uid in batch and name:
                names[uid] = name.replace("[", "［").replace("]", "］")
    return names


async def handle(session, base, author, action, material_id, confirmed=None, *, message_id=None):
    async def post(text, *, button=None):
        fields = {"DIALOG_ID": author, "MESSAGE": text, "URL_PREVIEW": "N","KEYBOARD":"N"}
        if button:
            import bitrix_self
            token=bitrix_self.token_for_material(material_id,author)
            if token:
                button=bitrix_self.readable_review_button(token,button)
            fields["KEYBOARD"] = {"BUTTONS": [button]}
        if author == str(schedule.OWNER) and re.fullmatch(r"[1-9][0-9]{0,17}", str(message_id)):
            try:
                await notices.api(session, base, "im.message.update",
                                  {**fields, "MESSAGE_ID": int(message_id)})
                return
            except notices.ChatUnavailable:
                logging.info("Bitrix self-review command could not be replaced")
        await notices.api(session, base, "im.message.add", fields)
    try:
        if action=='tasks':
            await post('Рассылка персональных задач пока отключена. Поручения входят в общий протокол.')
            return
        if action=='kb':
            await bookstack_access.require_admin(author, material_id=material_id)
        loaded = await review_data(author, material_id,allow_admin=action=='kb')
        if loaded is None:
            return
        row, content = loaded
        if action == "kb":
            import bookstack_publish as bookstack

            config = await bookstack.prepare_destination(material_id, row)
            title, body = bookstack.content_for(row, content)
            digest = bookstack.digest_for(title, body, config)
            if confirmed == digest:
                link = await bookstack.publish(material_id, title, body, config, digest, author=author)
                await post(f"Итоги встречи опубликованы.\n[url={link}]Открыть в BookStack[/url]")
                return
            warning = "Итоги или место публикации изменились. Проверьте свежий предпросмотр.\n\n" if confirmed else ""
            preview = (f"{warning}[b]Выгрузка в книгу «{bookstack.BOOK}»[/b]\n"
                       f"Глава: {config.get('project_name') or 'Входящие'}\n"
                       f"{markdown(title)}\n\n{markdown(body)}\n\nЗапись и расшифровки останутся в Nextcloud.")
            if len(preview.encode("utf-16-le")) > 16000:
                raise ValueError("Итоги слишком длинные для предпросмотра. Сократите их в Nextcloud.")
            await post(preview, button=action_button("Подтвердить выгрузку", f"/итоги kb {material_id} {digest}"))
            return
        recipients_for_meeting = meeting_recipients(row)
        self_review = recipients_for_meeting == [str(schedule.OWNER)]
        names = ({str(schedule.OWNER): "Транскрибатор"} if self_review else
                 await recipient_names(session, base, recipients_for_meeting))
        plan = {uid: markdown(body)
                for uid, body in delivery_plan(row, content, action, names).items()}
        if action == "summary":
            from bookstack_publish import published_url

            if link := published_url(material_id):
                plan = {uid: body + f"\n\nБаза знаний: {link}" for uid, body in plan.items()}
        if any(len(body.encode("utf-16-le")) > 6400 for body in plan.values()):
            raise ValueError("Сократите текст рассылки в Nextcloud и откройте предпросмотр заново.")
        digest = fingerprint(plan)
        warning = ""
        if confirmed:
            if digest == confirmed:
                result = await deliver(material_id, action, plan)
                await post(delivery_result(result,names))
                return
            warning = "Документ или получатели изменились. Проверьте свежий предпросмотр.\n\n"
        if self_review:
            recipients = "Получатель теста: Транскрибатор"
        else:
            recipients = "Получатели: " + ", ".join(names.get(uid, "Имя недоступно") for uid in plan)
            recipients += '\n«Транскрибатор» отправляет протокол; копия служебной учётке не рассылается.'
        if action == "summary":
            title, _, body = next(iter(plan.values())).partition("\n\n")
        else:
            title = next(iter(plan.values())).partition("\n\n")[0].removeprefix("Ваши ")
            title = title[:1].upper() + title[1:]
            body = "\n\n".join(names.get(uid, "Имя недоступно") + "\n" + value.partition("\n\n")[2]
                               for uid, value in plan.items())
        preview = f"{warning}[b]{title}[/b]\n{recipients}\n\n{body}"
        if len(preview.encode("utf-16-le")) > 16000:
            raise ValueError("Предпросмотр слишком длинный для одной карточки. Сократите текст в Nextcloud.")
        await post(preview,
                   button=action_button("Подтвердить отправку", f"/итоги {action} {material_id} {digest}"))
    except (ValueError, identity.IdentityError) as error:
        await post(str(error))
    except Exception as error:
        logging.warning("Bitrix review unavailable (%s)", type(error).__name__)
        await post("Действие сейчас недоступно. Проверьте подключение Nextcloud и Битрикс24.")
