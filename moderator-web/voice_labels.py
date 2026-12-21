"""Admin corrections keyed by exact word spans, independent of cluster numbering."""
import asyncio, json, re, time
from aiohttp import web
import web_commands as commands
import voice_spool as spool

def keys(result):
    spans, groups, pos = {}, {}, 0
    for i, row in enumerate(result['rows']):
        end = pos + row['words']
        span = f'{pos}-{end}'
        spans[str(i)] = 'line:' + span
        spans['mask-'+str(i)] = 'mask:' + span
        if re.fullmatch(r'(?:Голос|Спикер) \d+', row['speaker']):
            groups.setdefault(row['speaker'], []).append(span)
        pos = end
    for speaker, parts in groups.items():
        spans[speaker] = 'group:' + spool.digest(','.join(parts))
    return spans

def labels(ident,result,change=None,actor=None):
    if result.get('acoustic28'):
        import server
        from refine28 import refine
        original=keys(result)
        with server.connect() as db:
            presence=db.execute('SELECT peak_humans FROM call_presence WHERE material_id=?',(ident,)).fetchone() if db.execute("SELECT 1 FROM sqlite_master WHERE name='call_presence'").fetchone() else None
        with commands.connect() as db:
            anchors=set()
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='voice_labels'").fetchone():
                anchors={r[0] for r in db.execute('SELECT anchor FROM voice_labels WHERE material_id=? AND sha=?',(ident,result['sha']))}
        refine(result,presence[0] if presence else None,{k for k,v in original.items() if v in anchors})
    mapping=keys(result)
    version=spool.digest(result['sha']+json.dumps(mapping,sort_keys=True))
    with commands.connect() as db:
        if change is not None:
            db.execute('BEGIN IMMEDIATE')
            import meeting_trash
            meeting_trash.require_available(ident)
            db.execute('''CREATE TABLE IF NOT EXISTS voice_labels(
                material_id TEXT,sha TEXT,anchor TEXT,label TEXT,actor TEXT,updated INTEGER,
                PRIMARY KEY(material_id,sha,anchor))''')
        elif not db.execute("SELECT 1 FROM sqlite_master WHERE name='voice_labels'").fetchone():
            return dict(version=version,labels={})
        saved=dict(db.execute('SELECT anchor,label FROM voice_labels WHERE material_id=? AND sha=?',(ident,result['sha'])))
        if change is not None:
            key=change.get('key')
            if not isinstance(key,str) or key not in mapping or change.get('version')!=version:
                raise ValueError('Разметка изменилась. Откройте встречу заново.')
            value=change.get('value')
            if not isinstance(value,str) or len(value)>80 or any(ord(c)<32 for c in value):
                raise ValueError('Проверьте подпись. Допустимо до 80 символов.')
            value=value.strip()
            anchor=mapping[key]
            if saved.get(anchor,'') not in (change.get('previous'),value):
                raise ValueError('Подпись уже изменена. Откройте встречу заново.')
            params=(ident,result['sha'],anchor)
            if value:
                db.execute('INSERT OR REPLACE INTO voice_labels VALUES(?,?,?,?,?,?)',(*params,value,actor,int(time.time())))
            else:
                db.execute('DELETE FROM voice_labels WHERE material_id=? AND sha=? AND anchor=?',params)
            return {'ok':True}
        return dict(version=version,labels={k:saved[v] for k,v in mapping.items() if v in saved},
                    unmatched=len(saved.keys()-set(mapping.values())))

async def save(request):
    import server,web_access as access
    from actions import csrf
    csrf(request)
    if not access.enabled() or not access.is_admin(request['principal']):raise web.HTTPForbidden()
    server.require_material(request)
    if not request.content_length or request.content_length>4096:raise web.HTTPBadRequest()
    data=await request.json()
    if not isinstance(data,dict):raise web.HTTPBadRequest()
    ident=request.match_info['ident']
    def apply():
        with server.connect() as db:
            row=db.execute("SELECT raw_text FROM materials WHERE kind='meeting' AND id=?",(ident,)).fetchone()
        result=spool.view(ident,row[0]) if row else None
        if not result or result['state']!='ready':raise ValueError('Разметка недоступна. Обновите встречу.')
        return labels(ident,result,data,request['principal']['id'])
    try:return web.json_response(await asyncio.to_thread(apply))
    except ValueError as exc:return web.json_response({'error':str(exc)},status=409)
