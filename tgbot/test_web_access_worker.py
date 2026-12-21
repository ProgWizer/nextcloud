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
import web_access as access
import web_commands as c
import web_workflow as w
import web_tasks


class WorkerAccess(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        def cleanup():
            gc.collect()
            self.tmp.cleanup()
        self.addCleanup(cleanup)
        env=patch.dict(os.environ,{'WEB_STATE_PATH':self.tmp.name,'REVIEW_DB_PATH':str(Path(self.tmp.name)/'main.db'),'WEB_AUTH_MODE':'oidc'})
        env.start();self.addCleanup(env.stop);c.initialize()
        with sqlite3.connect(os.environ['REVIEW_DB_PATH']) as db:
            db.execute('CREATE TABLE materials(id TEXT PRIMARY KEY,kind TEXT,storage_folder TEXT)')
            db.executemany('INSERT INTO materials VALUES(?,?,?)',[('mine','meeting',''),('other','meeting','')])
        self.user=access.upsert_user('https://sso.example/',{'sub':'editor','groups':['clerk-editor']})
        self.token=secrets.token_urlsafe(32)
        with c.connect() as db:
            db.execute('INSERT INTO web_sessions VALUES(?,?,?,?,?)',(access.digest(self.token),self.user['id'],int(time.time())+600,int(time.time()),'fake-token'))
            db.execute('INSERT INTO web_grants VALUES(?,?,?,?)',('user:'+self.user['id'],'material','mine','edit'))
        self.user=access.session(self.token)

    def command(self,action,value):
        c.enqueue('a'*32,action,value,self.user)
        return c.claim()

    async def test_real_worker_boundary_denies_before_any_business_logic(self):
        command=self.command('save',{'material_id':'other'})
        with patch.object(w,'_execute',AsyncMock()) as execute:
            with self.assertRaises(access.Denied):await w.execute(command)
            execute.assert_not_awaited()

    async def test_worker_sets_and_clears_principal_and_binds_preview(self):
        command=self.command('preview',{'material_id':'mine'})
        async def execute(value):
            self.assertEqual(access.current.get()['id'],self.user['id'])
            return {'token':'test-preview','text':'private'}
        with patch.object(w,'_execute',side_effect=execute):await w.execute(command)
        self.assertIsNone(access.current.get())
        with c.connect() as db:row=db.execute('SELECT user_id FROM web_token_owners WHERE token=?',('test-preview',)).fetchone()
        self.assertEqual(row[0],self.user['id'])

    async def test_new_web_material_belongs_to_real_initiator_without_external_ids(self):
        command=self.command('url',{'url':'https://telemost.yandex.ru/j/123'})
        with patch.object(w,'_execute',AsyncMock(return_value={'material_id':'new-meeting'})):await w.execute(command)
        self.assertTrue(access.grants(self.user,'material','new-meeting',True))

    async def test_old_shared_commands_rejected_when_oidc_enabled(self):
        c.enqueue('b'*32,'save',{'material_id':'mine'})
        command=c.claim()
        with patch.object(w,'_execute',AsyncMock()) as execute:
            with self.assertRaises(access.Denied):await w.execute(command)
            execute.assert_not_awaited()

    async def test_task_read_and_sync_only_see_permitted_materials(self):
        web_tasks.init()
        with c.connect() as db:
            for ident,mid in [('task-a','mine'),('task-b','other')]:
                db.execute('INSERT INTO web_task_drafts(id,material_id,value,created) VALUES(?,?,?,?)',(ident,mid,'{}',1))
        with self.assertRaises(access.Denied):access.authorize(self.user,'task_remove',{'id':'task-b','material_id':'mine'})
        with self.assertRaises(access.Denied):access.authorize(self.user,'task_save',{'id':'task-b','material_id':'mine'})
        with self.assertRaises(access.Denied):access.authorize(self.user,'task_preview',{'ids':['task-a','task-b']})
        token=access.current.set(self.user)
        try:self.assertEqual([r['id'] for r in web_tasks.rows()],['task-a'])
        finally:access.current.reset(token)


if __name__=='__main__':unittest.main()
