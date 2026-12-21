"""Durable, personally authorized Talk recording control and project links.

Only the shared object_actions claim may issue a mutation. Uncertain writes
stay blocked until a read confirms the requested state; they are never replayed.
Recording files and attendance are separate sources, not inferred here.
"""
import json
import time

import identity
import nextcloud_objects as nc
import talk_api as talk
import workflow_store as store

def initialize():
    with store._connect() as db:
        db.executescript('''
          CREATE TABLE IF NOT EXISTS conference_sessions(
            id TEXT PRIMARY KEY,user_id INTEGER NOT NULL,server TEXT NOT NULL,
            actor_uid TEXT NOT NULL,provider TEXT NOT NULL,room_token TEXT NOT NULL,
            room_id INTEGER NOT NULL,call_start INTEGER NOT NULL,board_id INTEGER NOT NULL,
            mode TEXT NOT NULL,phase TEXT NOT NULL,start_token TEXT NOT NULL UNIQUE,
            stop_token TEXT,started_at INTEGER NOT NULL,stopped_at INTEGER,
            ended_observed_at INTEGER,created_at INTEGER NOT NULL,updated_at INTEGER NOT NULL);
          CREATE TABLE IF NOT EXISTS conference_views(
            token TEXT PRIMARY KEY,user_id INTEGER NOT NULL,server TEXT NOT NULL,
            actor_uid TEXT NOT NULL,value_json TEXT NOT NULL,created_at INTEGER NOT NULL);
        ''')


def resource(server, token):
    return {'type': 'talk_recording', 'server': server.rstrip('/'), 'room_token': talk.room_token(token)}


async def account(user):
    if identity.actor_id() != user:
        raise ValueError('Не подтверждён личный контекст конференции.')
    return await identity.validate_current()


async def project(board_id):
    if type(board_id) is not int or board_id <= 0:
        raise ValueError('Выберите проектную доску.')
    boards = await nc.list_boards(include_readonly=True)
    board = next((entry for entry in boards if int(entry['id']) == board_id), None)
    if not board:
        raise ValueError('Нет доступа к выбранному проекту.')
    return {'id': board_id, 'title': str(board.get('title') or board_id)}


def view(user, value):
    credential = identity.credentials()
    token = store._id()
    now = int(time.time())
    with store._connect() as db:
        db.execute('DELETE FROM conference_views WHERE created_at<?', (now-600,))
        db.execute('INSERT INTO conference_views VALUES(?,?,?,?,?,?)',
                   (token,user,credential.base.rstrip('/'),credential.uid,
                    json.dumps(value,ensure_ascii=False),now))
    return token


def read_view(user, token):
    credential = identity.credentials()
    with store._connect() as db:
        row = db.execute('''SELECT value_json FROM conference_views WHERE token=? AND user_id=?
            AND server=? AND actor_uid=? AND created_at>=?''',
            (token,user,credential.base.rstrip('/'),credential.uid,int(time.time())-600)).fetchone()
    if not row:
        raise ValueError('Выбор комнаты истёк. Откройте конференции заново.')
    return json.loads(row[0])


def own_session(user, ident):
    credential = identity.credentials()
    with store._connect() as db:
        row = db.execute('''SELECT * FROM conference_sessions WHERE id=? AND user_id=?
            AND server=? AND actor_uid=? AND provider='talk' ''',
            (ident,user,credential.base.rstrip('/'),credential.uid)).fetchone()
    if not row:
        raise ValueError('Запись конференции недоступна для этого аккаунта.')
    return dict(row)


def own_sessions(user):
    credential = identity.credentials()
    with store._connect() as db:
        return [dict(row) for row in db.execute('''SELECT * FROM conference_sessions WHERE user_id=?
            AND server=? AND actor_uid=? ORDER BY created_at DESC LIMIT 100''',
            (user,credential.base.rstrip('/'),credential.uid))]


