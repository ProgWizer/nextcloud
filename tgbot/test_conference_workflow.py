"""Claims, project rights, uncertain recording writes and restart recovery."""
import copy
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import conference_workflow as flow
import identity
import nextcloud_objects as nc
import talk_api as talk
import workflow_store as store


class ConferenceFixture:
    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.environment = patch.dict(os.environ, {'REVIEW_DB_PATH':str(Path(self.folder.name)/'state.sqlite3')})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        store.initialize()
        self.credential = SimpleNamespace(base='https://cloud.test',uid='alice')
        self.room = {'token':'room123','id':9,'call_start':1760000000,'recording':0,
                     'has_call':True,'title':'Синтетическая встреча','moderator':True,'read_only':False}
        self.caps = SimpleNamespace(recording=True)
        self.version = 'a'*64
        self.context = identity.acting_as(101)
        self.context.__enter__()
        self.addCleanup(self.context.__exit__,None,None,None)
        self.install(identity,'credentials',lambda:self.credential)
        self.validation = self.install(identity,'validate_current',AsyncMock(side_effect=lambda:self.credential))
        self.boards = self.install(nc,'list_boards',AsyncMock(return_value=[{'id':3,'title':'Синтетический проект'}]))
        self.snapshot = self.install(talk,'recording_snapshot',AsyncMock(side_effect=self.current))
        self.room_read = self.install(talk,'room_snapshot',AsyncMock(side_effect=self.current))
        self.start = self.install(talk,'start_recording',AsyncMock(side_effect=self.started))
        self.stop = self.install(talk,'stop_recording',AsyncMock(side_effect=self.stopped))

    def install(self, module, name, value):
        item = patch.object(module,name,value)
        item.start()
        self.addCleanup(item.stop)
        return value

    async def current(self,*args):
        return {'server':self.credential.base,'uid':self.credential.uid,
                'room':copy.deepcopy(self.room),'version':self.version,'capabilities':self.caps}

    async def started(self,*args):
        self.room['recording'] = 4
        return {**await self.current(),'phase':'starting'}

    async def stopped(self,*args):
        self.room['recording'] = 0
        return {**await self.current(),'phase':'awaiting_file'}

    async def start_run(self):
        staged = await flow.stage_start(101,'room123',3,'audio')
        token = staged['token']
        claimed = store.claim_object_action(token,101)
        result = await flow.execute(101,claimed,token)
        return result,token,claimed

    def action_phase(self,token):
        with store._connect() as db:
            return db.execute('SELECT phase FROM object_actions WHERE token=?',(token,)).fetchone()[0]

