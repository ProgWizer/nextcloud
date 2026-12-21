from contextlib import nullcontext
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch,AsyncMock

from aiogram.exceptions import TelegramRetryAfter,TelegramBadRequest
from aiogram.methods import SendMessage
import workflow_store as store
import meeting_notice_delivery as delivery
import telemost_ui as ui
import bitrix_simple as bitrix


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        env=patch.dict(os.environ,{'REVIEW_DB_PATH':str(Path(self.tmp.name)/'state.db')})
        env.start();self.addCleanup(env.stop)
        with store._connect() as db:
            db.execute('''CREATE TABLE telemost_jobs(id TEXT PRIMARY KEY,user_id INTEGER,server TEXT,
                actor_uid TEXT,created INTEGER,state TEXT,status_message_id INTEGER,last_notice TEXT)''')
            db.execute("INSERT INTO telemost_jobs VALUES('run',103,'https://next.example','person',1000,'submitted',NULL,'')")
        delivery.initialize()
        for target,replacement in (
            ('identity.acting_as',lambda user:nullcontext()),
            ('identity.credentials',lambda:SimpleNamespace(base='https://next.example',uid='person')),
            ('telemost_ui.card_text',lambda row:'current status'),
            ('telemost_ui.controls',lambda row:None)):
            p=patch(target,replacement);p.start();self.addCleanup(p.stop)
        self.clock=patch('time.time',return_value=2000);self.clock.start();self.addCleanup(self.clock.stop)
        self.bot=SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=55)),edit_message_text=AsyncMock())
        self.method=SendMessage(chat_id=103,text='fixture')

    def row(self):
        with store._connect() as db:return dict(db.execute('SELECT * FROM telemost_jobs').fetchone())

    def editing(self):
        with store._connect() as db:db.execute('UPDATE telemost_jobs SET status_message_id=44')

    async def test_send_once_and_unchanged_card_skips_api(self):
        await ui.refresh_card(self.bot,'run',103);await ui.refresh_card(self.bot,'run',103)
        self.assertEqual(self.bot.send_message.await_count,1)
        self.assertEqual(self.row()['status_message_id'],55)

    async def test_floodwait_persisted_and_other_run_cannot_send(self):
        self.bot.send_message.side_effect=TelegramRetryAfter(method=self.method,message='Flood',retry_after=60)
        with self.assertRaises(TelegramRetryAfter):await ui.refresh_card(self.bot,'run',103)
        delivery.initialize()  # A restart must not clear the server's deadline.
        self.assertFalse(delivery.reserve('other',104,sending=True))
        await ui.refresh_card(self.bot,'run',103)
        self.assertEqual(self.bot.send_message.await_count,1)
        with patch('time.time',return_value=2062):
            self.bot.send_message.side_effect=None
            await ui.refresh_card(self.bot,'run',103)
        self.assertEqual(self.row()['status_message_id'],55)

    async def test_uncertain_send_not_replayed(self):
        self.bot.send_message.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):await ui.refresh_card(self.bot,'run',103)
        with patch('time.time',return_value=9999):await ui.refresh_card(self.bot,'run',103)
        self.assertEqual(self.bot.send_message.await_count,1)

    async def test_uncertain_edit_can_retry_after_backoff(self):
        self.editing();self.bot.edit_message_text.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):await ui.refresh_card(self.bot,'run',103)
        await ui.refresh_card(self.bot,'run',103)
        self.assertEqual(self.bot.edit_message_text.await_count,1)
        with patch('time.time',return_value=2100):
            self.bot.edit_message_text.side_effect=None
            await ui.refresh_card(self.bot,'run',103)
        self.assertEqual(self.row()['last_notice'],'current status')

    async def test_not_modified_commits_receipt(self):
        self.editing();self.bot.edit_message_text.side_effect=TelegramBadRequest(method=self.method,message='message is not modified')
        await ui.refresh_card(self.bot,'run',103);await ui.refresh_card(self.bot,'run',103)
        self.assertEqual(self.bot.edit_message_text.await_count,1)
        self.assertEqual(self.row()['last_notice'],'current status')

    async def test_deleted_message_does_not_trigger_archive_send(self):
        self.editing();self.bot.edit_message_text.side_effect=TelegramBadRequest(method=self.method,message='message to edit not found')
        with self.assertRaises(TelegramBadRequest):await ui.refresh_card(self.bot,'run',103)
        with patch('time.time',return_value=9999):await ui.refresh_card(self.bot,'run',103)
        self.bot.send_message.assert_not_awaited()
        self.assertEqual(self.row()['status_message_id'],44)

    async def test_old_unannounced_archive_not_sent(self):
        with store._connect() as db:db.execute("UPDATE telemost_jobs SET state='done',created=1")
        with patch('time.time',return_value=100000):await ui.refresh_card(self.bot,'run',103)
        self.bot.send_message.assert_not_awaited()

    def test_spacing_and_atomic_claim(self):
        self.assertTrue(delivery.reserve('run',103,sending=True))
        self.assertFalse(delivery.reserve('other',103,sending=True))
        with patch('time.time',return_value=2003):
            self.assertFalse(delivery.reserve('run',103,sending=True))
            self.assertTrue(delivery.reserve('other',103,sending=True))


