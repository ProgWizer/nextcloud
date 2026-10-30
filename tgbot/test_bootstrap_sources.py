"""Provisioning must preserve policy and shares and validate concurrent creation."""
import os
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
import bootstrap_sources as bootstrap


class Response:
    def __init__(self, body=b''): self.body=body
    def __enter__(self): return self
    def __exit__(self,*args): return False
    def read(self,limit): return self.body[:limit]


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        self.environment=patch.dict(os.environ,{
            'NEXTCLOUD_BASE_URL':'http://fixture-nextcloud',
            'NEXTCLOUD_USER':'fixture-bot','NEXTCLOUD_PASSWORD':'synthetic-only',
            'NEXTCLOUD_OWNER_USER':'fixture-owner',
            'NEXTCLOUD_POLICY_FOLDER':'Проверка/Политика',
            'NEXTCLOUD_POLICY_FILE':'Политика.md'},clear=True)
        self.environment.start(); self.addCleanup(self.environment.stop)
        self.calls=[]
        self.existing=[{'share_type':0,'share_with':'fixture-owner',
            'path':'/Проверка/Политика','permissions':3}]

    def execute(self, responder, shares=None):
        def request(req,**kwargs):
            self.calls.append(req)
            return responder(req)
        with patch.object(bootstrap,'urlopen',side_effect=request), \
             patch.object(bootstrap,'configure_read_shares',return_value=[]), \
             patch.object(bootstrap,'_request',return_value=self.existing if shares is None else shares) as api:
            result=bootstrap.bootstrap_sources()
        return result,api

    def test_existing_policy_and_shares_are_preserved(self):
        result,api=self.execute(lambda req:Response(b'User customized policy'))
        self.assertFalse(result['policy_created'])
        self.assertTrue(result['existing_policy_preserved'])
        self.assertNotIn('PUT',[req.get_method() for req in self.calls])
        self.assertEqual(api.call_count,1)

    def test_missing_policy_uses_conditional_creation(self):
        def respond(req):
            if req.get_method()=='GET': raise HTTPError(req.full_url,404,'fixture',{},None)
            return Response()
        result,_=self.execute(respond)
        self.assertTrue(result['policy_created'])
        creates=[req for req in self.calls if req.get_method()=='PUT']
        self.assertEqual(len(creates),1)
        self.assertEqual(creates[0].get_header('If-none-match'),'*')

    def test_concurrent_empty_policy_is_rejected(self):
        gets=0
        def respond(req):
            nonlocal gets
            if req.get_method()=='GET':
                gets+=1
                if gets==1: raise HTTPError(req.full_url,404,'fixture',{},None)
                return Response(b'  ')
            if req.get_method()=='PUT': raise HTTPError(req.full_url,412,'fixture',{},None)
            return Response()
        with self.assertRaisesRegex(RuntimeError,'Concurrent policy'):
            self.execute(respond)

    def test_concurrent_valid_policy_is_preserved(self):
        gets=0
        def respond(req):
            nonlocal gets
            if req.get_method()=='GET':
                gets+=1
                if gets==1: raise HTTPError(req.full_url,404,'fixture',{},None)
                return Response(b'Another owner policy')
            if req.get_method()=='PUT': raise HTTPError(req.full_url,412,'fixture',{},None)
            return Response()
        result,_=self.execute(respond)
        self.assertFalse(result['policy_created'])

    def test_insufficient_existing_share_is_never_changed(self):
        with patch.object(bootstrap,'urlopen',return_value=Response(b'Valid policy')), \
             patch.object(bootstrap,'configure_read_shares',return_value=[]), \
             patch.object(bootstrap,'_request',return_value=[dict(self.existing[0],permissions=1)]) as api:
            with self.assertRaisesRegex(RuntimeError,'permissions were preserved'):
                bootstrap.bootstrap_sources()
            self.assertEqual(api.call_count,1)


if __name__=='__main__': unittest.main(verbosity=2)
