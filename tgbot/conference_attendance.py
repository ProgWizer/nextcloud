"""Personal, explicitly enabled observations of a single native Talk call.

No attendance is inferred from invitations, calendar entries or recordings.
Every report rechecks room and project access before exposing saved evidence.
"""
import asyncio
import json
import time

import conference_workflow as flow
import identity
import nextcloud_objects as nc
import project_history as history
import talk_api as talk
import workflow_store as store
from object_actions import fingerprint

INTERVAL = 30
MAX_ACTIVE = 10
MAX_REPORT_WATCHES = 100


def initialize():
    with store._connect() as db:
        db.executescript('''
          CREATE TABLE IF NOT EXISTS conference_watches(
            id TEXT PRIMARY KEY,user_id INTEGER NOT NULL,server TEXT NOT NULL,actor_uid TEXT NOT NULL,
            room_token TEXT NOT NULL,room_id INTEGER NOT NULL,call_start INTEGER NOT NULL,
            board_id INTEGER NOT NULL,status TEXT NOT NULL,created_at INTEGER NOT NULL,
            enabled_at INTEGER NOT NULL,stopped_at INTEGER,last_attempt INTEGER,last_success INTEGER,
            last_outcome TEXT,start_token TEXT NOT NULL,
            UNIQUE(user_id,server,actor_uid,room_token,room_id,call_start,board_id));
          CREATE UNIQUE INDEX IF NOT EXISTS attendance_one_active_project
            ON conference_watches(user_id,server,actor_uid,room_token,room_id,call_start)
            WHERE status='active';
          CREATE INDEX IF NOT EXISTS attendance_pending ON conference_watches(status,last_attempt);
          CREATE TABLE IF NOT EXISTS conference_samples(
            id TEXT PRIMARY KEY,watch_id TEXT NOT NULL,started_at INTEGER NOT NULL,
            observed_at INTEGER NOT NULL,source_at INTEGER,outcome TEXT NOT NULL,
            UNIQUE(watch_id,source_at));
          CREATE TABLE IF NOT EXISTS conference_presence(
            sample_id TEXT NOT NULL,person_uid TEXT NOT NULL,last_ping INTEGER NOT NULL,in_call INTEGER NOT NULL,
            PRIMARY KEY(sample_id,person_uid));
        ''')


def context():
    return history.context()


def own_watch(user,ident):
    if identity.actor_id()!=user:raise ValueError('Не подтверждён личный контекст.')
    with store._connect() as db:
        row = db.execute('SELECT * FROM conference_watches WHERE id=? AND user_id=? AND server=? AND actor_uid=?',
                         (ident,*context())).fetchone()
    if not row:raise ValueError('Учёт участия недоступен для этого аккаунта.')
    return dict(row)


def watches():
    with store._connect() as db:
        return [dict(row) for row in db.execute('''SELECT * FROM conference_watches
            WHERE user_id=? AND server=? AND actor_uid=? ORDER BY created_at DESC LIMIT 100''',context())]


def call_version(current):
    room = current['room']
    return fingerprint({key:current[key] for key in ('server','uid')} | {
        key:room[key] for key in ('token','id','call_start','has_call')})


async def stage_start(user,token,board_id):
    credential = await flow.account(user)
    board = await flow.project(board_id)
    current = await talk.room_snapshot(token)
    room = current['room']
    if not room['has_call']:
        raise ValueError('Сначала начните звонок в Talk.')
    if room['call_start']<=0:
        raise ValueError('Talk не подтвердил начало текущего звонка. Учёт не включён; проверьте поддержку API сервера.')
    if (current['server'],current['uid'])!=(credential.base.rstrip('/'),credential.uid):
        raise ValueError('Аккаунт Nextcloud изменился.')
    value = {'action':'start','uid':credential.uid,'board':board,'room':room,'version':call_version(current)}
    resource = {'type':'talk_attendance','server':current['server'],'room_token':room['token'],'user_id':user}
    token = store.stage_object_action(user,'conference_attendance',resource,value)
    if not token:raise ValueError('Предыдущее подтверждение учёта требует проверки.')
    return {'token':token,**value}


