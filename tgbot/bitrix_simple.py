"""Small Bitrix recording interface; editing and publication live on the website."""
import json
import logging
import os
import re
import secrets
import time
from urllib.parse import quote,urlsplit
import workflow_store as store

def website(material_id=None):
    base=os.environ.get('TRANSCRIBER_WEB_URL','https://clerk.example.org').rstrip('/')
    parsed=urlsplit(base)
    if parsed.scheme not in {'http','https'} or not parsed.netloc or any(x in base for x in '[]\r\n'):
        raise ValueError('Не настроен адрес сайта транскрибатора.')
    return base+('/?meeting='+quote(str(material_id),safe='') if material_id else '/')

def menu_buttons():
    return [{'TEXT':'Активные записи','ACTION':'SEND','ACTION_VALUE':'Активные записи','BLOCK':'LINE'}]

def site_button(material_id=None):
    return {'TEXT':'Открыть сайт','LINK':website(material_id),'BLOCK':'LINE'}

def legacy_keyboard(material_id,link,**kwargs):
    return {'BUTTONS':[site_button(material_id),{'TYPE':'NEWLINE'},*menu_buttons()]}

def initialize():
    with store._connect() as db:
        db.execute('''CREATE TABLE IF NOT EXISTS bitrix_simple_notices(
            token TEXT NOT NULL,milestone TEXT NOT NULL,state TEXT NOT NULL,created INTEGER NOT NULL,
            PRIMARY KEY(token,milestone))''')
        db.execute('CREATE TABLE IF NOT EXISTS bitrix_simple_settings(id INTEGER PRIMARY KEY,value TEXT NOT NULL)')
        if not db.execute('SELECT 1 FROM bitrix_simple_settings WHERE id=1').fetchone():
            # Installation never replays completion notifications from the old archive.
            for milestone in ('ended','ready','error'):
                db.execute("INSERT OR IGNORE INTO bitrix_simple_notices SELECT token,?,'legacy',? FROM bitrix_self_drafts",(milestone,int(time.time())))
            db.execute("INSERT INTO bitrix_simple_settings VALUES(1,'installed')")
        if not db.execute('SELECT 1 FROM bitrix_simple_settings WHERE id=2').fetchone():
            db.execute('INSERT INTO bitrix_simple_settings VALUES(2,?)',(str(int(time.time())),))

def help_text():
    return ('[b]Транскрибатор[/b]\nПришлите ссылку на Телемост — бот подключится и начнёт запись.\n\n'
            'Чтобы задать название, напишите его рядом со ссылкой:\n'
            'Планёрка логистики\nhttps://telemost.yandex.ru/j/НОМЕР_ВСТРЕЧИ\n\n'
            'Без названия встреча получит имя «Встреча — дата».\n'
            'Остановить запись можно кнопкой у встречи. Другие идущие записи — «Активные записи».\n'
            'После завершения сообщу о сохранении записи и готовности материалов. '
            'Итоги, участники и BookStack находятся на сайте.')

def title_from(b,text):
    body=re.sub(r'\[/?url(?:=[^\]]+)?\]','',text,flags=re.I)
    body=re.sub(r'^/запись\s*','',body,flags=re.I)
    details=b.schedule.meeting_details(body)
    if not details:return None
    title=re.sub(r'https?://[^\s<>]+','',body)
    title=re.split(r'(?im)^\s*(?:повестка(?: встречи)?|материалы)\s*:',title)[0]
    title=re.sub(r'(?im)^\s*(?:проект|основная|резервная)\s*:.*$','',title)
    explicit=re.search(r'(?im)^\s*название\s*:\s*(.+)$',title)
    title=explicit[1] if explicit else title
    title=' '.join(title.split()).strip(' —-:')[:160] or b.default_title()
    return title,details

