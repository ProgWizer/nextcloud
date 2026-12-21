"""Internal moderator dashboard. Production state is mounted read-only."""
import asyncio
from datetime import date, datetime, timedelta, timezone
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import quote, urlsplit
import xml.etree.ElementTree as ET
from presentation import describe, diarization_warning

from aiohttp import web
import web_access as access


def require_material(request):
    import meeting_trash
    if request.match_info['ident'] in meeting_trash.deleted_ids():raise web.HTTPNotFound(text='Встреча находится в корзине.')
    if access.enabled() and not access.can_view(request['principal'],request.match_info['ident']):
        raise web.HTTPNotFound(text='Встреча не найдена.')

STATIC = Path(__file__).parent / 'static'
MOSCOW = timezone(timedelta(hours=3))
LABELS = {'recording': 'Идёт запись', 'processing': 'Обработка', 'ready': 'Готово', 'attention': 'Ошибка обработки'}
LABELS['empty']='Встреча не состоялась'


def connect():
    path = Path(os.getenv('REVIEW_DB_PATH', '/state/reviews.sqlite3')).resolve()
    db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=3)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA query_only=ON')
    return db


def rows():
    with connect() as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        result = [dict(r) for r in db.execute("SELECT id,user_id,source_name,status,generation_state,created_at,updated_at,duration,storage_folder,recording_name,transcript_name,checked_name,cloud_saved,capture_partial,failure_stage,length(protocol_text)>0 AS has_protocol,length(raw_text)>0 AS has_raw,length(checked_text)>0 AS has_checked FROM materials WHERE kind='meeting' ORDER BY created_at DESC")]
        events = {r['material_id']: dict(r) for r in db.execute('SELECT * FROM bitrix_recording_events')} if 'bitrix_recording_events' in tables else {}
        runs = {r['material_id']: dict(r) for r in db.execute('SELECT material_id,state,project,failure FROM telemost_jobs')} if 'telemost_jobs' in tables else {}
        presence={r['material_id']:dict(r) for r in db.execute('SELECT * FROM call_presence')} if 'call_presence' in tables else {}
        if 'talk_capture_jobs' in tables:
            runs.update({r['material_id']:dict(r) for r in db.execute("SELECT material_id,state,failure,phase,'' AS project,'talk' AS provider FROM talk_capture_jobs")})
        active_media = {r[0] for r in db.execute("SELECT material_id FROM media_jobs WHERE state IN ('queued','running')")} if 'media_jobs' in tables else set()
        jobs = {r['material_id']:dict(r) for r in db.execute('SELECT material_id,state,phase,updated_at FROM media_jobs')} if 'media_jobs' in tables else {}
        import timing
        timings=timing.read_all()
        for item in result:
            item['timing']=timing.describe(item,jobs.get(item['id'],{}),timings.get((str(item['user_id']),item['id'])))
            event, run = events.get(item['id'], {}), runs.get(item['id'], {})
            folder = item['storage_folder'] or ''
            parts = folder.split('/')
            item['project'] = parts[2] if len(parts) > 2 and parts[1] in {'Записи и встречи', 'Записи и расшифровки'} else run.get('project') or 'Встречи'
            import meeting_storage
            if meeting_storage.department_storage(folder):item['project']=meeting_storage.recording_department(folder)
            item['source'] = 'Битрикс24' if event else 'Загрузка / Telegram'
            if not event and run:
                item['source'] = 'Ссылка / календарь'
            item['title'] = re.sub(r'^(?:Телемост|Talk)\s*[·—]\s*', '', item['source_name']).strip() or 'Встреча'
            if item['title'] in {'Входящие','Встречи','Телемост','Внеплановая встреча'}:
                item['title']='Встреча — '+datetime.fromtimestamp(item['created_at'],MOSCOW).strftime('%d.%m.%Y')
            try:
                item['participant_count'] = len(json.loads(event.get('attendees_json') or '[]'))
            except (ValueError, TypeError):
                item['participant_count'] = 0
            item['invited_count']=item['participant_count']
            observed=presence.get(item['id'])
            if observed:
                item['presence']={k:observed.get(k,60 if k=='leave_seconds' else None) for k in ('total','humans','peak_humans','seen_others','updated_at','reason','wait_seconds','leave_seconds')}
                item['presence']['fresh']=datetime.now(timezone.utc).timestamp()-observed['updated_at']<=20
            describe(item,event,run,jobs.get(item['id'],{}))
            for key in ['user_id', 'recording_name', 'transcript_name', 'checked_name', 'source_name', 'failure_stage']:
                item.pop(key, None)
        import processing, meeting_trash
        deleted=meeting_trash.deleted_ids()
        return processing.attach([m for m in result if m['id'] not in deleted])


def integer(value, default=1):
    try:
        return max(1, min(int(value), 100000))
    except (ValueError, TypeError):
        raise web.HTTPBadRequest(text='Некорректный номер страницы.')


def date_bound(value, after=False):
    if not value:
        return None
    try:
        day = date.fromisoformat(value)
    except ValueError:
        raise web.HTTPBadRequest(text='Дата должна быть в формате ГГГГ-ММ-ДД.')
    if after:
        day += timedelta(days=1)
    return datetime.combine(day, datetime.min.time(), MOSCOW).timestamp()


