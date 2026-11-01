"""Real aiogram consent -> background observation -> employee report and stop."""
import asyncio
from datetime import datetime,timezone
import unittest
from unittest.mock import AsyncMock

from aiogram import F
from aiogram.filters import Command

import attendance_ui as app
import conference_attendance as attendance
import identity
import nextcloud_objects as nc
import project_history as history
import project_reports as reports
import report_ui
import talk_api as talk
from test_conference_ui import ConferenceUIFixture
import workflow_store as store


class AttendanceUITests(ConferenceUIFixture,unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.now = int(datetime(2026,11,2,12,tzinfo=timezone.utc).timestamp())
        self.install(attendance.time,'time',lambda:self.now)
        self.room['call_start'] = self.now-600
        self.routes.callback_query.register(app.callback,F.data.startswith('aw:'))
        self.routes.message.register(report_ui.entry_message,Command('employee'))
        self.routes.callback_query.register(report_ui.callback,F.data.startswith('rep:'))
        self.native = self.install(talk,'participant_snapshot',AsyncMock(side_effect=self.sample))

    async def sample(self,*args):
        return {'server':'https://cloud.test','uid':'alice','room_id':9,'call_start':self.room['call_start'],
            'started_at':self.now,'observed_at':self.now,'source_at':self.now,'incomplete':False,
            'people':[{'uid':'only-in-call','last_ping':self.now-1,'in_call':1}]}

    async def watch_preview(self):
        await self.send(text='/conference')
        await self.send(button='cf:rooms:0')
        await self.send(button=self.button('cf:room:'))
        await self.send(button=self.button('aw:boards:'))
        await self.send(button=self.button('aw:project:'))
        return self.button('o:confirm:')

    def configure_report(self):
        self.install(reports,'snapshot',AsyncMock(return_value={'boards':[{'id':3,'title':'Синтетический проект'}],
            'tasks':[],'warnings':[],'version':'fixed'}))
        self.install(history,'collect',AsyncMock(return_value={'events':[],'warnings':[],'observed_since':None}))
        self.install(history,'revalidate',AsyncMock(return_value=([],[])))
        return self.install(nc,'list_board_users',AsyncMock(return_value=[{'uid':'alice','displayname':'Владелец'}]))

    async def test_tracking_without_recording_backend_requires_single_private_confirmation(self):
        self.caps.recording = False
        callback = await self.watch_preview()
        self.assertIn('Звук не записывается',self.session.calls[-1].text)
        self.assertEqual(attendance.watches(),[])
        await self.send(button=callback,user_id=202)
        self.assertEqual(attendance.watches(),[])
        await self.send(button=callback)
        self.assertIn('Учёт включён',self.session.calls[-1].text)
        self.assertEqual(len(attendance.watches()),1)
        await self.send(button=callback)
        self.assertEqual(len(attendance.watches()),1)
        self.start.assert_not_awaited()
        self.stop.assert_not_awaited()
        self.native.assert_not_awaited()

    async def test_background_observation_appears_in_employee_report_with_native_uid_and_source(self):
        callback = await self.watch_preview()
        await self.send(button=callback)
        ident = attendance.watches()[0]['id']
        self.install(identity,'binding',lambda user:{'server':'https://cloud.test','uid':'alice','status':'active'})
        worker = asyncio.create_task(attendance.serve(lambda:{101}))
        try:
            for _ in range(100):
                if attendance.own_watch(101,ident)['last_success']:break
                await asyncio.sleep(.02)
            self.assertIsNotNone(attendance.own_watch(101,ident)['last_success'])
        finally:
            worker.cancel()
            await asyncio.gather(worker,return_exceptions=True)
        self.configure_report()
        await self.send(text='/employee only-in-call 2026-11-02 2026-11-02 board=3')
        texts = '\n'.join(getattr(call,'text','') or '' for call in self.session.calls)
        self.assertIn('подтверждённых наблюдений: 1',texts)
        self.assertIn('https://cloud.test/call/room123',texts)
        self.assertIn('Непрерывность и длительность участия не установлены',texts)
        self.assertEqual(store.recent_materials(101),[])
        self.start.assert_not_awaited()

    async def test_stop_requires_confirmation_and_never_stops_native_call_or_recording(self):
        await self.send(button=await self.watch_preview())
        ident = attendance.watches()[0]['id']
        await self.send(button='aw:status:'+ident)
        await self.send(button=self.button('aw:stop:'))
        self.assertEqual(attendance.own_watch(101,ident)['status'],'active')
        await self.send(button=self.button('o:confirm:'))
        self.assertEqual(attendance.own_watch(101,ident)['status'],'stopped')
        self.stop.assert_not_awaited()

    async def test_group_and_another_owner_cannot_open_saved_watch(self):
        await self.send(button=await self.watch_preview())
        ident = attendance.watches()[0]['id']
        for change in ({'user_id':202},{'private':False}):
            await self.send(button='aw:status:'+ident,**change)
            last = getattr(self.session.calls[-1],'text','') or ''
            self.assertNotIn(self.room['title'],last)

    async def test_changed_call_or_revoked_project_cancels_confirmation(self):
        callback = await self.watch_preview()
        self.room['call_start'] += 60
        await self.send(button=callback)
        self.assertEqual(attendance.watches(),[])
        callback = await self.watch_preview()
        self.boards.return_value = []
        await self.send(button=callback)
        self.assertEqual(attendance.watches(),[])

    async def test_revoked_project_hides_saved_room_and_employee_observations(self):
        await self.send(button=await self.watch_preview())
        self.boards.return_value = []
        await self.send(button='aw:list:0')
        self.assertNotIn(self.room['title'],self.session.calls[-1].text)

    async def test_room_access_revoked_during_report_preparation_discards_saved_attendance(self):
        await self.send(button=await self.watch_preview())
        await attendance.observe(101,attendance.watches()[0]['id'])
        members = self.configure_report()
        async def revoke(*args):
            self.room_read.side_effect = nc.NextcloudError('synthetic revoked',status=403)
            return [{'uid':'alice'}]
        members.side_effect = revoke
        await self.send(text='/employee only-in-call 2026-11-02 2026-11-02 board=3')
        text = self.session.calls[-1].text
        self.assertIn('Аккаунт сотрудника не подтверждён',text)
        self.assertNotIn(self.room['title'],text)
        self.assertNotIn('/call/room123',text)

    async def test_employee_picker_includes_only_verified_native_attendance_uid(self):
        await self.send(button=await self.watch_preview())
        await attendance.observe(101,attendance.watches()[0]['id'])
        self.configure_report()
        await self.send(text='/employee 2026-11-02 2026-11-02 board=3')
        captions = [button.text for row in self.session.calls[-1].reply_markup.inline_keyboard for button in row]
        self.assertTrue(any('only-in-call' in caption for caption in captions))
