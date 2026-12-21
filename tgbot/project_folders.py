"""Project choices are immediate Nextcloud directories, never Deck boards."""
import re
from urllib.parse import quote, unquote, urlsplit
import xml.etree.ElementTree as ET
import identity
import nextcloud_objects as nc

ROOT = 'Транскрибатор_тест/Записи и встречи'
DEFAULT = 'Встречи'
def root():
    import app_settings
    return app_settings.path('recordings')


def name(value):
    value = ' '.join(str(value).split())
    if not value or value in {'.', '..'} or len(value) > 120 or re.search(r'[\\/:*?"<>|\x00-\x1f\x7f]', value):
        raise ValueError('Название папки должно быть коротким, без слешей и служебных символов.')
    return value

def path(value):
    return '/remote.php/dav/files/' + quote(identity.credentials().uid, safe='') + '/' + nc._safe_path(value)

async def catalogue(include_legacy=False):
    with identity.service_scope():
        target = path(root())
        status, raw = await nc._request('PROPFIND', target,
            data=b'<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns"><d:prop><d:resourcetype/><oc:fileid/></d:prop></d:propfind>',
            extra_headers={'Depth':'1','Content-Type':'application/xml'}, expected=(207,404), response_limit=1000000)
    if status == 404:
        return []
    prefix = unquote(target).rstrip('/') + '/'
    result = []
    for response in ET.fromstring(raw).findall('{DAV:}response'):
        href = unquote(urlsplit(response.findtext('{DAV:}href') or '').path).rstrip('/')
        title = href.removeprefix(prefix)
        if not href.startswith(prefix) or not title or '/' in title:
            continue
        for ps in response.findall('{DAV:}propstat'):
            if ' 200 ' not in (ps.findtext('{DAV:}status') or ''):
                continue
            prop = ps.find('{DAV:}prop')
            ident = prop.findtext('{http://owncloud.org/ns}fileid')
            if prop.find('{DAV:}resourcetype/{DAV:}collection') is not None and re.fullmatch(r'\d+', ident or ''):
                result.append({'id':int(ident), 'title':title, 'label':DEFAULT if title=='Входящие' else title,
                               'folder_based':True})
    if not include_legacy and any(p['title']==DEFAULT for p in result):
        result=[p for p in result if p['title']!='Входящие']
    return sorted(result, key=lambda x:x['label'].casefold())

async def create(title):
    title = name(title)
    if title == 'Входящие':
        title = DEFAULT
    with identity.service_scope():
        await nc._request('MKCOL', path(root()+'/'+title), expected=(201,405))
    found = next((p for p in await catalogue() if p['title'] == title), None)
    if not found:
        raise ValueError('Папка не подтверждена Nextcloud. Обновите список проектов.')
    return found

async def choose(ident):
    found = next((p for p in await catalogue() if p['id'] == int(ident)), None)
    if not found:
        raise ValueError('Папка проекта больше недоступна. Обновите список.')
    return found