class ConferenceTests(ConferenceFixture, unittest.IsolatedAsyncioTestCase):
    async def test_preview_is_readonly_and_start_requires_one_shared_claim(self):
        staged = await flow.stage_start(101,'room123',3,'audio')
        self.start.assert_not_awaited()
        self.assertEqual(flow.own_sessions(101),[])
        token = staged['token']
        self.assertIsNone(store.claim_object_action(token,102))
        claimed = store.claim_object_action(token,101)
        result = await flow.execute(101,claimed,token)
        self.assertEqual(result['phase'],'starting')
        saved = flow.own_session(101,result['run_id'])
        self.assertEqual((saved['actor_uid'],saved['board_id'],saved['call_start']),('alice',3,1760000000))
        self.assertEqual(self.action_phase(token),'done')
        self.assertIsNone(store.claim_object_action(token,101))
        with self.assertRaises(ValueError):await flow.execute(101,claimed,token)
        self.start.assert_awaited_once()

    async def test_changed_project_or_account_cancels_before_recording(self):
        for change in ('board','account','call'):
            self.room['recording'] = 0
            self.credential.uid = 'alice'
            self.boards.return_value = [{'id':3,'title':'Синтетический проект'}]
            self.version = 'a'*64
            staged = await flow.stage_start(101,'room123',3,'audio')
            token = staged['token']
            claimed = store.claim_object_action(token,101)
            if change=='board':self.boards.return_value = []
            elif change=='account':self.credential.uid = 'other'
            else:self.version = 'b'*64
            with self.subTest(change=change), self.assertRaises(ValueError):
                await flow.execute(101,claimed,token)
            self.assertEqual(self.action_phase(token),'cancelled')
        self.start.assert_not_awaited()

    async def test_wrong_owner_cannot_cancel_someone_elses_claim(self):
        staged = await flow.stage_start(101,'room123',3,'audio')
        token = staged['token']
        claimed = store.claim_object_action(token,101)
        with self.assertRaises(ValueError):await flow.execute(102,claimed,token)
        self.assertEqual(self.action_phase(token),'running')
        self.start.assert_not_awaited()

    async def test_uncertain_post_is_not_retried_and_keeps_room_locked(self):
        self.start.side_effect = talk.TalkUncertain('synthetic timeout')
        result,token,_ = await self.start_run()
        self.assertEqual(result['phase'],'attention')
        self.assertEqual(self.action_phase(token),'attention')
        with self.assertRaises(ValueError):await flow.stage_start(101,'room123',3,'audio')
        self.start.assert_awaited_once()

    async def test_read_can_confirm_uncertain_start_without_another_post(self):
        self.start.side_effect = talk.TalkUncertain('synthetic timeout')
        result,token,_ = await self.start_run()
        self.room['recording'] = 2
        refreshed = await flow.refresh(101,result['run_id'])
        self.assertEqual(refreshed['run']['phase'],'recording')
        self.assertEqual(self.action_phase(token),'done')
        self.start.assert_awaited_once()

    async def test_different_call_cannot_confirm_old_uncertain_post(self):
        self.start.side_effect = talk.TalkUncertain('synthetic timeout')
        result,token,_ = await self.start_run()
        self.room.update(recording=2,call_start=1760000500)
        refreshed = await flow.refresh(101,result['run_id'])
        self.assertEqual(refreshed['run']['phase'],'attention')
        self.assertEqual(self.action_phase(token),'attention')

    async def test_stop_uses_same_session_and_is_not_file_delivery(self):
        result,_,_ = await self.start_run()
        staged = await flow.stage_stop(101,result['run_id'])
        token = staged['token']
        ended = await flow.execute(101,store.claim_object_action(token,101),token)
        self.assertEqual(ended,{'run_id':result['run_id'],'phase':'awaiting_file'})
        self.assertEqual(len(flow.own_sessions(101)),1)
        self.assertGreater(flow.own_session(101,result['run_id'])['stopped_at'],0)
        self.stop.assert_awaited_once()
        self.assertNotIn('file',ended)

    async def test_revoked_room_or_project_cannot_read_saved_results(self):
        result,_,_ = await self.start_run()
        self.boards.return_value = []
        with self.assertRaises(ValueError):await flow.refresh(101,result['run_id'])
        self.boards.return_value = [{'id':3,'title':'Синтетический проект'}]
        self.room_read.side_effect = nc.NextcloudError('synthetic revoked',status=403)
        with self.assertRaises(nc.NextcloudError):await flow.refresh(101,result['run_id'])

    async def test_new_native_call_cannot_be_stopped_using_old_session(self):
        result,_,_ = await self.start_run()
        self.room['call_start'] += 10
        with self.assertRaises(ValueError):await flow.stage_stop(101,result['run_id'])
        self.stop.assert_not_awaited()

    async def test_external_call_end_waits_for_file_without_claiming_end_time(self):
        result,_,_ = await self.start_run()
        self.room.update(has_call=False,call_start=0,recording=0)
        refreshed = await flow.refresh(101,result['run_id'])
        self.assertEqual(refreshed['run']['phase'],'awaiting_file')
        self.assertIsNone(refreshed['run']['stopped_at'])
        self.assertGreater(refreshed['run']['ended_observed_at'],0)

    async def test_stop_rejection_releases_claim_and_retains_active_session(self):
        result,_,_ = await self.start_run()
        self.stop.side_effect = talk.TalkError('synthetic forbidden')
        staged = await flow.stage_stop(101,result['run_id'])
        token = staged['token']
        with self.assertRaises(talk.TalkError):
            await flow.execute(101,store.claim_object_action(token,101),token)
        saved = flow.own_session(101,result['run_id'])
        self.assertEqual(saved['phase'],'starting')
        self.assertIsNone(saved['stop_token'])
        self.assertEqual(self.action_phase(token),'cancelled')

    async def test_timeout_stop_is_reconciled_by_read_without_exact_end_claim(self):
        result,_,_ = await self.start_run()
        self.stop.side_effect = talk.TalkUncertain('synthetic timeout')
        staged = await flow.stage_stop(101,result['run_id'])
        token = staged['token']
        uncertain = await flow.execute(101,store.claim_object_action(token,101),token)
        self.assertEqual(uncertain['phase'],'attention')
        self.room['recording'] = 0
        saved = (await flow.refresh(101,result['run_id']))['run']
        self.assertEqual(saved['phase'],'awaiting_file')
        self.assertIsNone(saved['stopped_at'])
        self.assertEqual(self.action_phase(token),'done')
        self.stop.assert_awaited_once()

    async def test_user_or_uid_change_does_not_expose_stored_sessions(self):
        result,_,_ = await self.start_run()
        with self.assertRaises(ValueError):flow.own_session(102,result['run_id'])
        self.credential.uid = 'other'
        self.assertEqual(flow.own_sessions(101),[])
        with self.assertRaises(ValueError):flow.own_session(101,result['run_id'])

    async def test_shared_resource_blocks_another_ready_start_after_claim(self):
        first = await flow.stage_start(101,'room123',3,'audio')
        claimed = store.claim_object_action(first['token'],101)
        with self.assertRaises(ValueError):await flow.stage_start(101,'room123',3,'video')
        self.assertIsNotNone(claimed)
        self.start.assert_not_awaited()

    async def test_restart_after_claim_never_replays_a_pending_recording(self):
        staged = await flow.stage_start(101,'room123',3,'audio')
        token = staged['token']
        claimed = store.claim_object_action(token,101)
        ident,_ = flow._begin(101,claimed,token)
        store.recover_interrupted_materials()
        self.assertEqual(flow.own_session(101,ident)['phase'],'attention')
        self.assertEqual(self.action_phase(token),'attention')
        self.assertEqual((await flow.refresh(101,ident))['run']['phase'],'attention')
        self.start.assert_not_awaited()

    async def test_cancellation_during_request_retains_uncertain_claim(self):
        import asyncio
        self.start.side_effect = asyncio.CancelledError
        staged = await flow.stage_start(101,'room123',3,'audio')
        token = staged['token']
        with self.assertRaises(asyncio.CancelledError):
            await flow.execute(101,store.claim_object_action(token,101),token)
        self.assertEqual(self.action_phase(token),'attention')
        self.assertEqual(flow.own_sessions(101)[0]['phase'],'attention')

    async def test_acknowledged_old_call_does_not_block_a_new_native_call(self):
        first,_,_ = await self.start_run()
        self.room.update(recording=0,call_start=1760000500)
        second,_,_ = await self.start_run()
        self.assertNotEqual(first['run_id'],second['run_id'])
        self.assertEqual(len(flow.own_sessions(101)),2)
