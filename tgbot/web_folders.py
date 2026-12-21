"""Manage actual project directories; archive empty directories without data loss."""
import secrets
from urllib.parse import unquote, urlsplit
import xml.etree.ElementTree as ET
import identity
import nextcloud_objects as nc
import project_folders as folders
import workflow_store as store

async def listing():
    result=await folders.catalogue(include_legacy=True)
    with store._connect() as db:
        paths=[r[0] for r in db.execute('SELECT storage_folder FROM materials') if r[0]]
    for p in result:
        prefix=folders.root()+'/'+p['title']+'/'
        p['label']=p['title']
        p['meetings']=sum(x.startswith(prefix) for x in paths)
        with identity.service_scope():
            p['url']=nc.file_browser_url(str(p['id']))
        p['protected']=p['title']==folders.DEFAULT
    return {'folders':result}

async def remove(value):
    if value.get('confirm') is not True:
        raise ValueError('Подтвердите удаление пустой папки.')
    p=next((p for p in await folders.catalogue(include_legacy=True) if p['id']==int(value['folder_id'])),None)
    if not p or p['title']!=value.get('title'):
        raise ValueError('Папка изменилась. Обновите список.')
    if p['title']==folders.DEFAULT:
        raise ValueError('Папка «Встречи» используется по умолчанию и не удаляется.')
    source=folders.root()+'/'+p['title']
    with store._connect() as db:
        if any(r[0] and (r[0]==source or r[0].startswith(source+'/')) for r in db.execute('SELECT storage_folder FROM materials')):
            raise ValueError('В папке есть встречи. Сначала перенесите их в другую папку.')
        if db.execute("SELECT 1 FROM telemost_jobs WHERE state IN ('queued','submitted') LIMIT 1").fetchone() or db.execute("SELECT 1 FROM media_jobs WHERE state IN ('queued','running') LIMIT 1").fetchone():
            raise ValueError('Дождитесь завершения активных записей и обработок, затем повторите удаление.')
    with identity.service_scope():
        target=folders.path(source)
        status,raw=await nc._request('PROPFIND',target,
            data=b'<d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/></d:prop></d:propfind>',
            extra_headers={'Depth':'1','Content-Type':'application/xml'},expected=(207,),response_limit=1000000)
        own=unquote(target).rstrip('/')
        for response in ET.fromstring(raw).findall('{DAV:}response'):
            href=unquote(urlsplit(response.findtext('{DAV:}href') or '').path).rstrip('/')
            if href!=own:
                raise ValueError('Папка не пустая. Перенесите её содержимое через Nextcloud перед удалением.')
        # MOVE preserves even a file added concurrently after the empty check.
        archive='Транскрибатор_тест/Архив папок'
        await nc._request('MKCOL',folders.path(archive),expected=(201,405))
        dest=folders.path(archive+'/'+p['title']+' — '+secrets.token_hex(6))
        await nc._request('MOVE',target,extra_headers={'Destination':identity.credentials().base.rstrip('/')+dest,'Overwrite':'F'},expected=(201,204))
    return {'message':'Папка «'+p['title']+'» удалена из списка. Она сохранена в «Транскрибатор_тест → Архив папок».'}
