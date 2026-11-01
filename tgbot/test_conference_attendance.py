"""Persistent personal observations, consent, races, gaps and historical access."""
import asyncio
import copy
from datetime import datetime,timezone
import os
import unittest
from unittest.mock import AsyncMock,patch

import conference_attendance as attendance
import identity
import nextcloud_objects as nc
import talk_api as talk
from test_conference_workflow import ConferenceFixture
import workflow_store as store


class AttendanceFixture(ConferenceFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.now = int(datetime(2026,11,2,12,tzinfo=timezone.utc).timestamp())
        self.room['call_start'] = self.now-600
        self.install(attendance.time,'time',lambda:self.now)
        env = patch.dict(os.environ,{'NEXTCLOUD_PUBLIC_URL':'https://cloud.test'})
        env.start()
        self.addCleanup(env.stop)
        self.native = self.install(talk,'participant_snapshot',AsyncMock(side_effect=self.sample))

    async def sample(self,*args):
        return {'server':'https://cloud.test','uid':self.credential.uid,'room_id':9,
            'call_start':self.room['call_start'],'started_at':self.now,'observed_at':self.now,
            'source_at':self.now,'people':[{'uid':'bob','last_ping':self.now-1,'in_call':3}],'incomplete':False}

    async def start_watch(self):
        value = await attendance.stage_start(101,'room123',3)
        claimed = store.claim_object_action(value['token'],101)
        result = await attendance.execute(101,claimed,value['token'])
        return result['watch_id'],value['token']

    async def collect(self,boards=None):
        return await attendance.collect('2026-11-02','2026-11-02',{3} if boards is None else boards)


class AttendanceTests(AttendanceFixture,unittest.IsolatedAsyncioTestCase):
    async def test_preview_does_not_watch_and_native_recording_is_never_requested(self):
        value = await attendance.stage_start(101,'room123',3)
        self.assertEqual(attendance.watches(),[])
        self.assertIsNone(store.claim_object_action(value['token'],202))
        claimed = store.claim_object_action(value['token'],101)
        result = await attendance.execute(101,claimed,value['token'])
        self.assertEqual(attendance.own_watch(101,result['watch_id'])['status'],'active')
        with self.assertRaises(ValueError):await attendance.execute(101,claimed,value['token'])
        self.start.assert_not_awaited()
        self.stop.assert_not_awaited()
        self.native.assert_not_awaited()

    async def test_changed_call_or_project_during_confirmation_does_not_enable_watch(self):
        for change in ('call','board'):
            self.boards.return_value = [{'id':3,'title':'Синтетический проект'}]
            value = await attendance.stage_start(101,'room123',3)
            claimed = store.claim_object_action(value['token'],101)
            if change=='call':self.room['call_start'] += 1
            else:self.boards.return_value = []
            with self.assertRaises(ValueError):await attendance.execute(101,claimed,value['token'])
            self.assertEqual(attendance.watches(),[])

    async def test_evidence_persists_after_restart_and_duplicate_server_second_is_not_double_counted(self):
        ident,_ = await self.start_watch()
        await attendance.observe(101,ident)
        await attendance.observe(101,ident,force=True)
        store.initialize()
        attendance.recover()
        result = await self.collect()
        self.assertEqual(len(result['entries']),1)
        entry = result['entries'][0]
        self.assertEqual((entry['uid'],entry['samples'],entry['first_seen']),('bob',1,self.now))
        self.assertEqual(entry['url'],'https://cloud.test/call/room123')
        self.assertNotIn('duration',entry)
        self.assertTrue(any('длительность' in text for text in result['warnings']))

    async def test_personal_scope_and_current_room_project_permissions_hide_saved_evidence(self):
        ident,_ = await self.start_watch()
        await attendance.observe(101,ident)
        with identity.acting_as(202):
            self.assertEqual(attendance.watches(),[])
            self.assertEqual((await self.collect())['entries'],[])
            with self.assertRaises(ValueError):attendance.own_watch(202,ident)
        self.boards.return_value = []
        self.assertEqual((await self.collect())['entries'],[])
        self.boards.return_value = [{'id':3,'title':'Синтетический проект'}]
        self.room_read.side_effect = nc.NextcloudError('synthetic revoked',status=403)
        result = await self.collect()
        self.assertEqual(result['entries'],[])
        self.assertNotIn('Синтетическая встреча',str(result))

    async def test_rebinding_and_different_server_never_reuse_observations(self):
        ident,_ = await self.start_watch()
        await attendance.observe(101,ident)
        self.credential.uid = 'replacement'
        self.assertEqual((await self.collect())['entries'],[])
        self.credential.uid = 'alice'
        self.credential.base = 'https://other.test'
        self.assertEqual((await self.collect())['entries'],[])

    async def test_failed_or_partial_samples_preserve_gap_without_attendance_claim(self):
        ident,_ = await self.start_watch()
        self.native.side_effect = talk.TalkError('synthetic unavailable')
        await attendance.observe(101,ident)
        result = await self.collect()
        self.assertEqual(result['entries'],[])
        self.assertTrue(any('пропуски' in note for note in result['warnings']))
        self.now += 40
        async def partial(*args):return {**await self.sample(),'incomplete':True}
        self.native.side_effect = partial
        await attendance.observe(101,ident)
        self.assertEqual((await self.collect())['entries'][0]['samples'],1)

    async def test_new_call_ends_watch_and_never_observes_successor_automatically(self):
        ident,_ = await self.start_watch()
        self.native.side_effect = talk.TalkCallEnded('synthetic ended')
        await attendance.observe(101,ident)
        self.assertEqual(attendance.own_watch(101,ident)['status'],'ended')
        await attendance.observe(101,ident,force=True)
        self.native.assert_awaited_once()
        self.assertEqual((await self.collect())['entries'],[])

    async def test_confirmed_stop_keeps_old_evidence_and_blocks_future_sampling(self):
        ident,_ = await self.start_watch()
        await attendance.observe(101,ident)
        value = await attendance.stage_stop(101,ident)
        await attendance.execute(101,store.claim_object_action(value['token'],101),value['token'])
        await attendance.observe(101,ident,force=True)
        self.native.assert_awaited_once()
        self.assertEqual((await self.collect())['entries'][0]['samples'],1)

    async def test_stop_during_pending_read_prevents_late_evidence_write(self):
        ident,_ = await self.start_watch()
        entered,release = asyncio.Event(),asyncio.Event()
        async def delayed(*args):
            entered.set()
            await release.wait()
            return await self.sample()
        self.native.side_effect = delayed
        job = asyncio.create_task(attendance.observe(101,ident))
        await entered.wait()
        value = await attendance.stage_stop(101,ident)
        await attendance.execute(101,store.claim_object_action(value['token'],101),value['token'])
        release.set()
        await job
        self.assertEqual((await self.collect())['entries'],[])

    async def test_ownership_and_project_filters_apply_before_report(self):
        ident,_ = await self.start_watch()
        await attendance.observe(101,ident)
        self.assertEqual((await self.collect({99}))['entries'],[])
        self.assertEqual((await attendance.collect('2026-11-01','2026-11-01',{3}))['entries'],[])

    async def test_read_interval_and_recover_do_not_replay_external_mutations(self):
        ident,_ = await self.start_watch()
        await attendance.observe(101,ident)
        await attendance.observe(101,ident)
        self.native.assert_awaited_once()
        attendance.recover()
        self.now += 31
        await attendance.observe(101,ident)
        self.assertEqual((await self.collect())['entries'][0]['samples'],2)
        self.start.assert_not_awaited()

    async def test_recovery_cancels_uncommitted_local_confirmation_without_creating_watch(self):
        value = await attendance.stage_start(101,'room123',3)
        store.claim_object_action(value['token'],101)
        store.recover_interrupted_materials()
        self.assertEqual(attendance.watches(),[])
        with store._connect() as db:
            self.assertEqual(db.execute('SELECT phase FROM object_actions WHERE token=?',(value['token'],)).fetchone()[0],'cancelled')

    async def test_old_failure_cannot_stop_a_new_confirmed_generation(self):
        ident,old = await self.start_watch()
        value = await attendance.stage_stop(101,ident)
        await attendance.execute(101,store.claim_object_action(value['token'],101),value['token'])
        same,_ = await self.start_watch()
        self.assertEqual(same,ident)
        attendance._failure(ident,self.now,'call_ended',status='ended',generation=old)
        self.assertEqual(attendance.own_watch(101,ident)['status'],'active')

    async def test_repeated_source_date_does_not_pretend_a_new_attendance_time(self):
        ident,_ = await self.start_watch()
        original = await self.sample()
        self.native.side_effect = None
        self.native.return_value = original
        await attendance.observe(101,ident)
        self.now += 40
        self.native.return_value = {**original,'observed_at':self.now}
        await attendance.observe(101,ident)
        self.assertEqual(attendance.own_watch(101,ident)['last_success'],original['source_at'])
        self.assertEqual((await self.collect())['entries'][0]['samples'],1)

    async def test_worker_stops_on_removed_allowlist_without_reading_participants(self):
        ident,_ = await self.start_watch()
        self.install(identity,'binding',lambda user:{'server':'https://cloud.test','uid':'alice','status':'active'})
        task = asyncio.create_task(attendance.serve(lambda:set()))
        try:
            for _ in range(100):
                if attendance.own_watch(101,ident)['status']=='stopped':break
                await asyncio.sleep(.01)
            self.assertEqual(attendance.own_watch(101,ident)['status'],'stopped')
        finally:
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)
        self.native.assert_not_awaited()