async def checked_watch(user,ident):
    await flow.account(user)
    watch = own_watch(user,ident)
    board = await flow.project(watch['board_id'])
    current = await talk.room_snapshot(watch['room_token'])
    if current['room']['id']!=watch['room_id']:
        raise ValueError('Комната Talk была заменена.')
    # Never use a title saved before access revocation.
    return {'watch':watch,'room':current['room'],'board':board}


async def stage_stop(user,ident):
    current = await checked_watch(user,ident)
    watch = current['watch']
    if watch['status']!='active':raise ValueError('Наблюдение уже остановлено.')
    value = {'action':'stop','uid':watch['actor_uid'],'watch_id':ident,
             'board':current['board'],'room':current['room']}
    resource = {'type':'talk_attendance','server':watch['server'],'room_token':watch['room_token'],'user_id':user}
    token = store.stage_object_action(user,'conference_attendance',resource,value)
    if not token:raise ValueError('Предыдущее подтверждение учёта требует проверки.')
    return {'token':token,**value}


async def execute(user,claimed,token):
    """Only reads on Nextcloud; local watch and one-shot action commit together."""
    try:
        credential = await flow.account(user)
        value = claimed['value']
        if claimed['kind']!='conference_attendance' or value.get('uid')!=credential.uid \
                or claimed['resource']!={'type':'talk_attendance','server':credential.base.rstrip('/'),
                    'room_token':value['room']['token'],'user_id':user}:
            raise ValueError('Аккаунт или подтверждение учёта изменились.')
        if await flow.project(value['board']['id'])!=value['board']:
            raise ValueError('Проект изменился. Подтвердите новый предпросмотр.')
        current = await talk.room_snapshot(value['room']['token'])
        if value['action']=='start':
            if call_version(current)!=value['version'] or not current['room']['has_call']:
                raise ValueError('Звонок изменился после предпросмотра.')
        elif value['action']=='stop':
            watch = own_watch(user,value['watch_id'])
            if watch['status']!='active' or watch['board_id']!=value['board']['id'] \
                    or current['room']['id']!=watch['room_id']:
                raise ValueError('Наблюдение уже изменилось.')
        else:raise ValueError('Неизвестное действие учёта.')
        credential = await flow.account(user)
        if (current['server'],current['uid'])!=(credential.base.rstrip('/'),credential.uid):
            raise ValueError('Аккаунт Nextcloud изменился.')
        now = int(time.time())
        with store._connect() as db:
            db.execute('BEGIN IMMEDIATE')
            action = db.execute("SELECT * FROM object_actions WHERE token=? AND user_id=? AND kind='conference_attendance' AND phase='running'",(token,user)).fetchone()
            if not action or json.loads(action['value_json'])!=value or json.loads(action['resource_json'])!=claimed['resource']:
                raise ValueError('Подтверждение уже использовано.')
            if value['action']=='start':
                room = current['room']
                key = (*context(),room['token'],room['id'],room['call_start'])
                active = db.execute("SELECT * FROM conference_watches WHERE user_id=? AND server=? AND actor_uid=? AND room_token=? AND room_id=? AND call_start=? AND status='active'",key).fetchone()
                if active and active['board_id']!=value['board']['id']:
                    raise ValueError('Звонок уже связан с другим проектом. Сначала остановите прежнее наблюдение.')
                if db.execute("SELECT count(*) FROM conference_watches WHERE user_id=? AND server=? AND actor_uid=? AND status='active'",context()).fetchone()[0]>=MAX_ACTIVE and not active:
                    raise ValueError('Одновременно можно наблюдать до 10 звонков. Остановите прежнее наблюдение.')
                saved = db.execute('''SELECT id FROM conference_watches WHERE user_id=? AND server=? AND actor_uid=?
                    AND room_token=? AND room_id=? AND call_start=? AND board_id=?''',(*key,value['board']['id'])).fetchone()
                ident = saved['id'] if saved else store._id()
                if saved:
                    db.execute("UPDATE conference_watches SET status='active',enabled_at=?,stopped_at=NULL,start_token=? WHERE id=?",(now,token,ident))
                else:
                    db.execute('''INSERT INTO conference_watches(id,user_id,server,actor_uid,room_token,room_id,
                        call_start,board_id,status,created_at,enabled_at,start_token) VALUES(?,?,?,?,?,?,?,?,'active',?,?,?)''',
                        (ident,*key,value['board']['id'],now,now,token))
            else:
                ident = value['watch_id']
                changed = db.execute("UPDATE conference_watches SET status='stopped',stopped_at=? WHERE id=? AND status='active'",(now,ident)).rowcount
                if changed!=1:raise ValueError('Наблюдение уже остановлено.')
            db.execute("UPDATE object_actions SET phase='done' WHERE token=?",(token,))
        return {'watch_id':ident,'status':'active' if value['action']=='start' else 'stopped'}
    except BaseException:
        # There is no external mutation: interrupted local transactions either
        # committed both records or neither. Never mark a done action cancelled.
        with store._connect() as db:
            db.execute("UPDATE object_actions SET phase='cancelled' WHERE token=? AND user_id=? AND kind='conference_attendance' AND phase='running'",(token,user))
        raise


