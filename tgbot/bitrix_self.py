"""Opt-in recording commands in the Transcriber account's self-dialog."""
import asyncio
import logging
import json
import os
from pathlib import Path
from urllib.parse import urlsplit, urljoin
import re
import secrets
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import aiohttp

import bitrix_schedule as schedule
from bitrix_notifications import api
import identity
import telemost_jobs as jobs
import workflow_store as store

TARGET = str(schedule.OWNER)
RECEIPT = "bitrix:self:"
PARTICIPANT_PROMPT = (
    '[b]Участники встречи[/b]\n'
    'Напишите имена и фамилии через точку с запятой.\n\n'
    'Пример: Александр Шелягин; Иван Петров\n'
    'Если участник один: Александр Шелягин\n\n'
    'Используйте имена сотрудников, как в Битрикс24. '
    '«Транскрибатора» добавлять не нужно.')


def default_title():
    return 'Встреча — '+datetime.now(ZoneInfo('Europe/Moscow')).strftime('%d.%m.%Y')


def menu_buttons():
    from bitrix_simple import menu_buttons as buttons
    return buttons()


def initialize():
    with store._connect() as db:
        db.execute("CREATE TABLE IF NOT EXISTS bitrix_self_cursor (id INTEGER PRIMARY KEY, offset INTEGER NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS bitrix_self_messages (message_id INTEGER PRIMARY KEY, created INTEGER NOT NULL)")
        db.execute("""CREATE TABLE IF NOT EXISTS bitrix_self_drafts (
            token TEXT PRIMARY KEY, event_id INTEGER NOT NULL UNIQUE, title TEXT NOT NULL,
            url TEXT NOT NULL, backup TEXT NOT NULL, created INTEGER NOT NULL,
            last_status TEXT NOT NULL DEFAULT '')""")
        columns = {row[1] for row in db.execute("PRAGMA table_info(bitrix_self_drafts)")}
        if "status_message_id" not in columns:
            db.execute("ALTER TABLE bitrix_self_drafts ADD COLUMN status_message_id INTEGER")
        if "dialog_id" not in columns:
            db.execute(f"ALTER TABLE bitrix_self_drafts ADD COLUMN dialog_id TEXT NOT NULL DEFAULT '{schedule.OWNER}'")
        if "material_id" not in columns:
            db.execute("ALTER TABLE bitrix_self_drafts ADD COLUMN material_id TEXT")
        db.execute("""CREATE TABLE IF NOT EXISTS bitrix_meeting_edits(
            author TEXT PRIMARY KEY, token TEXT NOT NULL, field TEXT NOT NULL)""")
        db.execute('''CREATE TABLE IF NOT EXISTS bitrix_meeting_buttons(
            author TEXT NOT NULL, text TEXT NOT NULL, token TEXT NOT NULL, field TEXT NOT NULL,
            PRIMARY KEY(author,text))''')
        db.execute('''CREATE TABLE IF NOT EXISTS bitrix_meeting_projects(
            material_id TEXT PRIMARY KEY, board_id INTEGER NOT NULL, project_name TEXT NOT NULL,server TEXT NOT NULL)''')
        db.execute('''CREATE TABLE IF NOT EXISTS bitrix_file_inbox(
            event_id INTEGER PRIMARY KEY, author TEXT NOT NULL,event_json TEXT NOT NULL,state TEXT NOT NULL)''')
        db.execute("UPDATE bitrix_file_inbox SET state='pending' WHERE state='processing'")
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if {'bitrix_recording_events','telemost_inputs','telemost_jobs'} <= tables:
            # Promote only known recent self-dialog recordings; do not replay old notices.
            db.execute(f"""UPDATE bitrix_recording_events SET creator_id='{schedule.OWNER}',attendees_json='["{schedule.OWNER}"]',notify_state='pending'
                WHERE creator_id='' AND notify_state='legacy' AND material_id IN
                (SELECT j.material_id FROM bitrix_self_drafts d
                 JOIN telemost_inputs i ON i.receipt_key=? || d.token
                 JOIN telemost_jobs j ON j.id=i.run_id WHERE d.dialog_id='{schedule.OWNER}' AND d.created>?)""",
                (RECEIPT,int(time.time())-86400))
    import bitrix_simple
    bitrix_simple.initialize()