def _phase(b,saved,row):
    if row['state'] in {'queued','submitted'}:
        path=b.jobs.directory(b.jobs.spool(),row['id'])
        if (path/'stop.json').exists():return 'Останавливаю запись. Сохраняю файл.','stopping'
        state=b.jobs.read_status(path)
        return b.jobs.PHASES.get(state.get('phase'),'Подключаюсь к встрече.'),'recording'
    if row.get('protocol_text') and row.get('generation_state')=='done':
        return 'Запись завершена. Расшифровка и протокол готовы.\nОткройте сайт, чтобы посмотреть материалы и исправить итоги.','ready'
    failure=row.get('material_failure_stage')
    if row.get('material_status') in {'failed','review','flagged'}:
        reason={'no_speech':'Речь не распознана. Прослушайте сохранённую запись.',
                'transcription':'Не удалось распознать речь. Запись сохранена.',
                'identity':'Не удалось подтвердить доступ к материалам.'}.get(failure,
                'Обработка не завершена. Откройте карточку на сайте: там указана причина и доступны сохранённые материалы.')
        return 'Запись завершена.\n'+reason,'error'
    if row['state']=='failed' and row.get('material_status') not in {'transcribing','checking','saving','passed'}:return b.jobs.REASONS.get(row.get('failure'),'Не удалось записать встречу. Проверьте состояние на сайте.'),'error'
    status=row.get('material_status')
    material=store.get_material(row['material_id'],row['user_id']) if row.get('material_id') and row.get('user_id') else None
    partial=bool(material and material.get('capture_partial'))
    if row.get('generation_state')=='attention':
        return 'Запись сохранена. Не удалось завершить подготовку протокола. Откройте карточку на сайте: там указана причина.','error'
    if status=='passed' and partial and row.get('generation_state')!='generating':
        return 'Запись сохранена. Расшифровка проверена.\nАвтосоздание протокола пропущено. Проверьте конец записи на сайте и нажмите «Создать протокол».','checked'
    if row.get('generation_state')=='generating':label='Расшифровка готова. Готовлю протокол.'
    elif status in {'checking','rechecking','review_queued'}:label='Расшифровка готова. Проверяю текст.'
    elif status=='passed':label='Проверка завершена. Протокол пока не создан.'
    elif status in {'saving','finalizing'}:label='Сохраняю материалы встречи.'
    elif status in {'transcribing','diarizing'}:label='Распознаю речь. Когда материалы будут готовы, пришлю сообщение.'
    else:label='Запись ожидает обработки.'
    return 'Запись завершена и сохранена.\n'+label,'processing'

def phase(b,saved,row):
    text,stage=_phase(b,saved,row)
    material=store.get_material(row['material_id'],row['user_id']) if row.get('material_id') and row.get('user_id') else None
    if material and material.get('capture_partial'):
        reason=material.get('capture_reason')
        note={'call_closed':'Телемост завершил звонок для бота. Неизвестно, продолжалась ли встреча.',
              'removed':'Бота удалили из звонка. Запись заканчивается в момент удаления.',
              'connection_lost':'Связь прервалась. Сохранена запись до обрыва.',
              'connection_gap':'Связь прерывалась. В записи возможны пропуски.',
              'duration_limit':'Достигнут лимит длительности записи.'}.get(reason,'Возможна неполная запись. Проверьте файл на сайте.')
        text+='\n'+note
    return text,stage

def keyboard(b,saved,row):
    buttons=[]
    if row['state'] in {'queued','submitted'} and not (b.jobs.directory(b.jobs.spool(),row['id'])/'stop.json').exists():
        buttons.append({'TEXT':'Остановить запись','ACTION':'SEND','ACTION_VALUE':b.action_text(saved['token'],'остановить')})
    buttons.extend([{'TYPE':'NEWLINE'},*menu_buttons(),{'TYPE':'NEWLINE'},site_button(row.get('material_id'))])
    return {'BUTTONS':buttons}

async def notify(b,session,base,saved,milestone,text,material_id=None):
    initialize()
    with store._connect() as db:
        claimed=db.execute("INSERT OR IGNORE INTO bitrix_simple_notices VALUES(?,?,'sending',?)",(saved['token'],milestone,int(time.time()))).rowcount
    if not claimed:return False
    try:
        result=await b.api(session,base,'im.message.add',{'DIALOG_ID':saved['dialog_id'],
            'MESSAGE':f"[b]{b.card_title(saved['title'])}[/b]\n{text}",
            'KEYBOARD':legacy_keyboard(material_id,None),'URL_PREVIEW':'N'})
        if not re.fullmatch(r'[1-9][0-9]{0,17}',str(result)):raise ValueError('Доставка уведомления не подтверждена.')
        b.remember_outgoing(result)
        with store._connect() as db:db.execute("UPDATE bitrix_simple_notices SET state='sent' WHERE token=? AND milestone=?",(saved['token'],milestone))
        return True
    except BaseException:
        with store._connect() as db:db.execute("UPDATE bitrix_simple_notices SET state='uncertain' WHERE token=? AND milestone=?",(saved['token'],milestone))
        raise

async def show_card(b,session,base,token,notice=''):
    saved=b.draft(token);row=b.run_for(token)
    if not saved or not row:return
    text,stage=phase(b,saved,row)
    if notice:text=notice+'\n'+text
    await b.update_card(session,base,token,b.card_text(saved,row,text),keyboard=keyboard(b,saved,row),status=text)

