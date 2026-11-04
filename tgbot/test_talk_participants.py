"""Native participant flags, freshness, call boundaries and credential minimization."""
import copy
from datetime import datetime,timezone
from email.utils import format_datetime
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock,patch

import identity
import nextcloud_objects as nc
import talk_api as talk


class ParticipantTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now = int(datetime(2026,11,2,12,tzinfo=timezone.utc).timestamp())
        self.room = {'id':9,'token':'room123','has_call':True,'call_start':self.now-600}
        self.current = {'server':'https://cloud.test','uid':'alice','room':self.room}
        self.rows = [self.person('bob')]
        self.headers = {'Date':format_datetime(datetime.fromtimestamp(self.now,timezone.utc),usegmt=True)}
        self.raw = None
        self.patch(talk.time,'time',lambda:self.now)
        self.rooms = self.patch(talk,'room_snapshot',AsyncMock(side_effect=lambda *args:copy.deepcopy(self.current)))
        self.validate = self.patch(identity,'validate_current',AsyncMock(return_value=SimpleNamespace(base='https://cloud.test',uid='alice')))
        self.request = self.patch(nc,'_request',AsyncMock(side_effect=self.response))

    def patch(self,module,name,value):
        patcher = patch.object(module,name,value)
        patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def person(self,uid,**changes):
        return {'actorType':'users','actorId':uid,'displayName':'Секретное имя не сохраняется',
                'inCall':3,'lastPing':self.now-2,'sessionIds':['fixture_SESSION_'+'Z'*(512-16)],**changes}

    async def response(self,*args,**kwargs):
        payload = self.raw if self.raw is not None else json.dumps({'ocs':{'meta':{'status':'ok','statuscode':200},'data':self.rows}}).encode()
        return 200,payload,self.headers

    async def read(self):
        return await talk.participant_snapshot('room123',9,self.now-600)

    async def test_only_native_uid_live_session_and_in_call_bit_confirm_presence(self):
        self.rows += [self.person('local',sessionIds=['fixture_SESSION_'+'Z'*(255-16)]),
            self.person('invited',inCall=0),self.person('audio_only_bit',inCall=2),
            self.person('guest',actorType='guests'),self.person('federated',remoteServer='https://other.test'),
            self.person('stale',lastPing=self.now-61),self.person('future',lastPing=self.now+6),
            self.person('no_session',sessionIds=[]),self.person('bad_session',sessionIds=['0'])]
        result = await self.read()
        self.assertEqual(result['people'],[{'uid':uid,'in_call':3,'last_ping':self.now-2}
                                           for uid in ('bob','local')])
        self.assertNotIn('fixture_SESSION_',repr(result))
        self.assertNotIn('Секретное имя',repr(result))
        self.assertEqual(self.rooms.await_count,2)
        self.assertEqual(self.request.call_args.args,('GET',talk.ROOM_API+'/room/room123/participants?includeStatus=false'))
        self.assertTrue(self.request.call_args.kwargs['include_headers'])
        self.assertEqual(self.request.call_args.kwargs['response_limit'],2*1024*1024)

    async def test_unknown_flags_boolean_timestamps_and_duplicate_uid_are_not_confirmed(self):
        self.rows += [self.person('bob'),self.person('unknown',inCall=17),
                      self.person('boolean',lastPing=True),self.person('uid\ncontrol')]
        result = await self.read()
        self.assertEqual(result['people'],[])
        self.assertTrue(result['incomplete'])

    async def test_new_or_ended_call_before_read_never_fetches_participants(self):
        for changes in ({'call_start':self.now-1},{'has_call':False},{'id':10}):
            self.current['room'] = {**self.room,**changes}
            with self.subTest(changes=changes),self.assertRaises(talk.TalkCallEnded):await self.read()
        self.request.assert_not_awaited()

    async def test_call_change_during_read_discards_all_evidence(self):
        self.rooms.side_effect = [copy.deepcopy(self.current),{**self.current,'room':{**self.room,'call_start':self.now}}]
        with self.assertRaises(talk.TalkCallEnded):await self.read()

    async def test_account_change_or_revocation_discards_all_evidence(self):
        self.validate.return_value = SimpleNamespace(base='https://cloud.test',uid='other')
        with self.assertRaises(talk.TalkError):await self.read()
        self.validate.side_effect = identity.IdentityError('synthetic revoked')
        with self.assertRaises(identity.IdentityError):await self.read()

    async def test_missing_server_date_or_inconsistent_clock_does_not_use_local_fallback(self):
        for headers in ({},{'Date':'invalid'},{'Date':format_datetime(datetime.fromtimestamp(self.now-6,timezone.utc),usegmt=True)}):
            self.headers = headers
            with self.subTest(headers=headers),self.assertRaises(talk.TalkError):await self.read()

    async def test_malformed_or_failed_ocs_response_is_not_an_empty_success(self):
        for raw in (b'[]',b'{',b'{"ocs":{"meta":{"status":"failure","statuscode":200},"data":[]}}'):
            self.raw = raw
            with self.subTest(raw=raw),self.assertRaises(talk.TalkError):await self.read()