def private_input(event):
    """Accept only incoming private messages to the subscribed service account."""
    if event.get('type') != 'ONIMV2MESSAGEADD':
        return None
    data = event.get('data') or {}
    message, chat = data.get('message') or {}, data.get('chat') or {}
    author = str(message.get('authorId') or '')
    if (chat.get('type') != 'private' or str(chat.get('dialogId')) != author
            or not re.fullmatch(r'[1-9][0-9]{0,17}', author)):
        return None
    return author, str(message.get('text') or '').strip()


def self_text(event):
    if event.get("type") != "ONIMV2MESSAGEADD":
        return ""
    data = event.get("data") or {}
    message, chat = data.get("message") or {}, data.get("chat") or {}
    if (chat.get("type") != "private" or str(chat.get("dialogId")) != TARGET
            or str(message.get("authorId")) != TARGET):
        return ""
    return str(message.get("text") or "").strip()


def claim_message(event):
    message = event["data"]["message"]
    message_id = str(message.get("id") or "")
    if not re.fullmatch(r"[1-9][0-9]{0,17}", message_id):
        return False
    with store._connect() as db:
        return bool(db.execute("INSERT OR IGNORE INTO bitrix_self_messages VALUES(?,?)",
                               (int(message_id), int(time.time()))).rowcount)


async def post(session, base, text, button=None, *, dialog=TARGET):
    fields = {"DIALOG_ID": dialog, "MESSAGE": text, "URL_PREVIEW": "N"}
    if button:
        label, command = button
        fields["KEYBOARD"] = [{"TEXT": label, "ACTION": "SEND", "ACTION_VALUE": command}]
    result = await api(session, base, "im.message.add", fields)
    remember_outgoing(result)
    return result


def remember_outgoing(message_id):
    if re.fullmatch(r'[1-9][0-9]{0,17}',str(message_id)):
        with store._connect() as db:
            db.execute('INSERT OR IGNORE INTO bitrix_self_messages VALUES(?,?)',(int(message_id),int(time.time())))


async def update_card(session, base, token, text, *, keyboard=None, status=""):
    """Keep one durable bot-owned status message per self-dialog recording."""
    saved = draft(token)
    if not saved:
        return False
    # Bitrix rejects {BUTTONS: []} with KEYBOARD_ERROR, including text edits.
    fields = {"MESSAGE": text, "KEYBOARD": keyboard or "N", "URL_PREVIEW": "N"}
    message_id = saved["status_message_id"]
    if message_id == -1:
        # Delivery was not confirmed. Do not duplicate an uncertain POST.
        return False
    if message_id:
        await api(session, base, "im.message.update", {**fields, "MESSAGE_ID": message_id})
    else:
        with store._connect() as db:
            if not db.execute("""UPDATE bitrix_self_drafts SET status_message_id=-1
                WHERE token=? AND status_message_id IS NULL""", (token,)).rowcount:
                return False
        result = await api(session, base, "im.message.add", {**fields, "DIALOG_ID": saved['dialog_id']})
        if not re.fullmatch(r"[1-9][0-9]{0,17}", str(result)):
            raise ValueError("Bitrix did not confirm status card delivery")
        with store._connect() as db:
            db.execute("UPDATE bitrix_self_drafts SET status_message_id=? WHERE token=?",
                       (int(result), token))
        remember_outgoing(result)
    with store._connect() as db:
        db.execute("UPDATE bitrix_self_drafts SET last_status=? WHERE token=?", (status, token))
    return True


def card_title(title):
    return str(title).replace("[", "［").replace("]", "］")

def draft(token):
    with store._connect() as db:
        row = db.execute("SELECT * FROM bitrix_self_drafts WHERE token=?", (token,)).fetchone()
    return dict(row) if row else None


