import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, AsyncMock
from contextlib import nullcontext
from types import SimpleNamespace

from aiohttp.test_utils import TestClient, TestServer
import workflow_store as store
import server


class DashboardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.env = patch.dict(os.environ, {'REVIEW_DB_PATH': str(Path(self.temp.name) / 'state.db')})
        self.env.start();self.addCleanup(self.env.stop)
        store.initialize()
        self.ident = store.create_material(101, 'Телемост · Логистика', 'meeting')
        store.update_material(self.ident, 101, status='passed', protocol_text='# Протокол\n\nТест', raw_text='<script>test</script>')
        with store._connect() as db:
            db.execute('UPDATE materials SET storage_folder=? WHERE id=?',
                       ('Транскрибатор_тест/Записи и встречи/Логистика/24-11-2026/Планёрка — 12:00', self.ident))
        self.failed = store.create_material(101, 'Ошибка', 'meeting')
        store.update_material(self.failed, 101, status='failed')
        self.client = TestClient(TestServer(server.app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_search_is_case_insensitive_and_list_does_not_leak_transcripts(self):
        response = await self.client.get('/api/meetings?q=ЛОГИСТИКА')
        self.assertEqual(response.status, 200)
        result = await response.json()
        self.assertEqual(result['total'], 1)
        self.assertEqual(result['items'][0]['state'], 'ready')
        self.assertNotIn('raw_text', result['items'][0])
        self.assertNotIn('user_id', result['items'][0])
        self.assertEqual(response.headers['Cache-Control'], 'no-store')

    async def test_invalid_dates_and_state_return_controlled_errors(self):
        for query in ['from=not-a-date', 'state=unknown', 'page=bad', 'from=2026-12-01&to=2026-11-01']:
            response = await self.client.get('/api/meetings?' + query)
            self.assertEqual(response.status, 400)
            self.assertIn('error', await response.json())

    async def test_detail_and_missing_id_and_mutations(self):
        response = await self.client.get('/api/meetings/' + self.ident)
        detail = await response.json()
        self.assertEqual(detail['texts']['raw_text']['text'], '<script>test</script>')
        self.assertEqual((await self.client.get('/api/meetings/not-found')).status, 404)
        self.assertEqual((await self.client.post('/api/meetings/' + self.ident, json={'title': 'changed'})).status, 405)
        self.assertEqual(store.get_material(self.ident, 101)['source_name'], 'Телемост · Логистика')

    async def test_pagination_and_filter_empty_state(self):
        for n in range(13):store.create_material(101, 'Встреча ' + str(n), 'meeting')
        result = await (await self.client.get('/api/meetings?page=2')).json()
        self.assertEqual((result['page'], result['pages'], len(result['items'])), (2, 2, 5))
        result = await (await self.client.get('/api/meetings?project=missing')).json()
        self.assertEqual((result['total'], result['items']), (0, []))

    def test_database_handle_cannot_mutate_production_state(self):
        import sqlite3
        with server.connect() as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("UPDATE materials SET source_name='bad'")

    async def test_completed_transcript_is_not_reported_as_perpetually_processing(self):
        ident = store.create_material(101, 'Текст без протокола', 'meeting')
        store.update_material(ident, 101, status='passed', checked_text='Проверенная копия')
        item = next(x for x in server.rows() if x['id'] == ident)
        self.assertEqual((item['state'], item['state_label']), ('ready', 'Расшифровка готова'))

    async def test_links_use_matching_native_id(self):
        import nextcloud_objects as nc
        import identity
        async def request(method, path, **kwargs):
            xml=f'<d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns"><d:response><d:href>{path}</d:href><d:propstat><d:prop><oc:fileid>1234</oc:fileid></d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>'
            return 207, xml.encode()
        with patch.object(identity, 'service_scope', return_value=nullcontext()), \
             patch.object(identity, 'credentials', return_value=SimpleNamespace(uid='bot', base='https://cloud.example')), \
             patch.object(nc, '_request', new=AsyncMock(side_effect=request)), \
             patch.dict(os.environ, {'NEXTCLOUD_PUBLIC_URL': 'https://cloud.example'}):
            response = await self.client.get('/api/meetings/' + self.ident + '/links')
            result = await response.json()
        self.assertEqual(result['links'][0]['url'], 'https://cloud.example/f/1234')

    async def test_static_app_has_no_external_resources_or_html_injection_sink(self):
        response = await self.client.get('/')
        self.assertEqual(response.status, 200)
        html = await response.text()
        self.assertIn('lang="ru"', html)
        script = (server.STATIC / 'app.js').read_text()
        self.assertNotIn('innerHTML', script)
        self.assertNotRegex(html, r'''(?:src|href)=["']https?://''')




    async def test_live_status_has_concrete_failure_without_transcripts(self):
        with store._connect() as db:
            db.execute("UPDATE materials SET failure_stage='no_speech' WHERE id=?",(self.failed,))
        result=await (await self.client.get('/api/meetings/'+self.failed+'/status')).json()
        self.assertEqual(result['state_label'],'Речь не распознана')
        self.assertNotIn('texts',result)
        self.assertNotIn('raw_text',result)


if __name__ == '__main__':unittest.main()
