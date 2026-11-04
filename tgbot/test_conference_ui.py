"""Native aiogram routes: private selections and one-shot Talk confirmation."""
import copy
from datetime import datetime, timezone
import os
import unittest
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Chat, Message, Update, User

import conference_ui as app
import conference_import as imports
import conference_workflow as flow
from identity_ui import IdentityMiddleware
import object_actions
import talk_api as talk
import talk_recording_files as files
from test_conference_workflow import ConferenceFixture
from test_phone_flow import SyntheticSession
import workflow_store as store


class ConferenceUIFixture(ConferenceFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        env = patch.dict(os.environ,{'ALLOWED_TELEGRAM_USER_IDS':'101,202',
                                    'NEXTCLOUD_PUBLIC_URL':'https://cloud.test'})
        env.start()
        self.addCleanup(env.stop)
        self.install(talk,'rooms',AsyncMock(side_effect=lambda:{'capabilities':self.caps,'rooms':[copy.deepcopy(self.room)]}))
        self.dispatcher,self.routes,self.actions = Dispatcher(),Router(),Router()
        self.dispatcher.update.outer_middleware(IdentityMiddleware())
        self.routes.message.register(app.entry_message,Command('conference'))
        self.routes.message.register(app.entry_message,F.text == app.LABEL)
        self.routes.callback_query.register(app.callback,F.data.startswith('cf:'))
        self.actions.callback_query.register(object_actions.action_callback,F.data.startswith('o:'))
        self.dispatcher.include_router(self.routes)
        self.dispatcher.include_router(self.actions)
        self.session = SyntheticSession()
        self.client = Bot('999:synthetic-test-token',session=self.session)
        self.addAsyncCleanup(self.client.session.close)
        self.sequence = 0

    async def send(self, *, text=None, button=None, user_id=101, private=True):
        self.sequence += 1
        user = User(id=user_id,is_bot=False,first_name='Synthetic')
        message = Message(message_id=self.sequence,date=datetime.now(timezone.utc),
                          chat=Chat(id=user_id if private else -100,type='private' if private else 'supergroup'),
                          from_user=user,text=text)
        update = Update(update_id=self.sequence,message=message) if text is not None else Update(
            update_id=self.sequence,callback_query=CallbackQuery(id=str(self.sequence),from_user=user,
              message=message,chat_instance='synthetic',data=button))
        await self.dispatcher.feed_update(self.client,update)
        return self.session.calls[-1]

    def button(self,prefix):
        for row in self.session.calls[-1].reply_markup.inline_keyboard:
            for item in row:
                if item.callback_data and item.callback_data.startswith(prefix):return item.callback_data
        self.fail('Missing expected callback '+prefix)

    async def preview(self):
        await self.send(text='/conference')
        await self.send(button='cf:rooms:0')
        await self.send(button=self.button('cf:room:'))
        await self.send(button=self.button('cf:boards:'))
        await self.send(button=self.button('cf:project:'))
        await self.send(button=self.button('cf:preview:'))
        return self.button('o:confirm:')

class ConferenceUITests(ConferenceUIFixture, unittest.IsolatedAsyncioTestCase):
    async def test_stored_talk_file_reaches_the_durable_media_queue_once(self):
        result, _, _ = await self.start_run()
        ident = result['run_id']
        staged = await flow.stage_stop(101, ident)
        token = staged['token']
        await flow.execute(101, store.claim_object_action(token, 101), token)
        metadata = {'file_id': 73, 'name': 'recording.ogg', 'size': 4096,
                    'etag': '"recording-v1"', 'path': '/remote.php/dav/files/alice/recording.ogg'}
        notice = {'notice_id': 11, 'file_id': 73, 'name': 'recording.ogg',
                  'published_at': int(datetime.now(timezone.utc).timestamp())}
        self.install(files, 'notices', AsyncMock(return_value=[notice]))
        self.install(files, 'selected_notice', AsyncMock(return_value=notice))
        version = self.install(files, 'file_version', AsyncMock(return_value=metadata))
        await self.send(button='cf:status:' + ident)
        await self.send(button=self.button('cf:files:'))
        await self.send(button=self.button('cf:file:'))
        confirm = self.button('o:confirm:')
        self.assertIn(self.room['title'], self.session.calls[-1].text)
        self.assertEqual(store.recent_materials(101), [])
        await self.send(button=confirm, user_id=202)
        self.assertEqual(store.recent_materials(101), [])
        await self.send(button=confirm)
        self.assertIn('поставлена в очередь', self.session.calls[-1].text)
        await self.send(button=confirm)
        material_id = imports.existing(101, ident)
        with store._connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM media_jobs').fetchone()[0], 1)
            job = dict(db.execute('SELECT * FROM media_jobs WHERE material_id=?', (material_id,)).fetchone())
        self.assertEqual((job['file_id'], job['state']), (imports.SOURCE, 'queued'))
        self.assertEqual((await imports.source(job))['file_id'], 73)
        version.return_value = {**metadata, 'etag': '"new-version"'}
        with self.assertRaisesRegex(ValueError, 'изменилась'):
            await imports.source(job)
        self.boards.return_value = []
        with self.assertRaisesRegex(ValueError, 'Нет доступа'):
            await imports.source(job)

    async def test_full_native_route_start_stop_and_repeated_confirmations(self):
        callback = await self.preview()
        self.assertIn('Запустить запись Talk?',self.session.calls[-1].text)
        self.start.assert_not_awaited()
        await self.send(button=callback,user_id=202)
        self.start.assert_not_awaited()
        await self.send(button=callback)
        self.start.assert_awaited_once()
        self.assertIn('запускает запись',self.session.calls[-1].text)
        self.assertEqual(store.recent_materials(101),[])
        await self.send(button=callback)
        self.start.assert_awaited_once()
        ident = flow.own_sessions(101)[0]['id']
        await self.send(button='cf:status:'+ident)
        await self.send(button=self.button('cf:stop:'))
        self.assertIn('Остановить запись Talk?',self.session.calls[-1].text)
        stop = self.button('o:confirm:')
        await self.send(button=stop)
        self.stop.assert_awaited_once()
        self.assertEqual(flow.own_session(101,ident)['phase'],'awaiting_file')
        self.assertEqual(store.recent_materials(101),[])

    async def test_view_token_from_another_owner_cannot_choose_a_project(self):
        await self.send(text='/conference')
        await self.send(button='cf:rooms:0')
        callback = self.button('cf:room:')
        await self.send(button=callback,user_id=202)
        self.assertNotIn(self.room['title'],self.session.calls[-1].text)
        self.start.assert_not_awaited()

    async def test_group_chat_does_not_list_private_conferences(self):
        await self.send(text='/conference',private=False)
        talk.rooms.assert_not_awaited()
        self.start.assert_not_awaited()

    async def test_revoked_project_hides_saved_room_title(self):
        await self.start_run()
        self.boards.return_value = []
        await self.send(button='cf:runs:0')
        self.assertNotIn(self.room['title'],self.session.calls[-1].text)
        self.assertIn('Не удалось подтвердить доступ',self.session.calls[-1].text)

    async def test_uncertain_start_is_reported_without_repeating_request(self):
        self.start.side_effect = talk.TalkUncertain('synthetic timeout')
        callback = await self.preview()
        await self.send(button=callback)
        self.assertIn('не подтверждён',self.session.calls[-1].text)
        await self.send(button=callback)
        self.start.assert_awaited_once()

    async def test_menu_entry_clears_other_pending_text_mode(self):
        store.set_input_mode(101,'card')
        await self.send(text=app.LABEL)
        self.assertIsNone(store.get_input_mode(101))
        self.assertIn('Конференции Talk',self.session.calls[-1].text)
