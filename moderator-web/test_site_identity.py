import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import web_access as access
import web_commands as commands
import site_identity as si


class Identity(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {'WEB_STATE_PATH':tmp.name, 'WEB_AUTH_MODE':'oidc',
            'REVIEW_DB_PATH':str(Path(tmp.name)/'test.db'), 'STAFF_MAIL_DOMAIN':'example.test'})
        env.start()
        self.addCleanup(env.stop)
        commands.initialize()
        access.initialize()
        access.sync_site_staff({'89':('Test Person','employee@example.test')})
        self.info = dict(sub='one', groups=['clerk-editor'], name='Test Person')
        self.claims = dict(sub='one', email='employee@example.test', email_verified=True, exp=int(time.time())+600)

    def test_signed_only_and_refresh(self):
        info = si.merged(self.info, self.claims)
        user = access.upsert_user('issuer', info)
        self.assertEqual(access.site_user(user)['bitrix_id'], '89')
        with commands.connect() as db:
            db.execute("INSERT INTO web_sessions VALUES(?,?,?,?,?)", ('key',user['id'],self.claims['exp'],1,'fixture'))
            si.remember(db,'key',info,self.claims,self.claims['exp'])
        info, proof = si.refreshed(dict(user,token_hash='key'),self.info)
        user = access.upsert_user('issuer',info,session_mail_hash=proof)
        self.assertEqual(access.site_user(user)['bitrix_id'], '89')
        for change in ({'email_verified':False},{}):
            info, proof = si.refreshed(dict(user,token_hash='key'),dict(self.info,**change))
            user = access.upsert_user('issuer',info,session_mail_hash=proof)
            self.assertIsNone(access.site_user(user)['bitrix_id'])

    def test_deny_ambiguous(self):
        self.assertFalse(si.merged(dict(self.info,email_verified=True,email=self.claims['email']),
                                   dict(self.claims,email_verified=False))['email_verified'])
        for extra in ({'email':'different@example.test'},{'email_verified':False},{'email_verified':'true'}):
            info = si.merged(dict(self.info,**extra),self.claims)
            user = access.upsert_user('issuer',info)
            self.assertIsNone(access.site_user(user)['bitrix_id'])
        with self.assertRaises(access.Denied):
            si.merged(dict(self.info,sub='two'),self.claims)
        for sub in ('one','two'):
            access.upsert_user('issuer',dict(self.info,**self.claims) | {'sub':sub})
        self.assertIsNone(access.site_user(user)['bitrix_id'])

    def test_manual_link_and_admin_warnings(self):
        user = access.upsert_user('issuer', self.info)
        people = [{'id':'89','name':'Test Person'}]
        self.assertTrue(si.warnings('test', people))
        with commands.connect() as db:
            db.execute("UPDATE web_users SET bitrix_id='89' WHERE id=?",(user['id'],))
        user = access.upsert_user('issuer', self.info)
        self.assertEqual(access.site_user(user)['bitrix_id'],'89')
        with patch.object(access,'can_view',return_value=True):
            self.assertEqual(si.warnings('test',people),[])
        with patch.object(access,'can_view',return_value=False):
            self.assertTrue(si.warnings('test',people))