class StatusTests(unittest.TestCase):
    def phase(self,*,partial=False,status='passed',generation='ready',protocol=''):
        row=dict(state='done',material_id='m',user_id=103,material_status=status,
                 generation_state=generation,protocol_text=protocol)
        with patch.object(store,'get_material',return_value={'capture_partial':partial}):
            return bitrix.phase(SimpleNamespace(),{},row)

    def test_partial_does_not_claim_generation(self):
        text,stage=self.phase(partial=True)
        self.assertEqual(stage,'checked');self.assertIn('не создавался',text)
        self.assertNotIn('Готовлю',text)

    def test_ready_waits_without_false_generation_claim(self):
        text,stage=self.phase()
        self.assertIn('пока не создан',text);self.assertEqual(stage,'processing')

    def test_actual_generation_including_manual_partial(self):
        for partial in (True,False):
            text,stage=self.phase(partial=partial,generation='generating')
            self.assertIn('Готовлю протокол',text);self.assertEqual(stage,'processing')

    def test_completed_and_failed_generation(self):
        self.assertEqual(self.phase(generation='done',protocol='result')[1],'ready')
        self.assertEqual(self.phase(generation='attention')[1],'error')

    def test_telegram_partial_is_explicit(self):
        text=ui.processing_status({'status':'passed','capture_partial':1},None,automatic=True)
        self.assertIn('не создавался',text)


class BitrixRefreshTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        env=patch.dict(os.environ,{'REVIEW_DB_PATH':str(Path(self.tmp.name)/'state.db')});env.start();self.addCleanup(env.stop)
        with store._connect() as db:
            db.execute('CREATE TABLE bitrix_self_drafts(token TEXT PRIMARY KEY,created INTEGER,last_status TEXT)')
        with patch('time.time',return_value=2000):bitrix.initialize()
        with store._connect() as db:db.execute("INSERT INTO bitrix_self_drafts VALUES('token',2001,'old')")
        self.backend=SimpleNamespace(run_for=lambda token:{'state':'done','material_id':'m'})

    async def refresh(self,stage):
        with patch('bitrix_simple.phase',return_value=('new',stage)),patch('bitrix_simple.show_card',new_callable=AsyncMock) as show, \
             patch('bitrix_simple.notify',new_callable=AsyncMock) as notify,patch('time.time',return_value=2005):
            await bitrix.refresh(self.backend,None,None)
            return show,notify

    async def test_progress_updates_card_without_extra_message(self):
        show,notify=await self.refresh('processing')
        show.assert_awaited_once();notify.assert_not_awaited()

    async def test_ready_sends_final_notice(self):
        _,notify=await self.refresh('ready');notify.assert_awaited_once()

    async def test_new_partial_sends_checked_notice(self):
        _,notify=await self.refresh('checked');notify.assert_awaited_once()

    async def test_old_partial_card_corrected_without_archive_notification(self):
        with store._connect() as db:db.execute('UPDATE bitrix_self_drafts SET created=1999')
        show,notify=await self.refresh('checked')
        show.assert_awaited_once();notify.assert_not_awaited()


if __name__=='__main__':unittest.main()
