import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timezone
import os
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import AsyncMock,patch

from aiogram import Bot,Router
from aiogram.types import CallbackQuery,Chat,LinkPreviewOptions,Message,Update,User

import bot as app
from intake import register
import material_ui as ui
import review_ui
import telegram_receipts as receipts
from test_phone_flow import SyntheticSession
import workflow_store as store


class PollSession(SyntheticSession):
    def __init__(self,update):
        super().__init__()
        self.update,self.offsets,self.block = update,[],asyncio.Event()

    async def make_request(self,bot,method,timeout=None):
        if method.__api_method__=='getUpdates':
            self.offsets.append(method.offset)
            if len(self.offsets)==1:
                return [self.update]
            await self.block.wait()
        return await super().make_request(bot,method,timeout)


class ReceiptTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory=tempfile.TemporaryDirectory();self.addCleanup(self.directory.cleanup)
        environment=patch.dict(os.environ,{'REVIEW_DB_PATH':str(Path(self.directory.name)/'state.sqlite3'),
                                           'ALLOWED_TELEGRAM_USER_IDS':'101'},clear=True)
        environment.start();self.addCleanup(environment.stop)
        access=patch('identity.validate_current',new=AsyncMock())
        access.start();self.addCleanup(access.stop)
        store.initialize();review_ui._deck_edit_requests.clear()
        self.addCleanup(review_ui._deck_edit_requests.clear)
        self.session=SyntheticSession();self.client=Bot('999:synthetic-test-token',session=self.session)
        self.dispatcher=self.build_dispatcher()

    def build_dispatcher(self):
        dispatcher=receipts.DurableDispatcher(app.allowed_user_ids)
        router=Router();register(router,app);dispatcher.include_router(router)
        return dispatcher

    def update(self,ident=1,text='/task Подготовить баннер; срок: 2026-10-15',user=101,update_id=None):
        message=Message(message_id=ident,date=datetime.now(timezone.utc),chat=Chat(id=user,type='private'),
                        from_user=User(id=user,is_bot=False,first_name='Synthetic'),text=text)
        return Update(update_id=ident if update_id is None else update_id,message=message)

    async def test_redelivery_and_changed_update_id_do_not_duplicate_text(self):
        await self.dispatcher.feed_update(self.client,self.update())
        await self.dispatcher.feed_update(self.client,self.update(update_id=900))
        self.assertEqual(len(store.recent_materials(101)),1)
        self.assertEqual(len(store.recent_drafts(101)),1)
        with store._connect() as connection:
            self.assertIsNone(connection.execute('SELECT payload_json FROM telegram_receipts').fetchone()[0])

    async def test_new_message_with_identical_text_is_a_new_task(self):
        await self.dispatcher.feed_update(self.client,self.update())
        await self.dispatcher.feed_update(self.client,self.update(2,update_id=1))
        self.assertEqual(len(store.recent_materials(101)),2)

    async def test_concurrent_admission_is_atomic(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            admitted=list(pool.map(lambda _:store.admit_text(101,'same-message','Подготовить баннер'),range(8)))
        self.assertEqual(len({item[0]['id'] for item in admitted}),1)
        self.assertEqual(sum(item[1] for item in admitted),1)

    async def test_stored_before_telegram_ack_can_resume_without_delivery(self):
        session=PollSession(self.update());client=Bot('999:synthetic-test-token',session=session)
        iterator=self.dispatcher._listen_updates(client)
        await anext(iterator)
        self.assertEqual(session.offsets,[None])
        self.assertEqual(store.recent_materials(101),[])
        await iterator.aclose()
        restarted=self.build_dispatcher()
        await restarted.resume_received(client)
        self.assertEqual(len(store.recent_materials(101)),1)
        self.assertEqual(len(store.recent_drafts(101)),1)

    async def test_message_with_link_preview_is_persisted_before_offset_and_recovered(self):
        update = self.update()
        preview = LinkPreviewOptions(url='https://example.test/meeting', prefer_large_media=False)
        update = update.model_copy(update={'message': update.message.model_copy(update={'link_preview_options': preview})})
        session = PollSession(update)
        client = Bot('999:synthetic-test-token',session=session)
        iterator = self.dispatcher._listen_updates(client)
        try:
            await anext(iterator)
            self.assertEqual(session.offsets,[None])
            with store._connect() as db:
                stored = db.execute('SELECT payload_json FROM telegram_receipts').fetchone()[0]
            restored = Update.model_validate_json(stored)
            self.assertEqual(restored.message.link_preview_options.url,preview.url)
            self.assertIs(restored.message.link_preview_options.prefer_large_media,False)
        finally:
            await iterator.aclose()
        await self.build_dispatcher().resume_received(client)
        self.assertEqual(len(store.recent_materials(101)),1)

    @unittest.skipUnless(os.name=='posix','Actual SIGKILL recovery requires production Linux')
    async def test_killed_polling_process_recovers_committed_input(self):
        original=self.update().model_dump_json(exclude_none=True)
        code='''import os,signal,sys
from aiogram.types import Update
import telegram_receipts as receipts
receipts.receive(999,Update.model_validate_json(sys.argv[1]),{101})
os.kill(os.getpid(),signal.SIGKILL)
'''
        killed=subprocess.run([sys.executable,'-c',code,original],capture_output=True,timeout=10)
        self.assertEqual(killed.returncode,-signal.SIGKILL)
        self.assertEqual(store.recent_materials(101),[])
        await self.dispatcher.resume_received(self.client)
        self.assertEqual(len(store.recent_materials(101)),1)
        self.assertEqual(len(store.recent_drafts(101)),1)

    async def test_storage_failure_stops_polling_before_ack(self):
        session=PollSession(self.update());client=Bot('999:synthetic-test-token',session=session)
        iterator=self.dispatcher._listen_updates(client)
        with patch.object(receipts,'receive',side_effect=OSError('synthetic disk full')):
            with self.assertRaises(OSError):await anext(iterator)
        self.assertEqual(session.offsets,[None])

    async def test_crash_after_text_admission_keeps_one_source_and_manual_draft(self):
        with patch.object(store,'save_draft',side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await self.dispatcher.feed_update(self.client,self.update())
        before=store.recent_materials(101)[0]
        restarted=self.build_dispatcher();await restarted.resume_received(self.client)
        after=store.recent_materials(101)
        self.assertEqual(len(after),1);self.assertEqual(after[0]['id'],before['id'])
        self.assertIn('Создать черновик',str(self.session.calls[-1].reply_markup))

    async def test_old_text_redelivery_cannot_become_an_edit(self):
        await self.dispatcher.feed_update(self.client,self.update())
        original=store.recent_materials(101)[0]
        item=store.list_items(original['draft_id'],101)[0]
        store.set_edit_request(101,item['id'],'title')
        await app.text_handler(self.update().message.as_(self.client))
        self.assertIsNone(store.get_edit_request(101)['value_json'])
        self.assertEqual(len(store.recent_materials(101)),1)

    async def test_uncertain_callback_is_visible_and_never_replayed(self):
        dispatcher=receipts.DurableDispatcher(app.allowed_user_ids)
        router=Router();calls=[]
        @router.callback_query()
        async def uncertain(query):
            calls.append('external effect may have happened')
            raise asyncio.CancelledError()
        dispatcher.include_router(router)
        query=CallbackQuery(id='unique-button',from_user=self.update().message.from_user,
                            chat_instance='synthetic',message=self.update().message,data='publish:synthetic')
        update=Update(update_id=5,callback_query=query)
        with self.assertRaises(asyncio.CancelledError):await dispatcher.feed_update(self.client,update)
        await dispatcher.resume_received(self.client)
        await dispatcher.feed_update(self.client,update)
        self.assertEqual(len(calls),1);self.assertEqual(len(receipts.attention(101)),1)
        self.assertEqual(receipts.attention(202),[])
        message=SimpleNamespace(answer=AsyncMock());await ui.history(message,101)
        self.assertIn('Прерванные действия',str(message.answer.await_args.kwargs['reply_markup']))

    async def test_unauthorized_sender_is_not_stored(self):
        await self.dispatcher.feed_update(self.client,self.update(user=202))
        with store._connect() as connection:
            self.assertEqual(connection.execute('SELECT count(*) FROM telegram_receipts').fetchone()[0],0)
        self.assertEqual(store.recent_materials(202),[])

    async def test_one_owner_is_serialized_while_other_owner_can_use_bot(self):
        os.environ['ALLOWED_TELEGRAM_USER_IDS']='101,202'
        dispatcher=receipts.DurableDispatcher(app.allowed_user_ids);router=Router()
        entered,release,events=asyncio.Event(),asyncio.Event(),[]
        @router.message()
        async def delayed(message):
            events.append((message.from_user.id,message.message_id))
            if message.from_user.id==101 and message.message_id==1:
                entered.set();await release.wait()
        dispatcher.include_router(router)
        first=asyncio.create_task(dispatcher.feed_update(self.client,self.update()))
        await entered.wait()
        second=asyncio.create_task(dispatcher.feed_update(self.client,self.update(2)))
        await dispatcher.feed_update(self.client,self.update(user=202))
        self.assertEqual(events,[(101,1),(202,1)])
        release.set();await asyncio.gather(first,second)
        self.assertEqual(events[-1],(101,2))
