import asyncio
from contextlib import nullcontext
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, AsyncMock
from types import SimpleNamespace

from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer
import actions
import server
import web_commands as commands
import web_workflow as workflow
import project_folders


class ActionsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.env=patch.dict(os.environ,{'WEB_STATE_PATH':self.temp.name});self.env.start();self.addCleanup(self.env.stop)
        commands.initialize()
        self.client=TestClient(TestServer(server.app()));await self.client.start_server();self.addAsyncCleanup(self.client.close)
    async def login(self):
        r=await self.client.get('/api/session')
        self.assertEqual(r.status,200)
        self.assertEqual((await r.json())['access'],'shared')
    async def test_visitor_can_submit_and_read_results_without_login(self):
        async def immediate(ident,admin=False):return web.json_response(commands.result(ident),status=202)
        with patch.object(actions,'response',side_effect=immediate):
            r=await self.client.post('/api/commands/projects',json={},headers={'X-Requested-With':'Transcriber','Idempotency-Key':'c'*32})
            self.assertEqual(r.status,202)
        self.assertEqual((await self.client.get('/api/commands/'+'c'*32)).status,200)
    async def test_cross_site_commands_are_rejected(self):
        self.assertEqual((await self.client.post('/api/commands/projects',json={})).status,403)
        r=await self.client.post('/api/commands/projects',json={},headers={'X-Requested-With':'Transcriber','Origin':'https://attacker.example','Idempotency-Key':'a'*32})
        self.assertEqual(r.status,403)
    async def test_login_form_and_password_endpoint_are_removed(self):
        r=await self.client.post('/api/session',json={'code':'unused'},headers={'X-Requested-With':'Transcriber'})
        self.assertEqual(r.status,405)
        html=await (await self.client.get('/')).text()
        self.assertNotIn('login-dialog',html)
        self.assertNotIn('auth-button',html)
    async def test_command_is_idempotent_and_payload_bound(self):
        await self.login()
        async def immediate(ident,admin=False):return web.json_response(commands.result(ident),status=202)
        headers={'X-Requested-With':'Transcriber','Idempotency-Key':'a'*32}
        with patch.object(actions,'response',side_effect=immediate):
            for i in range(2):self.assertEqual((await self.client.post('/api/commands/projects',json={},headers=headers)).status,202)
            self.assertEqual((await self.client.post('/api/commands/people',json={'query':'Имя'},headers=headers)).status,409)
        with commands.connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM commands').fetchone()[0],1)
    async def test_upload_rejects_executables_and_queues_media(self):
        await self.login()
        form=FormData();form.add_field('file',b'test',filename='file.exe')
        r=await self.client.post('/api/upload',data=form,headers={'X-Requested-With':'Transcriber'});self.assertEqual(r.status,400)
        form=FormData();form.add_field('file',b'fake-media',filename='file.mp3')
        async def immediate(ident,admin=False):return web.json_response(commands.result(ident),status=202)
        with patch.object(actions,'response',side_effect=immediate),patch.object(actions.shutil,'disk_usage',return_value=SimpleNamespace(free=2*1024**3)):
            r=await self.client.post('/api/upload?title=Meeting',data=form,headers={'X-Requested-With':'Transcriber'})
            self.assertEqual(r.status,202);value=await r.json()
        with commands.connect() as db:row=db.execute('SELECT * FROM commands WHERE id=?',(value['id'],)).fetchone()
        payload=json.loads(row['payload']);self.assertEqual(payload['title'],'Meeting');self.assertEqual(payload['size'],10)
        self.assertEqual((Path(self.temp.name)/'uploads'/payload['stored']).read_bytes(),b'fake-media')
    async def test_previews_become_stale_if_text_changes(self):
        item={'id':'meeting','source_name':'Планёрка','protocol_text':'Text','generation_state':'done'}
        with patch.object(workflow,'snapshot',new_callable=AsyncMock,return_value={'text':'## Краткие итоги\nИтоги','version':'v1'}), \
             patch.object(workflow,'participant_ids',return_value=['103']), \
             patch.object(workflow,'names',new_callable=AsyncMock,return_value={'103':'Транскрибатор'}):
            preview=await workflow.preview(item)
        with patch.object(workflow,'snapshot',new_callable=AsyncMock,return_value={'text':'changed','version':'v2'}), \
             patch.object(workflow,'participant_ids',return_value=['103']):
            with self.assertRaisesRegex(ValueError,'изменились'):await workflow.confirm(item,preview['token'])
    async def test_confirm_is_one_time_and_uses_existing_dispatcher(self):
        item={'id':'meeting','source_name':'Планёрка','protocol_text':'Text','generation_state':'done'}
        with patch.object(workflow,'snapshot',new_callable=AsyncMock,return_value={'text':'## Краткие итоги\nИтоги','version':'v1'}), \
             patch.object(workflow,'participant_ids',return_value=['103']), \
             patch.object(workflow,'names',new_callable=AsyncMock,return_value={'103':'Транскрибатор'}), \
             patch('bitrix_review.deliver',new_callable=AsyncMock,return_value={'sent':1,'skipped':0,'uncertain':0,'recipients':{'sent':['103'],'skipped':[],'uncertain':[]}}) as send:
            preview=await workflow.preview(item)
            await workflow.confirm(item,preview['token'])
            self.assertEqual(send.await_count,1)
            self.assertEqual(set(send.call_args.args[2]),{'103'})
            with self.assertRaises(ValueError):await workflow.confirm(item,preview['token'])
            self.assertEqual(send.await_count,1)
    async def test_explicit_recipients_do_not_change_attendance(self):
        item={'id':'meeting','source_name':'Планёрка','protocol_text':'Text','generation_state':'done'}
        with patch.object(workflow,'snapshot',AsyncMock(return_value={'text':'Text','version':'v1'})), patch.object(workflow,'participant_ids',return_value=['103']), patch.object(workflow,'names',AsyncMock(return_value={'91':'Иван'})), patch('bitrix_review.deliver',AsyncMock(return_value={'sent':1,'skipped':0,'uncertain':0,'recipients':{'sent':['91'],'skipped':[],'uncertain':[]}})) as send:
            preview=await workflow.preview(item,['91','91'])
            self.assertEqual([p['id'] for p in preview['recipients']],['91'])
            with commands.connect() as db:payload=json.loads(db.execute('SELECT payload FROM previews WHERE id=?',(preview['token'],)).fetchone()[0])
            self.assertEqual(payload['participants'],['103'])
            await workflow.confirm(item,preview['token']);self.assertEqual(set(send.call_args.args[2]),{'91'})
    async def test_empty_recipients_cannot_send(self):
        item={'id':'meeting','source_name':'Планёрка','protocol_text':'Text','generation_state':'done'}
        with patch.object(workflow,'snapshot',AsyncMock(return_value={'text':'Text','version':'v1'})),patch.object(workflow,'participant_ids',return_value=[]),patch('bitrix_review.deliver',AsyncMock()) as send:
            preview=await workflow.preview(item,[])
            with self.assertRaisesRegex(ValueError,'получателя'):await workflow.confirm(item,preview['token'])
            send.assert_not_awaited()
    async def test_invalid_recipient_ids_rejected(self):
        item={'protocol_text':'Text','generation_state':'done'}
        with patch.object(workflow,'snapshot',AsyncMock(return_value={'text':'Text','version':'v1'})),patch.object(workflow,'participant_ids',return_value=[]):
            for ids in [['-1'],['x'],[True],['1']*201]:
                with self.assertRaises(ValueError):await workflow.preview(item,ids)
    async def test_save_conflict_does_not_write(self):
        item={'id':'meeting','protocol_text':'old','generation_state':'done'}
        with patch.object(workflow,'material',return_value=item),patch.object(workflow,'snapshot',new_callable=AsyncMock,return_value={'version':'new'}), \
             patch.object(workflow.nc,'_request',new_callable=AsyncMock) as request:
            with self.assertRaisesRegex(ValueError,'изменён'):await workflow.save(item,{'version':'old','text':'changed'})
            request.assert_not_awaited()
    async def test_folder_names_are_validated(self):
        for value in ['../project','a/b','a\\b','..','', 'a:b']:
            with self.assertRaises(ValueError):project_folders.name(value)
        self.assertEqual(project_folders.name(' Логистика  отдела '),'Логистика отдела')
    async def test_saved_version_updates_canonical_protocol_and_keeps_history(self):
        import workflow_store as store
        import protocol_storage
        with patch.dict(os.environ,{'REVIEW_DB_PATH':str(Path(self.temp.name)/'bot.sqlite3'),'WEB_ADMIN_UID':'admin'}):
            store.initialize()
            ident=store.create_material(103,'Встреча','meeting')
            store.update_material(ident,103,protocol_text='Old',status='passed')
            with store._connect() as db:
                db.execute("UPDATE materials SET generation_state='done' WHERE id=?",(ident,))
            item=store.get_material(ident,103)
            with patch.object(protocol_storage,'info',return_value={'folder':'folder'}), \
                 patch('identity.service_scope',return_value=nullcontext()),patch('identity.credentials',return_value=SimpleNamespace(uid='service')), \
                 patch.object(workflow.nc,'_request',new_callable=AsyncMock,side_effect=[(200,b'Old',{'ETag':'"v1"'}),(204,b''),(200,b'New')]) as request:
                result=await workflow.save(item,{'text':'New','version':workflow.digest('Old')})
                self.assertEqual(result['version'],workflow.digest('New'))
                self.assertEqual(request.call_args_list[1].kwargs['extra_headers']['If-Match'],'"v1"')
            self.assertEqual(store.get_material(ident,103)['protocol_text'],'New')
            with commands.connect() as db:
                self.assertEqual([r[0] for r in db.execute('SELECT content FROM versions ORDER BY id')],['Old','New'])
    async def test_projects_are_dav_directories_not_deck(self):
        target='/remote.php/dav/files/service/'+workflow.nc._safe_path(project_folders.ROOT)
        raw=('''<d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns"><d:response><d:href>'''+target+'''/Логистика/</d:href><d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype><oc:fileid>55</oc:fileid></d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>''').encode()
        with patch('identity.service_scope',return_value=nullcontext()),patch('identity.credentials',return_value=SimpleNamespace(uid='service')), \
             patch.object(workflow.nc,'_request',new_callable=AsyncMock,return_value=(207,raw)) as request:
            result=await project_folders.catalogue()
            self.assertEqual(result[0]['title'],'Логистика');self.assertEqual(result[0]['id'],55)
            self.assertEqual(request.call_args.args[0],'PROPFIND')
    async def test_automatic_project_routing_uses_folder_catalogue(self):
        import telemost_jobs
        with patch.object(project_folders,'catalogue',new_callable=AsyncMock,return_value=[{'id':55,'title':'Логистика','folder_based':True}]), \
             patch.object(telemost_jobs,'project_aliases',new_callable=AsyncMock,return_value={}), \
             patch.object(workflow.nc,'list_boards',side_effect=AssertionError('Must not read Deck')):
            project,title=await telemost_jobs.project_from_title('Логистика — Планёрка')
            self.assertEqual(project['id'],55);self.assertEqual(title,'Планёрка')
    async def test_old_default_scope_keeps_its_permissions(self):
        import access_groups
        policy={'groups':[{'rights':{'read':True},'scopes':['Входящие'],'uids':['person']}]}
        with patch.object(access_groups,'section',return_value='Встречи'):
            self.assertEqual(access_groups.members('read',{},policy=policy),{'person'})
