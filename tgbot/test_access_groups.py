"""Logical group parsing, last-good policy, scoped actions and native grants."""
import copy
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import access_groups as ag
import identity
import workflow_store as store

SERVER = 'https://cloud.example'
TEXT = '''# Доступы
## Группа: log
Участники: nextcloud:alice; bitrix:91
Разделы: Логистика
Материалы: чтение
Итоги: редактирование
Wiki: доступ
Настройки: нет
BookStack: да
'''


class LogicalAccessTests(unittest.IsolatedAsyncioTestCase):
    def test_active_files_are_colocated_and_legacy_list_is_in_archive(self):
        import bitrix_access,bookstack_access
        self.assertEqual(ag.FOLDER,ag.SETTINGS_ROOT+'/Доступы')
        self.assertEqual(bitrix_access.ACCOUNT_FOLDER,ag.FOLDER)
        self.assertEqual(bookstack_access.FOLDER,ag.FOLDER+'/Архив')

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        env = patch.dict(os.environ,{'REVIEW_DB_PATH':str(Path(self.temp.name)/'state.sqlite3'),
            'NEXTCLOUD_BASE_URL':SERVER,'NEXTCLOUD_PUBLIC_URL':SERVER},clear=True)
        env.start();self.addCleanup(env.stop)
        store.initialize();ag.initialize()
        cred = patch('identity.credentials',return_value=identity.Credentials(SERVER,'meeting_bot','meeting_bot','fixture'))
        cred.start();self.addCleanup(cred.stop)

    def policy(self, *, scope='Логистика', rights=None, uid='alice'):
        g=ag.parse(TEXT)[0]
        g.pop('members');g.update(uids=[uid],scopes=[scope])
        if rights:g['rights'].update(rights)
        p={'groups':[g],'accounts':{'91':'alice','103':'owner'}}
        with store._connect() as db:
            db.execute('INSERT OR REPLACE INTO access_group_policy VALUES(?,?,?,0,\'\')',(SERVER,json.dumps(p),'fixture'))
        return p

    def material(self, scope='Логистика'):
        ident=store.create_material(101,'Fixture','meeting')
        with store._connect() as db:
            db.execute('UPDATE materials SET storage_folder=? WHERE id=?',
                       (f'Транскрибатор_тест/Записи и встречи/{scope}/23-11-2026/Test — 12:00',ident))
        return store.get_material(ident,101)

    def test_readable_blocks_and_empty_group(self):
        self.assertEqual(ag.parse(TEXT)[0]['members'],['bitrix:91','nextcloud:alice'])
        g=ag.parse(TEXT.replace('nextcloud:alice; bitrix:91','—'))[0]
        self.assertEqual(g['members'],[])

    def test_invalid_fields_and_identity_guesses_are_rejected(self):
        for text in [TEXT.replace('nextcloud:alice; bitrix:91','Александр Шелягин'),
                     TEXT.replace('Настройки: нет','Настройки: может быть'),
                     TEXT.replace('Wiki: доступ','Wiki: readwrite'),
                     TEXT.replace('Разделы: Логистика','Разделы: *; Логистика'),
                     TEXT.replace('Итоги: редактирование\n',''),
                     TEXT+'Материалы: чтение\n',TEXT+TEXT,
                     TEXT.replace('log','../log'),TEXT.replace('Настройки: нет','Настройки: да')]:
            with self.subTest(text=text),self.assertRaises(ValueError):ag.parse(text)

    def test_scopes_are_exact_and_group_rights_add_up(self):
        p=self.policy()
        self.assertEqual(ag.members('материалы',self.material(),policy=p),{'alice'})
        self.assertEqual(ag.members('материалы',self.material('Логистика2'),policy=p),set())
        extra=copy.deepcopy(p['groups'][0]);extra.update(uids=['bob'],scopes=['*']);p['groups'].append(extra)
        self.assertEqual(ag.members('материалы',self.material(),policy=p),{'alice','bob'})
        self.assertEqual(ag.members('материалы',self.material('Входящие'),policy=p),{'bob'})

    async def test_refresh_resolves_both_account_forms_without_creating_groups(self):
        with patch('bitrix_access.read_admin_setting',new=AsyncMock(return_value=TEXT)), \
             patch('bitrix_access.load_mapping',new=AsyncMock(return_value={'91':'alice'})), \
             patch('bitrix_schedule.enabled',return_value=False), \
             patch('nextcloud_objects._json',new=AsyncMock(return_value={'exact':{'users':[{'value':{'shareWith':'alice'}}]}})) as api:
            p=await ag.refresh()
        self.assertEqual(p['groups'][0]['uids'],['alice'])
        self.assertTrue(all(c.args[0]=='GET' and '/sharees?' in c.args[1] for c in api.await_args_list))

    async def test_bad_config_or_missing_account_keeps_last_good_after_restart(self):
        original=self.policy()
        with patch('bitrix_access.read_admin_setting',new=AsyncMock(return_value=TEXT.replace('BookStack: да','BookStack: ???'))):
            self.assertEqual(await ag.refresh(),original)
        # A freshly reread snapshot is durable, not only process-local state.
        self.assertEqual(ag.current(SERVER),original)
        with patch('bitrix_access.read_admin_setting',new=AsyncMock(return_value=TEXT)), \
             patch('bitrix_access.load_mapping',new=AsyncMock(return_value={})), \
             patch('bitrix_schedule.enabled',return_value=False):
            self.assertEqual(await ag.refresh(),original)
        with store._connect() as db:
            self.assertIn('нет связки',db.execute('SELECT last_error FROM access_group_policy').fetchone()[0])

    async def test_unknown_nc_account_does_not_change_policy(self):
        original=self.policy()
        with patch('bitrix_access.read_admin_setting',new=AsyncMock(return_value=TEXT.replace('alice','missing'))), \
             patch('bitrix_access.load_mapping',new=AsyncMock(return_value={'91':'missing'})), \
             patch('bitrix_schedule.enabled',return_value=False), \
             patch('nextcloud_objects._json',new=AsyncMock(return_value={'exact':{'users':[]}})):
            self.assertEqual(await ag.refresh(),original)

    async def test_publication_checks_material_scope_even_for_forged_button(self):
        import bookstack_access as access
        self.policy()
        allowed=self.material();other=self.material('Отдел кадров')
        await access.require_admin('91',material_id=allowed['id'])
        with self.assertRaises(ValueError):await access.require_admin('91',material_id=other['id'])
        with self.assertRaises(ValueError):await access.require_admin('103',material_id=allowed['id'])
        with self.assertRaises(ValueError):await access.require_admin('91')

    async def test_empty_policy_is_authoritative_over_legacy_admin_file(self):
        import bookstack_access as access
        self.policy(rights={'bookstack':False})
        with patch.object(access,'admins',new=AsyncMock(return_value={'91'})),self.assertRaises(ValueError):
            await access.require_admin('91',material_id=self.material()['id'])

    def test_settings_admins_are_derived_without_telegram_membership(self):
        self.policy(scope='*',rights={'настройки':True},uid='bob')
        self.assertEqual(ag.settings_admins(SERVER),{'bob'})
        import bitrix_access
        self.assertIn('bob',bitrix_access.admin_uids(SERVER))

    def native_api(self, initial=None):
        shares=copy.deepcopy(initial or [])
        async def api(method,path,**kwargs):
            if method=='GET':return copy.deepcopy(shares)
            if method=='POST':
                data=kwargs['json_data'];self.assertEqual(data['shareType'],0)
                v={'id':max([s['id'] for s in shares]+[0])+1,'path':data['path'],
                   'share_type':0,'share_with':data['shareWith'],'permissions':data['permissions']}
                shares.append(v);return v
            if method=='PUT':
                ident=int(path.split('/')[-1].split('?')[0]);s=next(v for v in shares if v['id']==ident)
                s['permissions']=kwargs['json_data']['permissions'];return s
            raise AssertionError(method)
        async def request(method,path,**kwargs):
            self.assertEqual(method,'DELETE')
            ident=int(path.split('/')[-1].split('?')[0]);shares[:]=[v for v in shares if v['id']!=ident]
            return 200,b''
        return shares,patch('nextcloud_objects._json',new=AsyncMock(side_effect=api)),patch('nextcloud_objects._request',new=AsyncMock(side_effect=request))

    async def test_bot_grant_is_revoked_without_touching_manual_grant(self):
        folder='Транскрибатор_тест/Записи и встречи/Логистика/23-11-2026/Test'
        shares,api,req=self.native_api([{'id':7,'path':'/'+folder,'share_type':0,'share_with':'manual','permissions':1}])
        with api,req:
            await ag.sync_shares(folder,{'alice':1})
            self.assertEqual({v['share_with'] for v in shares},{'alice','manual'})
            await ag.sync_shares(folder,{})
            self.assertEqual({v['share_with'] for v in shares},{'manual'})

    async def test_existing_read_share_is_restored_after_editor_right_revocation(self):
        folder='Транскрибатор_тест/Настройки бота'
        shares,api,req=self.native_api([{'id':7,'path':'/'+folder,'share_type':0,'share_with':'alice','permissions':1}])
        with api,req:
            await ag.sync_shares(folder,{'alice':7});self.assertEqual(shares[0]['permissions'],7)
            await ag.sync_shares(folder,{});self.assertEqual(shares[0]['permissions'],1)

    async def test_revocation_follows_native_share_when_meeting_moves(self):
        before='Транскрибатор_тест/Записи и встречи/Логистика/23-11-2026/Test'
        after=before.replace('Логистика','Другой раздел')
        shares,api,req=self.native_api()
        with api,req:
            await ag.sync_shares(before,{'alice':1})
            shares[0]['path']='/'+after
            await ag.sync_shares(after,{})
        self.assertEqual(shares,[])

    async def test_manual_change_of_managed_share_is_not_undone(self):
        folder='Транскрибатор_тест/Записи и встречи/Логистика/23-11-2026/Test'
        shares,api,req=self.native_api()
        with api,req:
            await ag.sync_shares(folder,{'alice':1})
            shares[0]['permissions']=31
            await ag.sync_shares(folder,{})
        self.assertEqual(shares[0]['permissions'],31)

    async def test_bitrix_participants_keep_access_alongside_logical_group(self):
        import bitrix_access
        self.policy(uid='bob')
        m=self.material()
        calls=AsyncMock(return_value={'id':10})
        with patch.object(bitrix_access,'private_folder',return_value=True), \
             patch.object(bitrix_access,'participants',return_value=['91']), \
             patch.object(bitrix_access,'load_mapping',new=AsyncMock(return_value={'91':'alice'})), \
             patch.object(bitrix_access,'admin_uids',return_value=set()), \
             patch.object(bitrix_access,'verify_private_root',new=AsyncMock()), \
             patch('project_file_access._shares',new=AsyncMock(return_value={})), \
             patch('nextcloud_objects._json',new=calls):
            await bitrix_access.sync(m,'meeting_bot')
        recipients={c.kwargs['json_data']['shareWith'] for c in calls.await_args_list}
        self.assertEqual(recipients,{'alice','bob'})

    async def test_status_reconciliation_also_applies_bitrix_folder_group_grants(self):
        import bitrix_access
        p=self.policy(uid='bob');m=self.material()
        with patch.object(bitrix_access,'participants',return_value=['91']), \
             patch.object(bitrix_access,'admin_uids',return_value=set()), \
             patch.object(bitrix_access,'sync',new=AsyncMock(return_value=True)) as sync, \
             patch('project_file_access._shares',new=AsyncMock(return_value={'alice':{'id':1}})):
            await ag.sync_material(m,p)
        sync.assert_awaited_once()

    def test_telegram_button_uses_current_group_and_meeting_scope(self):
        import bookstack_access
        self.policy()
        with patch('identity.binding',return_value={'uid':'alice','status':'active'}):
            self.assertTrue(bookstack_access.menu_allowed(101,self.material()))
            self.assertFalse(bookstack_access.menu_allowed(101,self.material('Входящие')))

    async def test_archive_is_reconciled_even_when_original_uploader_is_not_active(self):
        p=self.policy();m=self.material()
        store.update_material(m['id'],101,recording_name='Запись.webm')
        with patch.object(ag,'refresh',new=AsyncMock(return_value=p)), \
             patch.object(ag,'sync_shares',new=AsyncMock()), \
             patch.object(ag,'sync_material',new=AsyncMock()) as sync, \
             patch.object(ag,'write_status',new=AsyncMock()), \
             patch('bitrix_access.participants',return_value=None), \
             patch('nextcloud_objects.list_collectives',new=AsyncMock(return_value=[])):
            await ag.reconcile(lambda:set())
        sync.assert_awaited_once()

    async def test_admin_permissions_still_cover_all_settings_after_file_move(self):
        p=self.policy(scope='*',rights={'настройки':True})
        with patch.object(ag,'refresh',new=AsyncMock(return_value=p)), \
             patch.object(ag,'sync_shares',new=AsyncMock()) as sync, \
             patch.object(ag,'write_status',new=AsyncMock()), \
             patch('nextcloud_objects.list_collectives',new=AsyncMock(return_value=[])):
            await ag.reconcile(lambda:set())
        sync.assert_awaited_once_with(ag.SETTINGS_ROOT,{'alice':7})

    async def test_share_creation_waits_out_durable_cooldown_without_http(self):
        self.policy();ag.defer_sharing(SERVER,60)
        import nextcloud_objects as nc
        with patch('aiohttp.ClientSession') as session:
            with self.assertRaises(nc.NextcloudError) as error:
                await nc._request('POST','/ocs/v2.php/apps/files_sharing/api/v1/shares?format=json')
            self.assertEqual(error.exception.status,429)
            session.assert_not_called()
        self.assertGreater(ag.sharing_retry_at(SERVER),0)

    async def test_server_429_records_retry_after_without_repeating_post(self):
        self.policy()
        import nextcloud_objects as nc
        class Context:
            def __init__(self,value):self.value=value
            async def __aenter__(self):return self.value
            async def __aexit__(self,*args):pass
        response=SimpleNamespace(status=429,headers={'Retry-After':'42'})
        session=SimpleNamespace(request=Mock(return_value=Context(response)))
        with patch('aiohttp.ClientSession',return_value=Context(session)),patch('identity.tls_options',return_value={}):
            with self.assertRaises(nc.NextcloudError) as error:
                await nc._request('POST','/ocs/v2.php/apps/files_sharing/api/v1/shares?format=json')
        self.assertEqual(error.exception.retry_after,42)
        session.request.assert_called_once()
        self.assertGreater(ag.sharing_retry_at(SERVER),0)

    async def test_cooldown_does_not_block_reading_or_revoking_rights(self):
        self.policy();ag.defer_sharing(SERVER,60)
        import nextcloud_objects as nc
        class Context:
            def __init__(self,value):self.value=value
            async def __aenter__(self):return self.value
            async def __aexit__(self,*args):pass
        response=SimpleNamespace(status=200,headers={},read=AsyncMock(return_value=b'{}'))
        session=SimpleNamespace(request=Mock(return_value=Context(response)))
        with patch('aiohttp.ClientSession',return_value=Context(session)),patch('identity.tls_options',return_value={}):
            await nc._request('GET','/ocs/v2.php/apps/files_sharing/api/v1/shares?format=json')
            await nc._request('DELETE','/ocs/v2.php/apps/files_sharing/api/v1/shares/3?format=json')
        self.assertEqual(session.request.call_count,2)

    async def test_missing_old_folder_does_not_consume_share_post_quota(self):
        self.policy()
        import nextcloud_objects as nc
        class Context:
            def __init__(self,value):self.value=value
            async def __aenter__(self):return self.value
            async def __aexit__(self,*args):pass
        response=SimpleNamespace(status=404,headers={},read=AsyncMock(return_value=b''))
        async def chunks(size):
            yield b''
        response.content=SimpleNamespace(iter_chunked=chunks)
        session=SimpleNamespace(request=Mock(return_value=Context(response)))
        with patch('aiohttp.ClientSession',return_value=Context(session)),patch('identity.tls_options',return_value={}):
            with self.assertRaises(nc.NextcloudError) as error:
                await nc._request('POST','/ocs/v2.php/apps/files_sharing/api/v1/shares?format=json',
                                  json_data={'path':'/old/missing/folder','shareWith':'alice','shareType':0,'permissions':1})
        self.assertEqual(error.exception.status,404)
        session.request.assert_called_once()
        self.assertEqual(session.request.call_args.args[0],'PROPFIND')

    async def test_scoped_wiki_right_never_opens_a_mixed_project_collective(self):
        import folder_wiki
        folder_wiki.initialize()
        p=self.policy();one=self.material();two=self.material('Отдел кадров')
        with store._connect() as db:
            db.execute('INSERT INTO folder_meeting_wiki(server,material_id,project,collective_id,page_id,title,url) VALUES(?,?,?,9,1,?,?)',
                       (SERVER,one['id'],'Логистика','Fixture','https://cloud.example/wiki'))
        desired,_=ag.collective_readers(SERVER,9,policy=p)
        self.assertEqual(desired,{'alice'})
        with store._connect() as db:
            db.execute('INSERT INTO folder_meeting_wiki(server,material_id,project,collective_id,page_id,title,url) VALUES(?,?,?,9,2,?,?)',
                       (SERVER,two['id'],'Отдел кадров','Fixture2','https://cloud.example/wiki2'))
        desired,_=ag.collective_readers(SERVER,9,policy=p)
        self.assertEqual(desired,set())

    async def test_file_only_group_does_not_gain_wiki_access(self):
        self.policy(rights={'wiki':False})
        m=self.material()
        with patch('bitrix_access.participants',return_value=None),patch('identity.binding',return_value=None):
            expected=await ag.wiki_members({'id':9},m,(SERVER,'meeting_bot'),set(),{'alice'})
        self.assertNotIn('alice',expected)

    async def test_group_removal_drops_only_owned_wiki_members(self):
        self.policy(rights={'wiki':False})
        m=self.material()
        with store._connect() as db:db.execute('INSERT INTO access_group_wiki VALUES(?,9,?)',(SERVER,'alice'))
        with patch('bitrix_access.participants',return_value=None),patch('identity.binding',return_value=None):
            expected=await ag.wiki_members({'id':9},m,(SERVER,'meeting_bot'),{'alice','manual'},set())
        self.assertNotIn('alice',expected);self.assertIn('manual',expected)