async def refresh(b,session,base):
    initialize()
    with store._connect() as db:
        records=[dict(r) for r in db.execute('SELECT * FROM bitrix_self_drafts WHERE created>? ORDER BY created DESC LIMIT 100',(int(time.time())-7*86400,))]
    for saved in records:
        row=b.run_for(saved['token'])
        if not row:continue
        active=row['state'] in {'queued','submitted'}
        with store._connect() as db:
            legacy=db.execute("SELECT 1 FROM bitrix_simple_notices WHERE token=? AND milestone='ready' AND state='legacy'",(saved['token'],)).fetchone()
        if legacy and not active:continue
        text,stage=phase(b,saved,row)
        try:
            if text!=saved['last_status']:await show_card(b,session,base,saved['token'])
            if stage=='checked':
                with store._connect() as db:
                    installed=int(db.execute('SELECT value FROM bitrix_simple_settings WHERE id=2').fetchone()[0])
                # Correct old cards in place, without sending their archive again.
                if saved['created']>=installed:await notify(b,session,base,saved,stage,text,row.get('material_id'))
            elif stage in {'ready','error'}:await notify(b,session,base,saved,stage,text,row.get('material_id'))
        except Exception as error:logging.warning('Simple Bitrix status deferred (%s)',type(error).__name__)

async def show_menu(b,session,base,author,mode='Главное меню',page=0):
    if mode not in {'Активные записи','Главное меню'}:mode='Главное меню'
    buttons=[];text=help_text()
    if mode=='Активные записи':
        with store._connect() as db:saved=[dict(r) for r in db.execute('SELECT * FROM bitrix_self_drafts WHERE dialog_id=? ORDER BY created DESC',(author,))]
        saved=[s for s in saved if (r:=b.run_for(s['token'])) and r['state'] in {'queued','submitted'}]
        total=max(1,(len(saved)+4)//5);page=max(0,min(page,total-1))
        text=f'[b]Активные записи[/b]\nСтраница {page+1} из {total} · Записей: {len(saved)}'
        if not saved:text+='\nСейчас записей нет. Пришлите ссылку на Телемост, чтобы начать.'
        for entry in saved[page*5:page*5+5]:buttons.extend([{'TYPE':'NEWLINE'},{'TEXT':entry['title'],'ACTION':'SEND','ACTION_VALUE':b.action_text(entry['token'],'card',label='Открыть запись')}])
        for target,label in ((page-1,'← Назад'),(page+1,'Далее →')):
            if 0<=target<total:buttons.extend([{'TYPE':'NEWLINE'},{'TEXT':label,'ACTION':'SEND','ACTION_VALUE':f'Активные записи: страница {target+1}'}])
    buttons.extend([{'TYPE':'NEWLINE'},*menu_buttons(),{'TYPE':'NEWLINE'},site_button()])
    result=await b.api(session,base,'im.message.add',{'DIALOG_ID':author,'MESSAGE':text,'KEYBOARD':{'BUTTONS':buttons},'URL_PREVIEW':'N'})
    b.remember_outgoing(result)

async def handle(b,session,base,user,event_id,text,message_id=None,author=os.getenv('WEB_BITRIX_AUTHOR','103')):
    initialize();text=text.strip()
    menu=re.fullmatch(r'Активные записи(?:: страница ([1-9][0-9]{0,5}))?',text)
    if menu:return await show_menu(b,session,base,author,'Активные записи',int(menu[1] or 1)-1)
    if text in {'/start','/help','Меню','Главное меню','Мои материалы','/меню','Помощь'}:return await show_menu(b,session,base,author)
    with store._connect() as db:alias=db.execute('SELECT token,field FROM bitrix_meeting_buttons WHERE author=? AND text=?',(author,text)).fetchone()
    command=re.fullmatch(r'/остановить ([0-9a-f]{24})',text)
    if alias or command:
        token,field=(alias['token'],alias['field']) if alias else (command[1],'остановить')
        saved=b.draft(token)
        if not saved or str(saved['dialog_id'])!=str(author):return
        row=b.run_for(token)
        if not row or row['user_id']!=user:return
        if field=='остановить':
            if row['state'] not in {'queued','submitted'}:return await show_card(b,session,base,token)
            current=await b.jobs.get_run(user,row['id']);b.jobs.request_stop(current)
            await show_card(b,session,base,token)
            return
        if field=='card':return await show_card(b,session,base,token)
        return await show_menu(b,session,base,author)
    parsed=title_from(b,text)
    if not parsed:return await show_menu(b,session,base,author)
    title,(url,project,backup)=parsed;token=secrets.token_hex(12)
    with store._connect() as db:
        db.execute('DELETE FROM bitrix_meeting_edits WHERE author=?',(author,))
        inserted=db.execute('''INSERT OR IGNORE INTO bitrix_self_drafts(token,event_id,title,url,backup,created,dialog_id)
            VALUES(?,?,?,?,?,?,?)''',(token,event_id,title,url,backup,int(time.time()),author)).rowcount
    if not inserted:return
    await b.start_recording(session,base,user,token,{'url':url,'title':title,'backup':backup,'dialog_id':author,'project':project,'event_id':event_id})
    await show_card(b,session,base,token)