def action_text(token, field, *, label=None):
    """A readable chat command, durably bound to one owned meeting."""
    saved=draft(token)
    if not saved:
        raise ValueError('Встреча не найдена. Откройте актуальную карточку.')
    labels={'название':'Изменить название встречи','проект':'Проект встречи',
            'участники':'Участники встречи','остановить':'Остановить запись встречи'}
    stamp=datetime.fromtimestamp(saved['created'],ZoneInfo('Europe/Moscow')).strftime('%d.%m %H:%M')
    base=f"{label or labels[field]} «{card_title(saved['title'])}» · {stamp}"
    with store._connect() as db:
        text=base
        suffix=2
        while True:
            old=db.execute('SELECT token,field FROM bitrix_meeting_buttons WHERE author=? AND text=?',
                           (saved['dialog_id'],text)).fetchone()
            if old is None:
                db.execute('INSERT INTO bitrix_meeting_buttons VALUES(?,?,?,?)',
                           (saved['dialog_id'],text,token,field))
                return text
            if (old['token'],old['field'])==(token,field):
                return text
            text=f'{base} ({suffix})';suffix+=1


def metadata_buttons(token):
    return []


def token_for_material(material_id,author):
    with store._connect() as db:
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'bitrix_self_drafts' not in tables:
            return None
        row=db.execute('SELECT token FROM bitrix_self_drafts WHERE material_id=? AND dialog_id=?',(material_id,author)).fetchone()
        if not row and {'telemost_inputs','telemost_jobs'} <= tables:
            row=db.execute('''SELECT d.token FROM bitrix_self_drafts d JOIN telemost_inputs i ON i.receipt_key=? || d.token
                JOIN telemost_jobs j ON j.id=i.run_id WHERE j.material_id=? AND d.dialog_id=?''',(RECEIPT,material_id,author)).fetchone()
    return row['token'] if row else None


def readable_review_button(token,button):
    import bitrix_review
    match=bitrix_review.COMMAND.fullmatch(button.get('ACTION_VALUE',''))
    if match:
        action,_,confirmed=match.groups()
        field='review:'+action+(':'+confirmed if confirmed else '')
        return button | {'ACTION_VALUE':action_text(token,field,label=button['TEXT'])}
    return button


def ready_keyboard(token,material_id,link,*,allow_kb=False):
    from bitrix_simple import legacy_keyboard
    return legacy_keyboard(material_id,link)


def project_name(saved, row=None):
    row=row or run_for(saved['token'])
    if row:
        material=(row if row.get('storage_folder') else
                  store.get_material(row['material_id'],row['user_id']) if row.get('material_id') and row.get('user_id') else None)
        if material and material.get('storage_folder'):
            from bookstack_publish import project_for
            project=project_for(material)
            return 'Входящие — проект не выбран' if project=='Входящие' else project
        if row.get('project'):
            return row['project']
    return 'Входящие — проект не выбран'


def card_text(saved, row, status):
    return f"[b]{card_title(saved['title'])}[/b]\n{status}"


