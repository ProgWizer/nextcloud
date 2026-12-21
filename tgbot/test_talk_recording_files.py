"""Verify native notification attribution and conditional DAV file transfer."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from aiohttp import web

import identity
import talk_recording_files as files


class TalkRecordingTransportTests(unittest.IsolatedAsyncioTestCase):
    def test_native_notice_requires_personal_file_and_same_room(self):
        run = {'room_token': 'room123', 'room_id': 9, 'started_at': 1}
        item = {'app': 'spreed', 'user': 'alice', 'object_type': 'recording', 'object_id': 'room123',
                'notification_id': 3, 'datetime': '2026-11-04T10:10:00+00:00',
                'messageRichParameters': {'call': {'type': 'call', 'id': '9'},
                    'file': {'type': 'file', 'id': '31', 'name': 'sample.ogg', 'link': 'https://outside.invalid/'}}}
        self.assertEqual(files.notice(item, 'alice', run)['file_id'], 31)
        self.assertIsNone(files.notice(item, 'bob', run))
        self.assertIsNone(files.notice(item, 'alice', {**run, 'room_id': 10}))
        self.assertIsNone(files.notice(item, 'alice', {**run, 'started_at': 2**31}))
        item['messageRichParameters']['file']['name'] = 'transcript.md'
        self.assertIsNone(files.notice(item, 'alice', run))

    async def test_real_http_search_and_download_rejects_replacement_and_short_body(self):
        href = '/remote.php/dav/files/alice/recordings/sample.ogg'
        clip = b'OggS data'
        response_body, etag, metadata_href = clip, '"version1"', href
        get_requests = 0

        async def search(request):
            self.assertIn('<d:literal>31</d:literal>', await request.text())
            self.assertIn('<d:href>/files/alice</d:href>', await request.text())
            return web.Response(status=207, text=f'''<d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
              <d:response><d:href>{metadata_href}</d:href><d:propstat><d:prop>
              <oc:fileid>31</oc:fileid><oc:size>{len(clip)}</oc:size>
              <d:getetag>{etag}</d:getetag><d:getcontenttype>audio/ogg</d:getcontenttype>
              </d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>''')

        async def get(request):
            nonlocal get_requests
            get_requests += 1
            self.assertEqual(request.headers['If-Match'], etag)
            return web.Response(body=response_body, headers={'ETag': etag})

        app = web.Application()
        app.router.add_route('SEARCH', files.DAV, search)
        app.router.add_get(href, get)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, '127.0.0.1', 0)
        await site.start()
        port = runner.addresses[0][1]
        actor = identity.Credentials(f'http://127.0.0.1:{port}', 'alice', 'alice', 'fixture')
        with identity.acting_as(101), patch.object(identity, 'credentials', return_value=actor):
            with tempfile.TemporaryDirectory() as temp:
                output = Path(temp) / 'source.ogg'
                version = await files.file_version(31)
                await files.download(version, output)
                self.assertEqual(output.read_bytes(), clip)
                output.unlink()
                etag = '"replacement"'
                with self.assertRaisesRegex(ValueError, 'изменилась'):
                    await files.download(version, output)
                self.assertEqual(get_requests, 1)
                etag = '"version1"'
                response_body = clip[:-1]
                with self.assertRaises(ValueError):
                    await files.download(version, output)
                self.assertFalse(output.exists())
                metadata_href = href.replace('/alice/', '/bob/')
                with self.assertRaises(ValueError):
                    await files.file_version(31)
