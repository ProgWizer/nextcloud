"""Exercise initial policy loading twice with an in-memory DAV server."""
import asyncio
import os
import bootstrap
import nextcloud_objects as nc

storage = {}
async def request(method, path, **kwargs):
    if method == 'MKCOL':
        return 201, b''
    if method == 'PUT':
        assert kwargs['extra_headers']['If-None-Match'] == '*'
        if path in storage:
            return 412, b''
        storage[path] = kwargs['data']
        return 201, b''
    assert method == 'GET'
    return (200, storage[path]) if path in storage else (404, b'')

async def shares(*args, **kwargs):
    if "sharees?" in args[1]:
        return {"exact": {"users": [{"value": {"shareWith": "testuser"}}]}}
    return []

if __name__ == '__main__':
    os.environ.update(WEB_ADMIN_UID='testuser', NEXTCLOUD_PASSWORD='dummy',
                      NEXTCLOUD_USER='meeting_bot', WEB_BITRIX_AUTHOR='321',
                      BITRIX_RECORDING_NEXTCLOUD_UID='testuser',
                      BITRIX_WEBHOOK_FILE='/tmp/fakebitrix')
    with open('/tmp/fakebitrix', 'w') as f:
        f.write('https://example.bitrix24.ru/rest/321/test/')
    nc._request, nc._json = request, shares
    bootstrap.init()
    asyncio.run(bootstrap.cloud())
    assert len(storage) == 4
    before = storage.copy()
    asyncio.run(bootstrap.cloud())
    assert storage == before