async def listing(request):
    import meeting_storage
    items = await asyncio.to_thread(rows)
    if access.enabled():items=await asyncio.to_thread(access.visible,request['principal'],items)
    counts = {key: sum(r['state'] == key for r in items) for key in LABELS}
    projects = sorted({r['project'] for r in items}, key=str.casefold)
    query = request.query
    start, end = date_bound(query.get('from')), date_bound(query.get('to'), True)
    if start is not None and end is not None and start >= end:
        raise web.HTTPBadRequest(text='Начало периода позже окончания.')
    q, project, state = query.get('q', '').casefold()[:200], query.get('project'), query.get('state')
    if state and state not in LABELS:
        raise web.HTTPBadRequest(text='Неизвестный статус.')
    filtered = [r for r in items if (not q or q in (r['title'] + ' ' + r['project']).casefold())
                and (not query.get('folder') or meeting_storage.relative_folder(r.get('storage_folder') or '').startswith(query['folder']+'/'))
                and (not project or r['project'] == project) and (not state or r['state'] == state)
                and (start is None or r['created_at'] >= start) and (end is None or r['created_at'] < end)]
    import app_settings
    size=await asyncio.to_thread(app_settings.preference,'interface','page_size')
    if size not in (10,20,50):size=10
    pages = max(1, math.ceil(len(filtered) / size))
    page = min(integer(query.get('page', '1')), pages)
    return web.json_response({'items': filtered[(page - 1) * size:page * size], 'page_size': size, 'total': len(filtered),
        'all_total': len(items), 'page': page, 'pages': pages, 'counts': counts, 'projects': projects,
        'updated_at': int(datetime.now().timestamp())})


def detail_data(ident):
    item = next((r for r in rows() if r['id'] == ident), None)
    if not item:
        return None
    with connect() as db:
        text = db.execute('SELECT raw_text,checked_text,protocol_text,capture_reason,failure_stage,cloud_access FROM materials WHERE id=?', (ident,)).fetchone()
        import app_settings
        item['first_tab']=app_settings.preference('interface','first_tab')
        item['texts'] = {}
        for key in ('raw_text', 'checked_text', 'protocol_text'):
            value = text[key] or ''
            if key == 'checked_text' and str(text['failure_stage'] or '').startswith('moderation_'):
                header, separator, body = value.partition('\n---\n\n')
                if separator:
                    header = header.replace('Нужна ручная проверка перед созданием материалов.',
                        'Локальная проверка прервана технической ошибкой. Протокол пока не создан.')
                    value = header + separator + body
            item['texts'][key] = {'text': value[:500000], 'truncated': len(value) > 500000}
        item['file_access_pending']=bool(item.get('cloud_saved') and not text['cloud_access'])
        item['diarization_warning'] = diarization_warning(text['raw_text'])
        item['capture_closed']=text['capture_reason']=='call_closed'
        item['partial_note'] = (
            'Телемост завершил звонок для бота. Файл сохранён. Совпало ли это с окончанием встречи для всех участников, неизвестно.' if item['capture_closed'] else
            'Во время записи пропало соединение со встречей. Файл сохранён до обрыва.' if text['capture_reason']=='connection_lost' else
            'Запись может не охватывать всю встречу. Сохранённый файл доступен в материалах.'
        ) if item['capture_partial'] else ''
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        book = db.execute("SELECT url FROM bookstack_publications WHERE material_id=? AND state='published'", (ident,)).fetchone() if 'bookstack_publications' in tables else None
        item['bookstack_url'] = book[0] if book and urlsplit(book[0] or '').scheme in {'http', 'https'} else None
    return item


async def detail(request):
    require_material(request)
    item = await asyncio.to_thread(detail_data, request.match_info['ident'])
    if not item:
        raise web.HTTPNotFound(text='Встреча не найдена.')
    if access.enabled() and access.is_admin(request['principal']) and item.get('status')=='failed':
        import stage_retry
        with connect() as db:item['retry']=stage_retry.available(db,item['id'])
    if access.enabled() and item.get('texts',{}).get('raw_text',{}).get('text'):
        try:
            import voice_spool
            item['voice_admin']=access.is_admin(request['principal'])
            result = await asyncio.to_thread(voice_spool.view, request.match_info['ident'], item['texts']['raw_text']['text'])
            if result:
                import app_settings
                result.pop('live_cache',None)
                result['tenths']=await asyncio.to_thread(app_settings.preference,'speakers','tenths')
                if result.get('state')=='ready':
                    import voice_labels
                    annotations=await asyncio.to_thread(voice_labels.labels, item['id'], result)
                    result.update(annotations if item['voice_admin'] else {'labels':annotations['labels']})
                    if not item['voice_admin']:result.pop('version',None)
                result.pop('acoustic28',None)
                if not await asyncio.to_thread(app_settings.preference,'speakers','suggestions'):
                    result.pop('confidence',None)
                    result.pop('names',None)
                    result['names']={}
                else:
                    result['allow_hints']=True
                item['voices']=result
        except Exception as exc:
            logging.warning('Voice preview unavailable (%s)',type(exc).__name__)
    return web.json_response(item)