async def stage_start(user, token, board_id, mode):
    credential = await account(user)
    if mode not in {'audio', 'video'}:
        raise ValueError('Выберите запись звука или видео.')
    board = await project(board_id)
    current = await talk.recording_snapshot(token)
    if current['server'].rstrip('/') != credential.base.rstrip('/') or current['uid'] != credential.uid:
        raise ValueError('Аккаунт Nextcloud изменился.')
    if current['room']['recording'] != 0:
        raise ValueError('У комнаты уже есть запись, запуск или ошибка. Проверьте Talk.')
    value = {'action':'start','uid':credential.uid,'version':current['version'],'board':board,
             'room':current['room'],'mode':mode}
    action = store.stage_object_action(user,'conference_recording',resource(credential.base,token),value)
    if not action:
        raise ValueError('Предыдущее управление записью требует проверки. Откройте её статус.')
    return {'token':action,**value}


async def stage_stop(user, ident):
    await account(user)
    saved = own_session(user, ident)
    if saved['phase'] not in {'starting','recording'}:
        raise ValueError('Сначала обновите статус этой записи.')
    board = await project(saved['board_id'])
    current = await talk.recording_snapshot(saved['room_token'])
    if current['room']['id'] != saved['room_id'] or current['room']['call_start'] != saved['call_start']:
        raise ValueError('В комнате уже другой звонок. Предыдущая запись не останавливалась.')
    if current['room']['recording'] not in talk.ACTIVE:
        raise ValueError('Активная запись не подтверждена. Обновите статус.')
    value = {'action':'stop','uid':saved['actor_uid'],'version':current['version'],'board':board,
             'room':current['room'],'mode':saved['mode'],'run_id':ident}
    token = store.stage_object_action(user,'conference_recording',resource(saved['server'],saved['room_token']),value)
    if not token:
        raise ValueError('Предыдущее управление записью требует проверки.')
    return {'token':token,**value}


def _claim_matches(db, token, user, claimed):
    row = db.execute("SELECT * FROM object_actions WHERE token=? AND user_id=? AND kind='conference_recording' AND phase='running'",
                     (token,user)).fetchone()
    if (not row or json.loads(row['resource_json']) != claimed['resource']
            or json.loads(row['value_json']) != claimed['value']):
        raise ValueError('Одноразовое подтверждение уже использовано или изменилось.')


def _begin(user, claimed, token):
    value = claimed['value']
    now = int(time.time())
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        _claim_matches(db,token,user,claimed)
        if value['action'] == 'start':
            if db.execute('''SELECT 1 FROM conference_sessions WHERE server=? AND room_token=?
                AND (phase IN ('requesting_start','stopping','attention')
                  OR (phase IN ('starting','recording') AND call_start=?))''',
                (claimed['resource']['server'],value['room']['token'],value['room']['call_start'])).fetchone():
                raise ValueError('Обновите статус предыдущей записи этой комнаты.')
            ident = store._id()
            db.execute('''INSERT INTO conference_sessions(id,user_id,server,actor_uid,provider,room_token,
                room_id,call_start,board_id,mode,phase,start_token,started_at,created_at,updated_at)
                VALUES(?,?,?,?,'talk',?,?,?,?,?,'requesting_start',?,?,?,?)''',
                (ident,user,claimed['resource']['server'],value['uid'],value['room']['token'],
                 value['room']['id'],value['room']['call_start'],value['board']['id'],value['mode'],token,now,now,now))
            return ident, 'rejected'
        ident = value['run_id']
        saved = db.execute('''SELECT * FROM conference_sessions WHERE id=? AND user_id=? AND server=?
            AND actor_uid=? AND phase IN ('starting','recording')''',
            (ident,user,claimed['resource']['server'],value['uid'])).fetchone()
        if (not saved or saved['room_token'] != value['room']['token']
                or saved['call_start'] != value['room']['call_start'] or saved['room_id'] != value['room']['id']
                or saved['board_id'] != value['board']['id']):
            raise ValueError('Запись изменилась после предпросмотра.')
        db.execute("UPDATE conference_sessions SET phase='stopping',stop_token=?,updated_at=? WHERE id=?",(token,now,ident))
        return ident, saved['phase']


