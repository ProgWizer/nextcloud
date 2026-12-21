import json
import gc
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock,patch
import web_bookstack as pub
import web_commands as commands
import web_workflow as web
import workflow_store as store
import bookstack_policy as policy

class Client:
    async def __aenter__(self):return self
    async def __aexit__(self,*args):pass

class PublicationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.addCleanup(gc.collect)
        self.env=patch.dict(os.environ,{'WEB_STATE_PATH':self.temp.name,'REVIEW_DB_PATH':str(Path(self.temp.name)/'state.sqlite3')});self.env.start();self.addCleanup(self.env.stop)
        commands.initialize();store.initialize();pub.initialize()
        ident=store.create_material(103,'Телемост · Входящие','meeting')
        store.update_material(ident,103,status='passed',checked_text='Checked')
        store.update_material(ident,103,protocol_text='## Summary\nFacts')
        with store._connect() as db:db.execute("UPDATE materials SET generation_state='done' WHERE id=?",(ident,))
        self.item=store.get_material(ident,103);self.posts=0
        self.config={'book_id':71,'token_id':'secret-id','token_secret':'secret-key','chapter_id':None,'page_id':None,'page_version':None}
        self.patches=[patch.object(pub,'session',return_value=Client()),patch.object(pub.access,'require_admin',AsyncMock()),
            patch.object(pub.bs,'connection',return_value=self.config),patch.object(pub.bs,'prepare_destination',AsyncMock(return_value=self.config)),
            patch.object(pub.bs,'verify_book',AsyncMock()),patch.object(pub.bs,'publish',AsyncMock(return_value=pub.bs.BASE+'/link/123')),
            patch.object(web,'snapshot',AsyncMock(return_value={'text':'## Summary\nFacts','version':'v1'})),
            patch.object(web,'material',return_value=self.item),patch.object(pub.bs,'request',side_effect=self.request)]
        self.policy={'rules':{'meeting_chapter_names':['Chapter']},'blocked':set(),'books':{99:{}},'shelves':[{'id':1,'name':'Working','book_ids':[99]}]}
        self.patches.append(patch.object(policy,'inventory',AsyncMock(return_value=self.policy)))
        for p in self.patches:p.start();self.addCleanup(p.stop)
    async def request(self,client,config,method,path,**kwargs):
        if method=='POST':self.posts+=1;return {'id':500,'book_id':99,'chapter_id':42}
        if path.startswith('books/'):return {'id':int(path.split('/')[1]),'name':'Book'}
        if path.startswith('chapters/'):return {'id':int(path.split('/')[1]),'book_id':99,'name':'Chapter'}
        if path=='pages/500':return {'id':500,'book_id':99,'chapter_id':42,'updated_at':'v1'}
        raise AssertionError((method,path))
    def value(self,refs=True):
        return {'title':'Meeting','chapter_id':0,'references':[{'book_id':99,'chapter_id':42}] if refs else []}
    async def test_preview_is_read_only_and_has_no_token_secrets(self):
        result=await pub.preview(self.item,self.value(),'103')
        self.assertEqual(self.posts,0);pub.bs.publish.assert_not_awaited()
        with commands.connect() as db:payload=db.execute('SELECT payload FROM previews').fetchone()[0]
        self.assertNotIn('secret-id',payload);self.assertNotIn('secret-key',payload)
        self.assertEqual(result['references'][0]['book_name'],'Book')
    async def test_confirmation_publishes_original_then_reference_once(self):
        plan=await pub.preview(self.item,self.value(),'103')
        result=await pub.confirm(self.item,plan['token'],'103')
        self.assertFalse(result['partial']);self.assertEqual(result['url'],pub.bs.BASE+'/link/123');self.assertEqual(self.posts,1)
        with self.assertRaises(ValueError):await pub.confirm(self.item,plan['token'],'103')
        self.assertEqual(self.posts,1);self.assertEqual(pub.bs.publish.await_count,1)
    async def test_second_plan_reuses_tracked_reference(self):
        plan=await pub.preview(self.item,self.value(),'103');await pub.confirm(self.item,plan['token'],'103')
        plan=await pub.preview(self.item,self.value(),'103');await pub.confirm(self.item,plan['token'],'103')
        self.assertEqual(self.posts,1)
    async def test_chapter_must_belong_to_target_book(self):
        with self.assertRaises(ValueError):await pub.preview(self.item,{'title':'Test','chapter_id':42,'references':[]},'103')
        pub.bs.publish.assert_not_awaited()
    async def test_changed_text_blocks_confirmation(self):
        plan=await pub.preview(self.item,self.value(),'103')
        web.snapshot.return_value={'text':'Changed','version':'v2'}
        with self.assertRaises(ValueError):await pub.confirm(self.item,plan['token'],'103')
        pub.bs.publish.assert_not_awaited();self.assertEqual(self.posts,0)
    async def test_ambiguous_reference_timeout_is_not_blindly_retried(self):
        plan=await pub.preview(self.item,self.value(),'103')
        original=self.request
        async def failure(client,config,method,path,**kwargs):
            if method=='POST':self.posts+=1;raise TimeoutError()
            return await original(client,config,method,path,**kwargs)
        pub.bs.request.side_effect=failure
        result=await pub.confirm(self.item,plan['token'],'103')
        self.assertTrue(result['partial']);self.assertIn('/link/123',result['url'])
        self.assertEqual(pub.saved_links(self.item['id'])[0]['state'],'attention')
        with self.assertRaises(ValueError):await pub.preview(self.item,self.value(),'103')
        self.assertEqual(self.posts,1)
    async def test_publisher_permission_is_required(self):
        pub.access.require_admin.side_effect=ValueError('Denied')
        with self.assertRaises(ValueError):await pub.preview(self.item,self.value(),'103')
        pub.bs.request.assert_not_awaited()
    async def test_reference_does_not_copy_protocol(self):
        plan=await pub.preview(self.item,self.value(),'103');await pub.confirm(self.item,plan['token'],'103')
        posts=[call for call in pub.bs.request.call_args_list if call.args[2]=='POST']
        body=posts[0].kwargs['payload']['markdown']
        self.assertIn('/link/123',body);self.assertNotIn('Facts',body)
    async def test_books_catalogue_paginates(self):
        async def pages(*args,**kwargs):
            offset=kwargs['params']['offset'];return {'total':101,'data':[{'id':i} for i in range(offset,min(offset+100,101))]}
        pub.bs.request.side_effect=pages
        result=await pub.listing(Client(),self.config,'books')
        self.assertEqual(len(result),101);self.assertEqual(pub.bs.request.await_count,2)

    async def test_archive_added_after_preview_blocks_before_any_write(self):
        plan=await pub.preview(self.item,self.value(),'103')
        self.policy['blocked']={99}
        with self.assertRaisesRegex(ValueError,'архив'):await pub.confirm(self.item,plan['token'],'103')
        pub.bs.publish.assert_not_awaited();self.assertEqual(self.posts,0)

    async def test_full_protocol_can_be_original_in_selected_working_book(self):
        value={'title':'27.11.2026 — Команда Маркетплейса','original_book_id':99,'chapter_id':42,'references':[]}
        plan=await pub.preview(self.item,value,'103')
        self.assertEqual(plan['original']['book_id'],99);self.assertIn('Facts',plan['text']);self.assertEqual(self.posts,0)
        await pub.confirm(self.item,plan['token'],'103')
        config=pub.bs.publish.call_args.args[3]
        self.assertEqual(config['book_id'],99);self.assertEqual(config['chapter_id'],42)
        self.assertEqual(config['original_book_name'],'Book')

    async def test_direct_original_outside_working_shelf_blocked(self):
        with self.assertRaises(ValueError):await pub.preview(self.item,{'title':'Test','original_book_id':100,'chapter_id':42},'103')
        pub.bs.publish.assert_not_awaited();self.assertEqual(self.posts,0)