async def project_choices(session, base, token, *, offset=0):
    saved=draft(token)
    if not saved:
        return
    projects=sorted(await jobs.nc.list_boards(include_readonly=True),key=lambda p:str(p['title']).casefold())
    offset=max(0,min(offset,(max(1,len(projects))-1)//10*10))
    buttons=[]
    for project in projects[offset:offset+10]:
        label=str(project['title'])
        buttons.extend([{'TYPE':'NEWLINE'},{'TEXT':label,'ACTION':'SEND','ACTION_VALUE':
            action_text(token,'project:'+str(int(project['id'])),label=f'Проект «{card_title(label)}» для встречи')}])
    for page,label in [(offset-10,'← Назад'),(offset+10,'Далее →')]:
        if 0<=page<len(projects):
            buttons.extend([{'TYPE':'NEWLINE'},{'TEXT':label,'ACTION':'SEND','ACTION_VALUE':
                action_text(token,'projects:'+str(page),label='Проекты: '+label)}])
    message=f"[b]Проект встречи «{card_title(saved['title'])}»[/b]\nВыберите проект кнопкой."
    if not projects:
        message+=' Доступных проектов пока нет; запись останется во «Входящих».'
    buttons.extend([{'TYPE':'NEWLINE'},{'TEXT':'К встрече','ACTION':'SEND',
                    'ACTION_VALUE':action_text(token,'card',label='К встрече')}])
    fields={'DIALOG_ID':saved['dialog_id'],'MESSAGE':message,'KEYBOARD':{'BUTTONS':buttons} if buttons else 'N','URL_PREVIEW':'N'}
    remember_outgoing(await api(session,base,'im.message.add',fields))


async def show_card(session,base,token,*,notice=''):
    import bitrix_simple,sys
    return await bitrix_simple.show_card(sys.modules[__name__],session,base,token,notice)


async def show_menu(session,base,author,*,mode='Главное меню',page=0):
    import bitrix_simple,sys
    return await bitrix_simple.show_menu(sys.modules[__name__],session,base,author,mode,page)


async def choose_project(session, base, user, author, token, board_id):
    import meeting_storage
    saved=draft(token)
    row=run_for(token)
    if not saved or saved['dialog_id']!=author or not row or row['user_id']!=user:
        return
    board=next((p for p in await meeting_storage.recording_projects() if int(p['id'])==board_id),None)
    if not board:
        raise ValueError('Проект недоступен. Откройте список заново.')
    material=store.get_material(row['material_id'],user)
    if material.get('recording_name'):
        await meeting_storage.move_recording_to_project(row['material_id'],user,board_id,publication_author=author)
    credential=identity.credentials()
    with store._connect() as db:
        db.execute('INSERT OR REPLACE INTO bitrix_meeting_projects VALUES(?,?,?,?)',
                   (row['material_id'],0,str(board['title']),credential.base.rstrip('/')))
        db.execute('UPDATE telemost_jobs SET board_id=?,project=? WHERE material_id=?',
                   (0,str(board['title']),row['material_id']))
        db.execute('UPDATE bitrix_recording_events SET project_hint=? WHERE material_id=?',(str(board['title']),row['material_id']))
        db.execute('DELETE FROM bitrix_meeting_edits WHERE author=?',(author,))
        db.execute("UPDATE bitrix_self_drafts SET last_status='' WHERE token=?",(token,))
        db.execute("UPDATE bitrix_recording_events SET notify_state='pending' WHERE material_id=? AND notify_state='sent'",(row['material_id'],))
    await show_card(session,base,token,notice='Проект выбран: '+card_title(str(board['title'])))


def run_for(token):
    saved = draft(token)
    with store._connect() as db:
        row = db.execute("""SELECT j.*,m.status AS material_status,m.protocol_text,m.generation_state
            FROM telemost_inputs i JOIN telemost_jobs j ON j.id=i.run_id
            LEFT JOIN materials m ON m.id=j.material_id WHERE i.receipt_key=?""", (RECEIPT + token,)).fetchone()
        if not row and saved and saved['material_id']:
            row = db.execute("""SELECT j.*,m.status AS material_status,m.protocol_text,m.generation_state
                FROM telemost_jobs j JOIN materials m ON m.id=j.material_id
                WHERE j.material_id=?""", (saved['material_id'],)).fetchone()
        if not row and saved and saved['material_id']:
            uploaded = db.execute("""SELECT m.id AS material_id,m.user_id,m.status AS material_status,
                m.protocol_text,m.generation_state,j.state AS media_state FROM materials m
                JOIN media_jobs j ON j.material_id=m.id WHERE m.id=?""", (saved['material_id'],)).fetchone()
            if uploaded:
                return dict(uploaded) | {'id': 'upload:' + uploaded['material_id'],
                                         'state': ('failed' if uploaded['media_state']=='failed' else
                                                   'done' if uploaded['media_state']=='done' else 'uploaded'),
                                         'failure': 'browser'}
    return dict(row) if row else None


def bind_calendar_recording(recording, title, url, meeting):
    """Expose a calendar recording only in its organiser's personal navigation."""
    author = str(meeting.get('creator_id') or '')
    if not re.fullmatch(r'[1-9][0-9]{0,17}', author):
        return None
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        existing = db.execute('SELECT token,dialog_id FROM bitrix_self_drafts WHERE material_id=?',
                              (recording['material_id'],)).fetchone()
        if existing:
            return existing['token'] if existing['dialog_id']==author else None
        token=secrets.token_hex(12)
        # Synthetic negative namespace: unrelated to IM incoming event IDs.
        event_id=-(secrets.randbits(62)+1)
        db.execute('''INSERT INTO bitrix_self_drafts
            (token,event_id,title,url,backup,created,dialog_id,material_id) VALUES(?,?,?,?,?,?,?,?)''',
            (token,event_id,title or default_title(),url,meeting.get('backup',''),
             int(recording['created']),author,recording['material_id']))
    return token


async def handle(session, base, user, event_id, text, *, message_id=None, author=TARGET):
    import bitrix_simple,sys
    return await bitrix_simple.handle(sys.modules[__name__],session,base,user,event_id,text,message_id,author)


async def save_edit(session, base, user, author, editing, text):
    saved = draft(editing['token'])
    row = run_for(editing['token'])
    if not saved or saved['dialog_id'] != author or not row or not text.strip() or len(text)>1000:
        return
    field = editing['field']
    if field == 'участники':
        people = [str(author)]
        labels={str(author):'Создатель встречи',TARGET:'Транскрибатор'}
        for entered in text.split(';'):
            entered = ' '.join(entered.split())
            names = entered.split()
            if entered.casefold()=='транскрибатор':
                people.append(TARGET)
                continue
            if len(names)<2:
                await post(session,base,'Укажите имя и фамилию сотрудника, например: Александр Шелягин.',dialog=author)
                return
            found = await api(session,base,'im.search.user.list',{'FIND':entered,'LIMIT':50,'OFFSET':0})
            if isinstance(found,dict):
                found=list(found.values())
            if not isinstance(found,list) or len(found)>=50:
                await post(session,base,'Уточните полное имя сотрудника: результатов слишком много.',dialog=author)
                return
            exact = [str(p['id']) for p in found if ' '.join(str(p.get('name','')).casefold().split()) == entered.casefold()
                     and p.get('active',True) not in (False,'N') and not p.get('bot')]
            if len(exact)!=1:
                await post(session,base,'Не удалось однозначно найти участника. Уточните имя и фамилию.',dialog=author)
                return
            people.extend(exact)
            labels[exact[0]]=entered
        with store._connect() as db:
            db.execute('UPDATE bitrix_recording_events SET attendees_json=? WHERE material_id=?',
                       (json.dumps(sorted(set(people))),row['material_id']))
    elif field == 'название':
        title = ' '.join(text.split())[:160]
        if not title or any(c in title for c in '\r\n\x00'):
            raise ValueError('Напишите короткое название встречи одной строкой.')
        import meeting_storage
        await meeting_storage.rename_recording_folder(row['material_id'],user,title)
        with store._connect() as db:
            db.execute("UPDATE bitrix_self_drafts SET title=?,last_status='' WHERE token=?",(title,saved['token']))
            source=title if str(row.get('id','')).startswith('upload:') else 'Телемост · '+title
            db.execute('UPDATE materials SET source_name=?,updated_at=? WHERE id=?',(source,int(time.time()),row['material_id']))
            db.execute("UPDATE bitrix_recording_events SET notify_state='pending' WHERE material_id=? AND notify_state='sent'",(row['material_id'],))
    else:
        import meeting_storage
        board,_ = await jobs.project_from_title('',text.strip())
        if not board:
            await post(session,base,'Проект не найден в справочнике. Уточните название.',dialog=author)
            return
        await choose_project(session,base,user,author,saved['token'],int(board['id']))
        return
    with store._connect() as db:
        db.execute('DELETE FROM bitrix_meeting_edits WHERE author=?',(author,))
    if field=='участники':
        humans=sorted(set(people)-{TARGET})
        confirmation=('[b]Участники обновлены[/b]\n'+'\n'.join('• '+labels[uid] for uid in humans)
                      +'\n\nСлужебная учётка: Транскрибатор. Копия протокола ей не рассылается.'
                      if humans else '[b]Участники обновлены[/b]\nТестовый получатель: Транскрибатор.')
    else:
        confirmation='Изменения сохранены.'
    if field=='название':
        await show_card(session,base,saved['token'],notice='Название сохранено.')
    else:
        await post(session,base,confirmation,dialog=author)


async def start_recording(session, base, user, token, saved):
    try:
        await jobs.auto_start(user, saved["url"], RECEIPT + token, title=saved["title"],
            bitrix_meeting={"event_id": "self:" + str(saved["event_id"]), "occurrence": "",
                            "project": saved.get('project',''), "backup": saved["backup"],
                            "creator_id": saved.get('dialog_id',TARGET),
                            "attendees": [saved.get('dialog_id',TARGET)], "self_chat": True})
    except ValueError as error:
        await post(session, base, f"Запись не запустилась. {error}",dialog=saved.get('dialog_id',TARGET))


async def refresh_statuses(session, base):
    import bitrix_simple,sys
    return await bitrix_simple.refresh(sys.modules[__name__],session,base)


async def receive_files(session, base, user, event, author):
    """Import audio/video into the same durable local-upload queue as web uploads."""
    message = event['data']['message']
    params = message.get('params') or {}
    if not isinstance(params, dict) or not (params.get('FILE_ID') or params.get('fileId')):
        return False
    mid = int(message['id'])
    history = await api(session,base,'im.dialog.messages.get',
                        {'DIALOG_ID':author,'LAST_ID':mid+1,'LIMIT':1})
    exact = next((m for m in history.get('messages',[]) if str(m.get('id'))==str(mid)
                  and str(m.get('author_id'))==author),None)
    if not exact:
        raise ValueError('Message attachment ownership not confirmed')
    file_ids = (exact.get('params') or {}).get('FILE_ID',[])
    if not isinstance(file_ids,list) or len(file_ids)!=1:
        await post(session,base,'Пришлите один аудио- или видеофайл в сообщении.',dialog=author)
        return True
    files=history.get('files',[])
    if isinstance(files,dict):
        files=list(files.values())
    info=next((f for f in files if str(f.get('id'))==str(file_ids[0])
               and str(f.get('authorId'))==author),None)
    if not info:
        raise ValueError('File metadata not confirmed')
    filename = Path(str(info.get('name',''))).name
    if Path(filename).suffix.lower() not in {'.mp3','.mp4','.m4a','.wav','.ogg','.opus','.webm','.mov','.mkv','.aac'}:
        await post(session,base,'Прикрепите аудио или видео: MP3, M4A, WAV, OGG, MP4, MOV, MKV, WEBM.',dialog=author)
        return True
    size = int(info.get('size') or 0)
    maximum = int(os.getenv('MAX_MEDIA_BYTES',str(500*1024*1024)))
    if not 0<size<=maximum:
        raise ValueError('Media size exceeds configured limit')
    import miniapp_uploads as uploads
    import automatic_summary
    import media_jobs
    key = f'bitrix:file:{mid}'
    old = media_jobs.by_submission_key(user,key)
    if old:
        return True
    uploads.root().mkdir(parents=True,exist_ok=True,mode=0o700)
    path = uploads.root()/secrets.token_hex(32)
    try:
        download=await api(session,base,'im.v2.File.download',{'dialogId':author,'fileId':int(file_ids[0])})
        url = str(download.get('downloadUrl') or '')
        for _ in range(4):
            parts = urlsplit(url)
            if parts.scheme!='https' or parts.netloc!=schedule.PORTAL:
                raise ValueError('Untrusted media download host')
            async with session.get(url,allow_redirects=False,timeout=aiohttp.ClientTimeout(total=600)) as response:
                if response.status in (301,302,303,307,308):
                    url = urljoin(url,response.headers.get('Location',''))
                    continue
                if response.status!=200:
                    raise ValueError('Media download unavailable')
                count=0
                with path.open('xb') as output:
                    path.chmod(0o600)
                    async for chunk in response.content.iter_chunked(65536):
                        count+=len(chunk)
                        if count>size or count>maximum:
                            raise ValueError('Downloaded size mismatch')
                        output.write(chunk)
                if count!=size:
                    raise ValueError('Downloaded file is incomplete')
                break
        if not path.is_file():
            raise ValueError('Download redirects exceeded')
        token=secrets.token_hex(12)
        title=' '.join(str(message.get('text') or '').split())[:160] or Path(filename).stem
        with store._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            job,_ = uploads.enqueue(user,key,filename,size,path,connection=db)
            db.execute('UPDATE materials SET source_name=? WHERE id=?',(title,job['material_id']))
            db.execute('''INSERT INTO bitrix_self_drafts
                (token,event_id,title,url,backup,created,dialog_id,material_id) VALUES(?,?,?,'','',?,?,?)''',
                (token,int(event['eventId']),title,int(time.time()),author,job['material_id']))
            db.execute('''INSERT INTO bitrix_recording_events
                (material_id,event_id,occurrence,project_hint,attendees_json,creator_id,notify_state)
                VALUES(?,?,'','',?,?,'pending')''',
                (job['material_id'],'upload:'+str(mid),json.dumps([author]),author))
        automatic_summary.enroll(job['material_id'])
        await update_card(session,base,token,f'[b]{card_title(title)}[/b]\nФайл принят. Распознаю речь.',status='upload_accepted')
    except BaseException:
        if not media_jobs.by_submission_key(user,key):
            path.unlink(missing_ok=True)
        raise
    return True


async def poll(session, base, user):
    import bitrix_simple
    bitrix_simple.initialize()
    import bitrix_review

    with store._connect() as db:
        cursor = db.execute("SELECT offset FROM bitrix_self_cursor WHERE id=1").fetchone()
    result = await api(session, base, "im.v2.Event.get", {"limit": 100, **({"offset": cursor[0]} if cursor else {})})
    events = sorted((result or {}).get("events") or [], key=lambda event: int(event["eventId"]))
    # The first read discards existing messages from the earlier manual test.
    if cursor:
        for event in events:
            if command := bitrix_review.private_command(event):
                if claim_message(event):
                    await show_menu(session,base,command[0])
            elif (incoming := private_input(event)) and claim_message(event):
                author,text = incoming
                try:
                    params=event['data']['message'].get('params') or {}
                    if isinstance(params,dict) and (params.get('FILE_ID') or params.get('fileId')):
                        await post(session,base,'Загрузите аудио или видео через сайт транскрибатора. Здесь можно запустить запись по ссылке на Телемост.',dialog=author)
                    else:
                        await handle(session, base, user, int(event["eventId"]), text,
                                     message_id=event["data"]["message"]["id"],author=author)
                except (ValueError,identity.IdentityError):
                    await post(session,base,'Не удалось начать запись. Пришлите ссылку на Телемост; готовые файлы загружайте через сайт.',dialog=author)
    if events or not cursor:
        offset = int(events[-1]["eventId"]) + 1 if events else 1
        with store._connect() as db:
            db.execute("INSERT OR REPLACE INTO bitrix_self_cursor VALUES(1,?)", (offset,))
    await refresh_statuses(session, base)


async def serve_files(allowed):
    """Large downloads do not block incoming stop commands or status updates."""
    while True:
        try:
            profile=schedule._profile()
            user=int(profile['user'])
            if user in allowed():
                with store._connect() as db:
                    job=db.execute("SELECT * FROM bitrix_file_inbox WHERE state='pending' ORDER BY event_id LIMIT 1").fetchone()
                    if job:
                        db.execute("UPDATE bitrix_file_inbox SET state='processing' WHERE event_id=?",(job['event_id'],))
                if job:
                    with identity.acting_as(user):
                        base=schedule._endpoint(profile['url']).rsplit('/',1)[0]
                        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
                            state='done'
                            try:
                                await receive_files(session,base,user,json.loads(job['event_json']),job['author'])
                            except asyncio.CancelledError:
                                state='pending'
                                raise
                            except Exception as error:
                                state='failed'
                                logging.warning('Bitrix media import failed (%s)',type(error).__name__)
                                await post(session,base,'Не удалось получить запись. Пришлите аудио- или видеофайл ещё раз.',dialog=job['author'])
                            finally:
                                with store._connect() as db:
                                    db.execute("""UPDATE bitrix_file_inbox SET state=?,
                                        event_json=CASE WHEN ?='pending' THEN event_json ELSE '' END WHERE event_id=?""",
                                        (state,state,job['event_id']))
                    continue
        except Exception as error:
            logging.warning('Bitrix file worker deferred (%s)',type(error).__name__)
        await asyncio.sleep(3)


async def serve(allowed):
    from admin_login import admins

    while True:
        try:
            profile = schedule._profile()
            user = int(profile["user"])
            if user in allowed() and user in admins():
                with identity.acting_as(user):
                    if schedule._matches(profile, user, identity.credentials()):
                        base = schedule._endpoint(profile["url"]).rsplit("/", 1)[0]
                        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as session:
                            await poll(session, base, user)
        except Exception as exc:
            logging.warning("Bitrix self-dialog poll deferred (%s)", type(exc).__name__)
        await asyncio.sleep(5)