def recover():
    with store._connect() as db:
        db.execute("UPDATE object_actions SET phase='cancelled' WHERE kind='conference_attendance' AND phase IN ('running','attention')")


def _failure(ident,started,outcome,*,status=None,generation=None):
    now = int(time.time())
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        current = db.execute('SELECT status,start_token FROM conference_watches WHERE id=?',(ident,)).fetchone()
        if not current or current['status']!='active' or (generation is not None and current['start_token']!=generation):return
        db.execute('INSERT INTO conference_samples VALUES(?,?,?,?,NULL,?)',(store._id(),ident,started,now,outcome))
        db.execute('''UPDATE conference_watches SET last_outcome=?,status=COALESCE(?,status),
            stopped_at=CASE WHEN ? IS NOT NULL THEN ? ELSE stopped_at END WHERE id=?''',
            (outcome,status,status,now,ident))


async def observe(user,ident,*,force=False):
    started = int(time.time())
    with identity.acting_as(user):
        watch = own_watch(user,ident)
        if watch['status']!='active':return
        if not force and watch['last_attempt'] and started-watch['last_attempt']<INTERVAL:return
        with store._connect() as db:
            db.execute('UPDATE conference_watches SET last_attempt=? WHERE id=?',(started,ident))
        try:
            await flow.account(user)
            await flow.project(watch['board_id'])
            sample = await talk.participant_snapshot(watch['room_token'],watch['room_id'],watch['call_start'])
            await flow.project(watch['board_id'])
            credential = await flow.account(user)
            if (sample['server'],sample['uid'])!=(watch['server'],watch['actor_uid']) \
                    or (credential.base.rstrip('/'),credential.uid)!=(watch['server'],watch['actor_uid']) \
                    or (sample['room_id'],sample['call_start'])!=(watch['room_id'],watch['call_start']):
                raise identity.IdentityError('Личное подключение изменилось.')
            with store._connect() as db:
                db.execute('BEGIN IMMEDIATE')
                current = db.execute('SELECT status,enabled_at,start_token FROM conference_watches WHERE id=?',(ident,)).fetchone()
                if current['status']!='active' or current['start_token']!=watch['start_token']:return
                sample_id = store._id()
                outcome = 'partial' if sample['incomplete'] else 'ok'
                inserted = db.execute('INSERT OR IGNORE INTO conference_samples VALUES(?,?,?,?,?,?)',
                    (sample_id,ident,sample['started_at'],sample['observed_at'],sample['source_at'],outcome)).rowcount
                if inserted:
                    db.executemany('INSERT INTO conference_presence VALUES(?,?,?,?)',
                        [(sample_id,p['uid'],p['last_ping'],p['in_call']) for p in sample['people']])
                db.execute('UPDATE conference_watches SET last_success=?,last_outcome=? WHERE id=?',
                           (sample['source_at'],outcome,ident))
        except talk.TalkCallEnded:
            _failure(ident,started,'call_ended',status='ended',generation=watch['start_token'])
        except identity.IdentityError:
            _failure(ident,started,'account_unavailable',generation=watch['start_token'])
        except nc.NextcloudError as exc:
            _failure(ident,started,'access_unavailable' if exc.status in {401,403,404} else 'source_unavailable',generation=watch['start_token'])
        except asyncio.CancelledError:
            _failure(ident,started,'interrupted',generation=watch['start_token'])
            raise
        except Exception:
            _failure(ident,started,'source_unavailable',generation=watch['start_token'])