async def meeting_status(request):
    require_material(request)
    items=await asyncio.to_thread(rows)
    item=next((r for r in items if r['id']==request.match_info['ident']),None)
    if not item:
        raise web.HTTPNotFound(text='Встреча не найдена.')
    return web.json_response(item)


async def material_links(request):
    require_material(request)
    ident = request.match_info['ident']
    item = await asyncio.to_thread(detail_data, ident)
    if not item:
        raise web.HTTPNotFound(text='Встреча не найдена.')
    import identity
    import nextcloud_objects as nc
    import meeting_storage
    with connect() as db:
        material = dict(db.execute('SELECT * FROM materials WHERE id=?', (ident,)).fetchone())
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        protocol = db.execute('SELECT folder,file_name FROM meeting_protocol_files WHERE material_id=?', (ident,)).fetchone() if 'meeting_protocol_files' in tables else None
    links = []
    with identity.service_scope():
        account = identity.credentials()
        base = os.getenv('NEXTCLOUD_PUBLIC_URL', account.base).rstrip('/')
        folder = material['storage_folder'] or ''
        async def native(label, path):
            try:
                target = '/remote.php/dav/files/' + quote(account.uid, safe='') + '/' + nc._safe_path(path)
                status, raw = await nc._request('PROPFIND', target,
                    data=b'<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns"><d:prop><oc:fileid/></d:prop></d:propfind>',
                    extra_headers={'Depth': '0', 'Content-Type': 'application/xml'}, expected=(207, 404), response_limit=65536)
                if status == 207:
                    expected = urlsplit(account.base).path.rstrip('/') + target
                    for response in ET.fromstring(raw).findall('{DAV:}response'):
                        from urllib.parse import unquote
                        if unquote(urlsplit(response.findtext('{DAV:}href') or '').path).rstrip('/') != unquote(expected).rstrip('/'):
                            continue
                        for ps in response.findall('{DAV:}propstat'):
                            if ' 200 ' in (ps.findtext('{DAV:}status') or ''):
                                value = ps.findtext('{DAV:}prop/{http://owncloud.org/ns}fileid') or ''
                                if re.fullmatch(r'[0-9]+', value):
                                    return {'label': label, 'url': base + '/f/' + value}
            except Exception:
                logging.warning('Dashboard source lookup failed')
            return {'label': label, 'url': None}
        tasks = []
        if folder:
            tasks.append(native('Папка встречи', folder))
            for label, field in [('Запись', 'recording_name'), ('Полная расшифровка', 'transcript_name'), ('Проверенная расшифровка', 'checked_name')]:
                name = material.get(field)
                if name:
                    tasks.append(native(label, meeting_storage.artifact_folder(folder, name) + '/' + name))
        if protocol:
            tasks.append(native('Протокол в Nextcloud', protocol['folder'] + '/' + protocol['file_name']))
        links = await asyncio.gather(*tasks)
        if item['bookstack_url']:
            links.append({'label': 'Страница BookStack', 'url': item['bookstack_url']})
    return web.json_response({'links': links})


@web.middleware
async def headers(request, handler):
    try:
        response = await handler(request)
    except web.HTTPException as error:
        response = web.json_response({'error': error.text}, status=error.status) if request.path.startswith('/api/') else error
    except Exception:
        logging.exception('Dashboard request failed')
        response = web.json_response({'error': 'Не удалось прочитать данные. Попробуйте обновить страницу.'}, status=503)
    response.headers.update({'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
        'Referrer-Policy': 'no-referrer', 'X-Frame-Options': 'DENY',
        'Content-Security-Policy': "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"})
    return response


def app():
    import oidc
    application = web.Application(middlewares=[headers,oidc.middleware], client_max_size=513*1024**2)
    oidc.install(application)
    if access.enabled():
        import access_admin
        access_admin.routes(application)
        import trash_api
        trash_api.routes(application)
        import voice_labels
        application.router.add_post('/api/meetings/{ident}/voice-label',voice_labels.save)
    import actions
    actions.routes(application)
    import activity
    activity.routes(application,rows)
    application.router.add_get('/api/meetings', listing)
    application.router.add_get('/api/meetings/{ident}/links', material_links)
    application.router.add_get('/api/meetings/{ident}/status', meeting_status)
    application.router.add_get('/api/meetings/{ident}', detail)
    async def health(request):
        def check():
            with connect() as db:
                db.execute('SELECT id FROM materials LIMIT 1').fetchone()
        await asyncio.to_thread(check)
        return web.json_response({'ok': True})
    application.router.add_get('/health', health)
    application.router.add_get('/', lambda request: web.FileResponse(STATIC / 'index.html'))
    application.router.add_static('/assets/', STATIC)
    return application


if __name__ == '__main__':
    logging.basicConfig(level=logging.WARNING)
    web.run_app(app(), host='0.0.0.0', port=8099, print=None, access_log=None)