def _finish(ident, token, phase, action_phase, *, stopped=False, clear_stop=False):
    """Commit the local result and release/retain its global claim atomically."""
    now = int(time.time())
    with store._connect() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute("SELECT phase FROM object_actions WHERE token=? AND kind='conference_recording'",(token,)).fetchone()
        if not row or row['phase'] not in {'running','attention'}:
            raise ValueError('Подтверждение записи больше не активно.')
        db.execute('''UPDATE conference_sessions SET phase=?,updated_at=?,
            stopped_at=CASE WHEN ? THEN ? ELSE stopped_at END,
            stop_token=CASE WHEN ? THEN NULL ELSE stop_token END WHERE id=?''',
            (phase,now,stopped,now,clear_stop,ident))
        db.execute('UPDATE object_actions SET phase=? WHERE token=?',(action_phase,token))


async def execute(user, claimed, token):
    with store._connect() as db:
        _claim_matches(db,token,user,claimed)
    ident = None
    try:
        credential = await account(user)
        value = claimed['value']
        if (claimed['kind'] != 'conference_recording' or value.get('action') not in {'start','stop'}
                or value.get('uid') != credential.uid
                or claimed['resource'] != resource(credential.base,value['room']['token'])):
            raise ValueError('Аккаунт или сервер подтверждающего изменился.')
        if await project(value['board']['id']) != value['board']:
            raise ValueError('Проект изменился. Подтвердите новый предпросмотр.')
        current = await talk.recording_snapshot(value['room']['token'])
        if current['version'] != value['version']:
            raise ValueError('Звонок или права изменились. Откройте новый предпросмотр.')
        ident, rejected_phase = _begin(user,claimed,token)
    except Exception:
        store.finish_object_action(token,'cancelled')
        raise
    try:
        if value['action'] == 'start':
            result = await talk.start_recording(value['room']['token'],value['mode'],value['version'])
        else:
            result = await talk.stop_recording(value['room']['token'],value['version'])
        _finish(ident,token,result['phase'],'done',stopped=value['action']=='stop')
        return {'run_id':ident,'phase':result['phase']}
    except talk.TalkUncertain:
        _finish(ident,token,'attention','attention')
        return {'run_id':ident,'phase':'attention'}
    except talk.TalkError:
        _finish(ident,token,rejected_phase,'cancelled',clear_stop=value['action']=='stop')
        raise
    except BaseException:
        # Includes cancellation after a request could have been sent.
        _finish(ident,token,'attention','attention')
        raise


async def refresh(user, ident):
    await account(user)
    saved = own_session(user,ident)
    board = await project(saved['board_id'])
    current = await talk.room_snapshot(saved['room_token'])
    room = current['room']
    if room['id'] != saved['room_id']:
        raise ValueError('Комната была заменена. Проверьте исходную запись в Talk.')
    state = room['recording']
    expected, pending = (2,4) if saved['mode']=='audio' else (1,3)
    same_call = room['has_call'] and room['call_start']==saved['call_start']
    token = saved['stop_token'] or saved['start_token']
    if saved['phase']=='attention':
        with store._connect() as db:
            action = db.execute("SELECT phase FROM object_actions WHERE token=?",(token,)).fetchone()
        if not action or action['phase']!='attention':
            raise ValueError('Требуется проверка администратором: журнал подтверждения недоступен.')
        if same_call and not saved['stop_token'] and state in {expected,pending,5}:
            _finish(ident,token,'failed' if state==5 else ('recording' if state==expected else 'starting'),'done')
        elif same_call and saved['stop_token'] and state==0:
            _finish(ident,token,'awaiting_file','done')
        # A different call or absent file cannot prove the outcome of a timed-out mutation.
    elif saved['phase'] in {'starting','recording'}:
        phase = saved['phase']
        if not same_call or state==0:
            phase = 'awaiting_file'
        elif state==5:
            phase = 'failed'
        elif state in {expected,pending}:
            phase = 'recording' if state==expected else 'starting'
        else:
            raise ValueError('Режим записи изменился вне бота. Проверьте результат в Talk.')
        with store._connect() as db:
            db.execute('''UPDATE conference_sessions SET phase=?,updated_at=?,
                ended_observed_at=CASE WHEN ? THEN ? ELSE ended_observed_at END
                WHERE id=? AND phase IN ('starting','recording')''',
                (phase,int(time.time()),phase=='awaiting_file',int(time.time()),ident))
    return {'run':own_session(user,ident),'room':room,'board':board}


def recover():
    with store._connect() as db:
        db.execute("UPDATE conference_sessions SET phase='attention' WHERE phase IN ('requesting_start','stopping')")