async def serve(allowed_users):
    """No Telegram messages or writes on Nextcloud; reads use the watch's owner."""
    semaphore = asyncio.Semaphore(2)
    async def check(row):
        async with semaphore:
            binding = identity.binding(row['user_id'])
            if row['user_id'] not in allowed_users() or not binding or binding['status']!='active' \
                    or (binding['server'],binding['uid'])!=(row['server'],row['actor_uid']):
                _failure(row['id'],int(time.time()),'account_changed',status='stopped',generation=row['start_token'])
                return
            with identity.acting_as(row['user_id']):
                try:
                    async with asyncio.timeout(45):await observe(row['user_id'],row['id'])
                except identity.IdentityError:
                    _failure(row['id'],int(time.time()),'account_unavailable',generation=row['start_token'])
                except TimeoutError:pass
    while True:
        with store._connect() as db:
            rows = [dict(row) for row in db.execute("SELECT id,user_id,server,actor_uid,start_token FROM conference_watches WHERE status='active' AND COALESCE(last_attempt,0)<=? ORDER BY COALESCE(last_attempt,0) LIMIT 100",(int(time.time())-INTERVAL,))]
        await asyncio.gather(*(check(row) for row in rows))
        await asyncio.sleep(5)


async def collect(first,last,board_ids):
    """Return historical positive observations only after fresh personal access."""
    start,end = history.period(first,last)
    owner = context()
    board_ids = sorted({value for value in board_ids if type(value) is int and value>0})
    missing = 'Нет подключённого подтверждённого источника участия во встречах за этот период.'
    if not board_ids:return {'entries':[],'warnings':[],'status':missing}
    with store._connect() as db:
        candidates = [dict(row) for row in db.execute('''SELECT w.* FROM conference_watches w
            WHERE w.user_id=? AND w.server=? AND w.actor_uid=? AND w.board_id IN ('''+','.join('?' for _ in board_ids)+''')
            AND ((w.created_at<? AND (w.stopped_at IS NULL OR w.stopped_at>=?)) OR EXISTS (
                SELECT 1 FROM conference_samples s WHERE s.watch_id=w.id AND s.source_at>=? AND s.source_at<?))
            ORDER BY w.created_at DESC LIMIT ?''',(*owner,*board_ids,end,start,start,end,MAX_REPORT_WATCHES+1))]
    if not candidates:return {'entries':[],'warnings':[],'status':missing}
    warnings = ['Учёт подтверждает отдельные наблюдения Talk. Время входа, выхода и длительность участия из них не вычисляются.',
                'Встречи без включённого учёта, промежутки между опросами и периоды до включения/после остановки не подтверждены. Отсутствие наблюдений не доказывает отсутствия сотрудника.']
    if len(candidates)>MAX_REPORT_WATCHES:warnings.append('Прочитан учёт первых 100 звонков за период; источник неполный.')
    entries = []
    semaphore = asyncio.Semaphore(4)
    async def read(watch):
        async with semaphore:
            try:
                await flow.account(owner[0])
                board = await flow.project(watch['board_id'])
                current = await talk.room_snapshot(watch['room_token'])
                if current['room']['id']!=watch['room_id'] or (current['server'],current['uid'])!=(watch['server'],watch['actor_uid']):
                    raise ValueError('Источник изменился.')
                with store._connect() as db:
                    values = db.execute('''SELECT p.person_uid,min(s.source_at) AS first_seen,max(s.source_at) AS last_seen,
                        count(*) AS samples FROM conference_samples s JOIN conference_presence p ON p.sample_id=s.id
                        WHERE s.watch_id=? AND s.source_at>=? AND s.source_at<? AND s.outcome IN ('ok','partial')
                        GROUP BY p.person_uid''',(watch['id'],start,end)).fetchall()
                    failed = db.execute("SELECT count(*) FROM conference_samples WHERE watch_id=? AND observed_at>=? AND observed_at<? AND outcome NOT IN ('ok','partial')",(watch['id'],start,end)).fetchone()[0]
                    partial = db.execute("SELECT 1 FROM conference_samples WHERE watch_id=? AND source_at>=? AND source_at<? AND outcome='partial' LIMIT 1",(watch['id'],start,end)).fetchone()
                if failed or partial:warnings.append('Для части звонков есть пропуски или неполные ответы источника; учтены только подтверждённые наблюдения.')
                for value in values:
                    entries.append({'watch_id':watch['id'],'uid':value['person_uid'],'board_id':board['id'],
                        'board_title':board['title'],'room_id':watch['room_id'],'call_start':watch['call_start'],
                        'room_title':current['room']['title'],'url':nc._public_url('/call/'+watch['room_token']),
                        'first_seen':value['first_seen'],'last_seen':value['last_seen'],'samples':value['samples']})
            except asyncio.CancelledError:raise
            except Exception:warnings.append('Не удалось подтвердить доступ к части наблюдений; их данные скрыты.')
    tasks = [asyncio.create_task(read(watch)) for watch in candidates[:MAX_REPORT_WATCHES]]
    try:
        done,pending = await asyncio.wait(tasks,timeout=45)
        if pending:warnings.append('Часть источников не ответила за время подготовки отчёта; эти наблюдения не показаны.')
        for task in done:await task
    finally:
        for task in tasks:
            if not task.done():task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
    await identity.validate_current()
    if context()!=owner:raise ValueError('Личное подключение изменилось.')
    return {'entries':sorted(entries,key=lambda value:(value['first_seen'],value['watch_id'],value['uid'])),
            'warnings':list(dict.fromkeys(warnings)),
            'status':'Источник: личные наблюдения состава звонков Talk. Полная посещаемость встреч не подтверждена.'}


async def revalidate(entries):
    """Fresh access at report release; historical evidence stays historical."""
    user,_,_ = context()
    checked = {}
    semaphore = asyncio.Semaphore(4)
    async def read(ident):
        async with semaphore:
            try:checked[ident] = await checked_watch(user,ident)
            except asyncio.CancelledError:raise
            except Exception:pass
    tasks = [asyncio.create_task(read(ident)) for ident in {entry['watch_id'] for entry in entries}]
    if tasks:
        try:
            done,_ = await asyncio.wait(tasks,timeout=45)
            for task in done:await task
        finally:
            for task in tasks:
                if not task.done():task.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)
    result = []
    for entry in entries:
        value = checked.get(entry['watch_id'])
        if not value:continue
        watch = value['watch']
        if (watch['board_id'],watch['room_id'],watch['call_start'])!=(entry['board_id'],entry['room_id'],entry['call_start']):continue
        result.append({**entry,'board_title':value['board']['title'],'room_title':value['room']['title'],
                       'url':nc._public_url('/call/'+watch['room_token'])})
    return result,([] if len(result)==len(entries) else ['Доступ к части наблюдений изменился во время подготовки отчёта; их данные скрыты.'])
