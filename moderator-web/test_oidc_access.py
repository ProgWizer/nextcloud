import base64
import gc
import json
import os
from pathlib import Path
import secrets
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch, AsyncMock
from urllib.parse import urlsplit, parse_qs
from aiohttp.test_utils import TestClient, TestServer
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
import server
import actions
import oidc
import web_access as access
import web_commands as c


def encoded_number(n):
    return base64.urlsafe_b64encode(n.to_bytes((n.bit_length()+7)//8,'big')).decode().rstrip('=')


class Access(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory()
        def cleanup():
            gc.collect()
            self.temp.cleanup()
        self.addCleanup(cleanup)
        root=Path(self.temp.name);(root/'secret').write_text('test-only-secret')
        self.patch=patch.dict(os.environ,{'WEB_STATE_PATH':str(root),'REVIEW_DB_PATH':str(root/'main.sqlite'),
            'WEB_AUTH_MODE':'oidc','OIDC_DISCOVERY_URL':'https://sso.example/application/o/clerk/.well-known/openid-configuration',
            'OIDC_CLIENT_ID':'clerk-test','OIDC_CLIENT_SECRET_FILE':str(root/'secret'),'WEB_PUBLIC_URL':'https://clerk.example'})
        self.patch.start();self.addCleanup(self.patch.stop);c.initialize()
        with sqlite3.connect(root/'main.sqlite') as db:
            db.executescript('CREATE TABLE materials(id TEXT PRIMARY KEY,kind TEXT,storage_folder TEXT);'
                'CREATE TABLE bitrix_recording_events(material_id TEXT,attendees_json TEXT);')
            db.executemany('INSERT INTO materials VALUES(?,?,?)', [('mine','meeting','Транскрибатор_тест/Записи и встречи/A/x'),('other','meeting','Транскрибатор_тест/Записи и встречи/B/x')])
            db.execute('INSERT INTO bitrix_recording_events VALUES(?,?)',('mine','["91"]'))
        self.users={};self.tokens={}
        for name,group in [('alice','clerk-editor'),('bob','clerk-editor'),('viewer','clerk-viewer'),('admin','clerk-admin'),('pending','unrelated')]:
            user=access.upsert_user('https://sso.example/',{'sub':name,'name':'Same Name','groups':[group]})
            token=secrets.token_urlsafe(32);self.tokens[name]=token
            with c.connect() as db:db.execute('INSERT INTO web_sessions VALUES(?,?,?,?,?)',(access.digest(token),user['id'],int(time.time())+3600,int(time.time()),'test-access'))
            self.users[name]=access.session(token)
        with c.connect() as db:
            db.executemany('INSERT INTO web_grants VALUES(?,?,?,?)', [('user:'+self.users['alice']['id'],'material','mine','edit'),('user:'+self.users['bob']['id'],'material','other','edit'),('user:'+self.users['viewer']['id'],'material','mine','view')])
        items=[{'id':i,'title':i,'project':p,'state':'ready','created_at':1} for i,p in [('mine','A'),('other','B')]]
        self.rows=patch.object(server,'rows',return_value=items);self.rows.start();self.addCleanup(self.rows.stop)
        self.detail=patch.object(server,'detail_data',side_effect=lambda ident:{'id':ident,'texts':{'protocol_text':'private'}});self.detail.start();self.addCleanup(self.detail.stop)
        self.app=server.app();self.client=TestClient(TestServer(self.app));await self.client.start_server();self.addAsyncCleanup(self.client.close)

    def headers(self,name):
        return {'Cookie':oidc.COOKIE+'='+self.tokens[name],'X-Requested-With':'Transcriber','Idempotency-Key':'a'*32}

    async def test_only_groups_grant_application_roles(self):
        legacy=access.upsert_user('https://sso.example/',{'sub':'legacy','clerk_groups':['clerk-admin']})
        self.assertEqual(access.roles(legacy),set())
        scoped=access.upsert_user('https://sso.example/',{'sub':'scoped','clerk_groups':['clerk-admin'],'groups':['clerk-viewer']})
        self.assertEqual(access.roles(scoped),{'viewer'})
        with self.assertRaises(access.Denied):
            access.upsert_user('https://sso.example/',{'sub':'invalid','groups':'clerk-admin'})

    async def test_client_id_file_takes_precedence(self):
        path=Path(self.temp.name)/'client-id'
        path.write_text('file-test-client\n')
        with patch.dict(os.environ, {'OIDC_CLIENT_ID_FILE':str(path)}):
            self.assertEqual(oidc.Provider().client_id,'file-test-client')

    async def test_guests_cannot_read_or_enqueue(self):
        for path in ['/api/meetings','/api/meetings/mine','/api/meetings/mine/links','/api/activity','/api/commands/'+'a'*32,'/api/access']:
            self.assertEqual((await self.client.get(path)).status,401,path)
        r=await self.client.post('/api/commands/projects',json={},headers={'X-Requested-With':'Transcriber','Idempotency-Key':'a'*32})
        self.assertEqual(r.status,401)
        r=await self.client.get('/');self.assertIn('Войти через authentik',await r.text())

    @patch.object(access, 'meeting_mode', return_value='roster')
    async def test_personal_roster_read_without_bitrix(self, mode):
        user=self.users['viewer']
        headers=self.headers('viewer')
        self.assertFalse(access.site_user(user).get('bitrix_id'))
        data=await (await self.client.get('/api/meetings',headers=headers)).json()
        self.assertEqual([r['id'] for r in data['items']],['mine'])
        self.assertEqual((await self.client.get('/api/meetings/mine',headers=headers)).status,200)
        self.assertEqual((await self.client.get('/api/meetings/other',headers=headers)).status,404)
        self.assertFalse(access.can_view(dict(user,disabled=1),'mine'))
        self.assertFalse(access.can_view(dict(user,groups_json='[]'),'mine'))
        self.assertFalse(access.can_view(self.users['alice'],'mine',True))
        self.assertTrue(access.can_view(self.users['alice'],'mine'))
        with c.connect() as db:
            db.execute("UPDATE web_users SET nextcloud_uid='test-cloud' WHERE id=?",(user['id'],))
        self.assertNotIn('test-cloud',access.cloud_readers(access.material('mine')))
        with c.connect() as db:
            db.execute("DELETE FROM web_grants WHERE subject=?",('user:'+user['id'],))
            db.execute("INSERT INTO web_grants VALUES(?,?,?,?)",('user:'+user['id'],'project','project-a','edit'))
        self.assertEqual((await self.client.get('/api/meetings/mine',headers=headers)).status,404)
        self.assertEqual((await (await self.client.get('/api/meetings',headers=headers)).json())['all_total'],0)

    async def test_scope_applies_to_list_counts_search_detail_status_links(self):
        h=self.headers('alice');r=await self.client.get('/api/meetings',headers=h);data=await r.json()
        self.assertEqual(data['all_total'],1);self.assertEqual(data['counts']['ready'],1);self.assertEqual(data['projects'],['A'])
        self.assertEqual((await (await self.client.get('/api/meetings?q=other',headers=h)).json())['total'],0)
        for suffix in ['', '/status','/links']:
            self.assertEqual((await self.client.get('/api/meetings/other'+suffix,headers=h)).status,404)
        self.assertEqual((await self.client.get('/api/meetings/mine',headers=h)).status,200)

    async def test_viewer_cannot_mutate_and_editor_cannot_admin_or_other_scope(self):
        for name,action,value in [('viewer','save',{'material_id':'mine'}),('alice','save',{'material_id':'other'}),('alice','participants',{'material_id':'mine'}),('alice','template_save',{})]:
            r=await self.client.post('/api/commands/'+action,json=value,headers=self.headers(name));self.assertEqual(r.status,403)
        self.assertEqual((await self.client.get('/api/access',headers=self.headers('alice'))).status,403)

    async def test_people_picker_scope_and_refresh(self):
        path='/api/meeting-people'
        self.assertEqual((await self.client.get(path,headers=self.headers('viewer'))).status,403)
        with c.connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS staff_snapshot(id INTEGER PRIMARY KEY,data TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS web_directory(id INTEGER PRIMARY KEY,refreshed INTEGER,entries TEXT)")
            db.execute("INSERT OR REPLACE INTO web_directory VALUES(1,unixepoch(),'[]')")
            staff=[dict(name='Employee %02d'%i,bid=str(i+1)) for i in range(31)]
            db.execute('INSERT OR REPLACE INTO staff_snapshot VALUES(1,?)',(json.dumps(dict(people=staff,cloud=['private'])),))
        response=await self.client.get(path,headers=self.headers('alice'))
        first=await response.json()
        self.assertEqual(len(first['people']),30)
        self.assertTrue(first['more'])
        self.assertNotIn('private',str(first))
        last=await self.client.get(path+'?offset=30',headers=self.headers('admin'))
        self.assertEqual((await last.json())['people'],[dict(id='31',name='Employee 30')])
        search=await self.client.get(path+'?query=30+EMPLOYEE',headers=self.headers('admin'))
        self.assertEqual((await search.json())['people'],[dict(id='31',name='Employee 30')])
        with c.connect() as db:db.execute('UPDATE web_directory SET refreshed=0')
        response=await self.client.get(path,headers=self.headers('admin'))
        self.assertEqual(await response.json(),{'refresh':True})

    async def test_same_names_do_not_merge_and_no_implicit_email_or_uid_link(self):
        self.assertNotEqual(self.users['alice']['id'],self.users['bob']['id'])
        self.assertIsNone(self.users['alice']['bitrix_id']);self.assertIsNone(self.users['alice']['nextcloud_uid'])
        self.assertFalse(access.can_view(self.users['pending'],'mine'))

    async def test_commands_cannot_be_read_replayed_or_confirmed_by_other_user(self):
        c.enqueue('a'*32,'editor',{'material_id':'mine'},self.users['alice']);c.finish('a'*32,'done',{'text':'secret'})
        self.assertEqual((await self.client.get('/api/commands/'+'a'*32,headers=self.headers('bob'))).status,404)
        with self.assertRaises(ValueError):c.enqueue('a'*32,'editor',{'material_id':'mine'},self.users['bob'])
        with c.connect() as db:db.execute('INSERT INTO web_token_owners VALUES(?,?)',('preview',self.users['alice']['id']))
        with self.assertRaises(access.Denied):access.authorize(self.users['admin'],'confirm',{'material_id':'mine','token':'preview'})

    async def test_worker_rechecks_session_grants_and_role_before_execution(self):
        c.enqueue('a'*32,'save',{'material_id':'mine'},self.users['alice'])
        user=access.worker_user('a'*32);access.authorize(user,'save',{'material_id':'mine'})
        with c.connect() as db:db.execute('DELETE FROM web_grants WHERE subject=?',('user:'+user['id'],))
        with self.assertRaises(access.Denied):access.authorize(access.worker_user('a'*32),'save',{'material_id':'mine'})
        with c.connect() as db:db.execute('UPDATE web_sessions SET checked=0 WHERE user_id=?',(user['id'],))
        with self.assertRaises(access.Denied):access.worker_user('a'*32)

    async def test_participant_needs_explicit_account_link_and_gets_view_only(self):
        user=self.users['bob'];self.assertFalse(access.can_view(user,'mine'))
        with c.connect() as db:db.execute('UPDATE web_users SET bitrix_id=? WHERE id=?',('91',user['id']))
        user=access.session(self.tokens['bob']);self.assertTrue(access.can_view(user,'mine'));self.assertFalse(access.can_view(user,'mine',True))

    async def test_admin_can_link_accounts_without_authentik_custom_claims(self):
        value={'kind':'links','user_id':self.users['alice']['id'],'bitrix_id':'91','nextcloud_uid':'alice.nc','disabled':False}
        r=await self.client.post('/api/access',headers=self.headers('admin'),json=value);self.assertEqual(r.status,200)
        user=access.session(self.tokens['alice']);self.assertEqual(user['nextcloud_uid'],'alice.nc')
        value['user_id']=self.users['bob']['id'];r=await self.client.post('/api/access',headers=self.headers('admin'),json=value);self.assertEqual(r.status,409)

    async def test_stable_project_grant_and_move_destination_are_checked(self):
        user=self.users['bob']
        with c.connect() as db:
            db.execute('INSERT INTO web_project_index VALUES(?,?)',('project-a','A'))
            db.execute('INSERT INTO web_grants VALUES(?,?,?,?)',('user:'+user['id'],'project','project-a','edit'))
        self.assertTrue(access.can_view(user,'mine',True))
        access.authorize(user,'move',{'material_id':'other','project_id':'project-a'})
        with self.assertRaises(access.Denied):access.authorize(user,'move',{'material_id':'other','project_id':'different'})
        with c.connect() as db:db.execute('DELETE FROM web_project_index WHERE id=?',('project-a',))
        self.assertFalse(access.can_view(user,'mine'))

    async def test_admin_access_changes_are_audited(self):
        r=await self.client.post('/api/access',headers=self.headers('admin'),json={'kind':'grant','user_id':self.users['bob']['id'],'scope':'material','target':'mine','level':'view'})
        self.assertEqual(r.status,200)
        with c.connect() as db:row=db.execute('SELECT actor,target,kind FROM web_access_audit').fetchone()
        self.assertEqual(tuple(row),(self.users['admin']['id'],self.users['bob']['id'],'grant'))

    async def test_logout_revokes_queued_session(self):
        c.enqueue('a'*32,'editor',{'material_id':'mine'},self.users['alice'])
        r=await self.client.post('/auth/logout',headers=self.headers('alice'));self.assertEqual(r.status,200)
        with self.assertRaises(access.Denied):access.worker_user('a'*32)

    async def test_logout_redirect_and_expired_session(self):
        self.app['oidc_provider'].logout_url='https://sso.example/if/flow/default-invalidation-flow/'
        with c.connect() as db:db.execute('DELETE FROM web_sessions WHERE user_id=?',(self.users['alice']['id'],))
        r=await self.client.post('/auth/logout',headers=self.headers('alice'))
        self.assertEqual(r.status,200)
        self.assertEqual((await r.json())['logout_url'],self.app['oidc_provider'].logout_url)
        self.assertEqual(r.cookies[oidc.COOKIE]['max-age'],'0')
        self.assertEqual(r.cookies[oidc.FLOW_COOKIE]['max-age'],'0')
        self.assertEqual((await self.client.post('/auth/logout')).status,403)

    async def test_logout_url_same_provider_only(self):
        with patch.dict(os.environ,{'OIDC_LOGOUT_URL':'https://sso.example/if/flow/default-invalidation-flow/'}):
            self.assertIn('default-invalidation-flow',oidc.Provider().logout_url)
        for uri in ['http://sso.example/logout','https://evil.example/logout','https://sso.example/logout?next=x']:
            with patch.dict(os.environ,{'OIDC_LOGOUT_URL':uri}):
                with self.assertRaises(ValueError):oidc.Provider()

    async def test_old_command_without_oidc_owner_cannot_run(self):
        c.enqueue('a'*32,'save',{'material_id':'mine'})
        with self.assertRaises(access.Denied):access.worker_user('a'*32)

    async def test_provider_reconfiguration_invalidates_old_sessions(self):
        with patch.dict(os.environ,{'OIDC_CLIENT_ID':'different-app'}):oidc.Provider()
        with self.assertRaises(access.Denied):access.session(self.tokens['alice'])

    async def test_refresh_replaces_groups_and_rejects_mismatched_subject(self):
        user=self.users['alice']
        with c.connect() as db:db.execute('UPDATE web_sessions SET checked=? WHERE user_id=?',(int(time.time())-250,user['id']))
        provider=self.app['oidc_provider']
        with patch.object(provider,'userinfo',AsyncMock(return_value={'sub':'alice','groups':[]})):
            r=await self.client.post('/api/commands/save',json={'material_id':'mine'},headers=self.headers('alice'));self.assertEqual(r.status,403)

    async def test_activity_does_not_leak_other_meeting_or_global_actions(self):
        for ident,mid,owner in [('a'*32,'mine','alice'),('b'*32,'other','bob')]:
            c.enqueue(ident,'save',{'material_id':mid},self.users[owner]);c.finish(ident,'done',{'message':'saved'})
        r=await self.client.get('/api/activity',headers=self.headers('alice'));data=await r.json()
        self.assertEqual(data['total'],1);self.assertEqual(data['items'][0]['material_id'],'mine')


class OIDC(Access):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
        n=self.key.public_key().public_numbers()
        self.jwks={'keys':[{'kty':'RSA','kid':'key','use':'sig','alg':'RS256','n':encoded_number(n.n),'e':encoded_number(n.e)}]}
        self.provider=self.app['oidc_provider'];self.metadata={'issuer':'https://sso.example/',
            'authorization_endpoint':'https://sso.example/authorize','token_endpoint':'https://sso.example/token',
            'userinfo_endpoint':'https://sso.example/userinfo','jwks_uri':'https://sso.example/jwks','code_challenge_methods_supported':['S256']}
        self.token_claims=None

    async def fake_request(self,method,url,**kwargs):
        if url==self.provider.discovery:return self.metadata
        if url.endswith('/jwks'):return self.jwks
        if url.endswith('/token'):
            claims=dict(self.token_claims)
            return {'id_token':jwt.encode(claims,self.key,algorithm='RS256',headers={'kid':'key'}),'access_token':'server-only-token','expires_in':300}
        if url.endswith('/userinfo'):return {'sub':'new-person','name':'New Person','groups':['clerk-viewer']}
        raise AssertionError('Unexpected endpoint')

    async def flow(self):
        r=await self.client.get('/auth/login',allow_redirects=False)
        query=parse_qs(urlsplit(r.headers['Location']).query);self.assertEqual(query['code_challenge_method'],['S256'])
        self.assertEqual(query['prompt'],['login'])
        browser=r.cookies[oidc.FLOW_COOKIE].value;state=query['state'][0]
        with c.connect() as db:row=db.execute('SELECT * FROM web_oidc_pending WHERE state_hash=?',(access.digest(state),)).fetchone()
        self.token_claims={'iss':self.metadata['issuer'],'sub':'new-person','aud':'clerk-test','iat':int(time.time()),'exp':int(time.time())+300,'nonce':row['nonce']}
        return state,browser

    async def test_verified_email_only_in_signed_token_survives_userinfo_refresh(self):
        with patch.dict(os.environ, {'STAFF_MAIL_DOMAIN':'example.test'}), \
             patch.object(self.provider, 'request', side_effect=self.fake_request):
            access.sync_site_staff({'89':('Fixture','employee@example.test')})
            state,browser=await self.flow()
            self.token_claims.update(email='employee@example.test',email_verified=True)
            response=await self.client.get('/auth/callback?state='+state+'&code=test',
                headers={'Cookie':oidc.FLOW_COOKIE+'='+browser},allow_redirects=False)
            self.assertEqual(response.status,302)
            cookie=response.cookies[oidc.COOKIE].value
            self.assertEqual(access.site_user(access.session(cookie))['bitrix_id'],'89')
            with c.connect() as db:
                db.execute('UPDATE web_sessions SET checked=0 WHERE token_hash=?',(access.digest(cookie),))
            refreshed=await self.client.get('/api/session',headers={'Cookie':oidc.COOKIE+'='+cookie})
            self.assertEqual(refreshed.status,200)
            self.assertEqual(access.site_user(access.session(cookie))['bitrix_id'],'89')

    async def test_code_flow_cookie_and_replay_protection(self):
        with patch.object(self.provider,'request',side_effect=self.fake_request):
            state,browser=await self.flow()
            headers={'Cookie':oidc.FLOW_COOKIE+'='+browser}
            r=await self.client.get('/auth/callback?state='+state+'&code=test',headers=headers,allow_redirects=False)
            self.assertEqual(r.status,302);cookie=r.cookies[oidc.COOKIE]
            self.assertTrue(cookie['secure']);self.assertTrue(cookie['httponly']);self.assertEqual(cookie['samesite'],'Lax')
            self.assertNotIn('server-only-token',cookie.value);self.assertEqual(access.session(cookie.value)['subject'],'new-person')
            r=await self.client.get('/auth/callback?state='+state+'&code=test',headers=headers,allow_redirects=False);self.assertEqual(r.status,400)

    async def test_root_redirect_flow_and_replay(self):
        self.provider.callback='https://clerk.example'
        with patch.object(self.provider,'request',side_effect=self.fake_request):
            state,browser=await self.flow()
            headers={'Cookie':oidc.FLOW_COOKIE+'='+browser}
            target='/?state='+state+'&code=test'
            r=await self.client.get(target,headers=headers,allow_redirects=False)
            self.assertEqual(r.status,302)
            self.assertEqual(r.headers['Location'],'/')
            self.assertEqual(access.session(r.cookies[oidc.COOKIE].value)['subject'],'new-person')
            self.assertEqual((await self.client.get(target,headers=headers,allow_redirects=False)).status,400)
            self.assertEqual((await self.client.get('/?error=access_denied')).status,400)
            self.assertIn('Войти через authentik',await (await self.client.get('/')).text())

    async def test_redirect_uri_configuration(self):
        with patch.dict(os.environ,{'OIDC_REDIRECT_URI':'https://clerk.example'}):
            self.assertEqual(oidc.Provider().callback,'https://clerk.example')
        for uri in ['https://evil.example','https://clerk.example/?x=1','https://clerk.example/other']:
            with patch.dict(os.environ,{'OIDC_REDIRECT_URI':uri}):
                with self.assertRaises(ValueError):oidc.Provider()

    async def test_browser_binding_nonce_signature_issuer_audience_expiry(self):
        with patch.object(self.provider,'request',side_effect=self.fake_request):
            state,browser=await self.flow()
            r=await self.client.get('/auth/callback?state='+state+'&code=x',headers={'Cookie':oidc.FLOW_COOKIE+'=wrong'},allow_redirects=False);self.assertEqual(r.status,400)
            for field,value in [('nonce','wrong'),('iss','https://evil.example/'),('aud','other'),('exp',1)]:
                claims=dict(self.token_claims);claims[field]=value
                encoded=jwt.encode(claims,self.key,algorithm='RS256',headers={'kid':'key'})
                with self.assertRaises(Exception):await self.provider.validate(encoded,self.token_claims['nonce'])
            other=rsa.generate_private_key(public_exponent=65537,key_size=2048)
            encoded=jwt.encode(self.token_claims,other,algorithm='RS256',headers={'kid':'key'})
            with self.assertRaises(Exception):await self.provider.validate(encoded,self.token_claims['nonce'])

    async def test_userinfo_must_match_verified_subject(self):
        with patch.object(self.provider,'request',side_effect=self.fake_request):
            with self.assertRaises(access.Denied):await self.provider.userinfo('token','different-person')


if __name__=='__main__':unittest.main()
