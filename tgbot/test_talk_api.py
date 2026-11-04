"""Talk wire/state contracts; synthetic transport, no call or real credentials."""
import copy
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import nextcloud_objects as nc
import talk_api as talk


class TalkAPITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.credential = SimpleNamespace(base="https://cloud.test", uid="alice")
        self.caps = {"capabilities": {"spreed": {"version": "22.0.0",
                      "features": ["conversation-v4", "recording-v1"],
                      "config": {"call": {"recording": True}}}}}
        self.room = {"token": "abc123", "id": 23, "displayName": "Рабочая встреча", "type": 2,
                     "actorType": "users", "actorId": "alice", "participantType": 2, "readOnly": 0,
                     "hasCall": True, "callStartTime": 1760000000, "callRecording": 0, "recordingConsent": 1}
        self.calls = []
        self.after_state = 4
        self.write_error = None
        self.after_error = False
        self.after_call_start = None
        self.writes = 0

        async def request(method, path, **kwargs):
            self.calls.append((method, path, kwargs))
            self.assertIn("response_limit", kwargs)
            if method == "GET" and "capabilities" in path:
                if self.after_error and self.writes:
                    raise nc.NextcloudError("Synthetic revoked access", status=403)
                return copy.deepcopy(self.caps)
            if method == "GET" and path == talk.ROOM_API+"/room?noStatusUpdate=1":
                return [copy.deepcopy(self.room)]
            if method == "GET":
                result = copy.deepcopy(self.room)
                if self.writes:
                    result["callRecording"] = self.after_state
                    if self.after_call_start:
                        result["callStartTime"] = self.after_call_start
                return result
            self.writes += 1
            if self.write_error:
                raise self.write_error
            return []

        self.transport = patch.object(nc, "_json", side_effect=request)
        self.request = self.transport.start()
        self.addCleanup(self.transport.stop)
        self.validation = patch.object(talk.identity, "validate_current", AsyncMock(return_value=self.credential))
        self.validate = self.validation.start()
        self.addCleanup(self.validation.stop)

    async def snapshot(self):
        return await talk.recording_snapshot("abc123")

    async def test_audio_start_accepts_pending_state_without_claiming_recording_or_file(self):
        current = await self.snapshot()
        result = await talk.start_recording("abc123", "audio", current["version"])
        self.assertEqual(result["phase"], "starting")
        self.assertEqual(result["room"]["call_start"], self.room["callStartTime"])
        self.assertEqual(self.writes, 1)
        write = next(call for call in self.calls if call[0] == "POST")
        self.assertEqual(write[1], talk.RECORDING_API+"/recording/abc123")
        self.assertEqual(write[2]["json_data"], {"status": 2})
        self.assertNotIn("file", result)

    async def test_video_uses_native_mode_and_requires_matching_active_state(self):
        self.after_state = 1
        result = await talk.start_recording("abc123", "video", (await self.snapshot())["version"])
        self.assertEqual(result["phase"], "recording")
        self.assertEqual(next(c for c in self.calls if c[0] == "POST")[2]["json_data"], {"status": 1})

    async def test_stop_is_not_file_delivery_and_does_not_leave_or_end_call(self):
        self.room["callRecording"], self.after_state = 2, 0
        result = await talk.stop_recording("abc123", (await self.snapshot())["version"])
        self.assertEqual(result["phase"], "awaiting_file")
        mutations = [call for call in self.calls if call[0] != "GET"]
        self.assertEqual(len(mutations), 1)
        self.assertEqual(mutations[0][0], "DELETE")
        self.assertEqual(mutations[0][1], talk.RECORDING_API+"/recording/abc123")
        self.assertNotIn("json_data", mutations[0][2])

    async def test_stop_waits_for_delayed_backend_confirmation_with_one_delete(self):
        self.room["callRecording"] = self.after_state = 2

        async def recording_stops(_delay):
            self.after_state = 0

        with patch.object(talk.asyncio, "sleep", side_effect=recording_stops) as wait:
            result = await talk.stop_recording("abc123", (await self.snapshot())["version"])
        self.assertEqual(result["phase"], "awaiting_file")
        wait.assert_awaited_once()
        self.assertEqual(self.writes, 1)

    async def test_backend_failure_is_reported_as_failed_and_not_retried(self):
        self.after_state = 5
        result = await talk.start_recording("abc123", "audio", (await self.snapshot())["version"])
        self.assertEqual(result["phase"], "failed")
        self.assertEqual(self.writes, 1)

    async def test_missing_talk_or_backend_blocks_before_any_mutation(self):
        for change in ("no_talk", "no_api", "no_feature", "not_configured"):
            self.caps = {"capabilities": {"spreed": {"features": ["conversation-v4", "recording-v1"],
                                                    "config": {"call": {"recording": True}}}}}
            if change == "no_talk":
                self.caps["capabilities"].clear()
            elif change == "no_api":
                self.caps["capabilities"]["spreed"]["features"].remove("conversation-v4")
            elif change == "no_feature":
                self.caps["capabilities"]["spreed"]["features"].remove("recording-v1")
            else:
                self.caps["capabilities"]["spreed"]["config"]["call"]["recording"] = False
            with self.subTest(change=change), self.assertRaises(talk.TalkUnavailable):
                await self.snapshot()
        self.assertEqual(self.writes, 0)

    async def test_identity_revocation_is_not_replaced_with_service_credentials(self):
        self.validate.side_effect = ValueError("Synthetic account revoked")
        with self.assertRaises(ValueError):
            await self.snapshot()
        self.request.assert_not_called()

    async def test_room_read_after_call_end_does_not_claim_active_recording(self):
        self.room.update(hasCall=False,callStartTime=0,callRecording=0)
        result = await talk.room_snapshot('abc123')
        self.assertFalse(result['room']['has_call'])
        self.assertEqual(result['room']['call_start'],0)
        self.assertEqual(self.writes,0)

    async def test_room_read_does_not_require_recording_backend_to_be_enabled(self):
        self.caps['capabilities']['spreed']['config']['call']['recording'] = False
        result = await talk.room_snapshot('abc123')
        self.assertFalse(result['capabilities'].recording)
        self.assertEqual(self.writes,0)

    async def test_room_read_rejects_another_native_actor(self):
        self.room['actorId'] = 'someone-else'
        with self.assertRaises(talk.TalkError):await talk.room_snapshot('abc123')
        self.assertEqual(self.writes,0)

    async def test_non_moderator_readonly_guest_federated_and_inactive_are_refused(self):
        original = copy.deepcopy(self.room)
        for changes in ({"participantType": 3}, {"readOnly": 1}, {"actorType": "guests"},
                        {"actorId": "another"}, {"remoteServer": "https://remote.test"},
                        {"hasCall": False}, {"callStartTime": 0}, {"token": "different"}, {"type": 6}):
            self.room = {**original, **changes}
            with self.subTest(changes=changes), self.assertRaises(talk.TalkError):
                await self.snapshot()
        self.assertEqual(self.writes, 0)

    async def test_unknown_or_missing_recording_state_cannot_be_treated_as_no_recording(self):
        for value in (None, True, -1, "0", 200):
            self.room["callRecording"] = value
            with self.subTest(value=value), self.assertRaises(talk.TalkError):
                await self.snapshot()
        self.assertEqual(self.writes, 0)

    async def test_changed_call_rights_or_recording_invalidates_preview(self):
        original = copy.deepcopy(self.room)
        current = await self.snapshot()
        for changes in ({"callStartTime": original["callStartTime"]+60}, {"callRecording": 2},
                        {"recordingConsent": 0}, {"participantType": 3}):
            self.room = {**original, **changes}
            with self.subTest(changes=changes), self.assertRaises(talk.TalkError):
                await talk.start_recording("abc123", "audio", current["version"])
        self.assertEqual(self.writes, 0)

    async def test_account_switch_immediately_before_mutation_is_refused(self):
        current = await self.snapshot()
        self.validate.side_effect = [self.credential, SimpleNamespace(base=self.credential.base, uid="bob")]
        with self.assertRaises(talk.TalkError):
            await talk.start_recording("abc123", "audio", current["version"])
        self.assertEqual(self.writes, 0)

    async def test_timeouts_server_errors_and_mismatched_readback_are_uncertain_without_retry(self):
        current = await self.snapshot()
        for error in (TimeoutError(), nc.NextcloudError("Synthetic error", status=502)):
            self.write_error = error
            self.writes = 0
            with self.subTest(error=type(error).__name__), self.assertRaises(talk.TalkUncertain):
                await talk.start_recording("abc123", "audio", current["version"])
            self.assertEqual(self.writes, 1)
        self.write_error, self.writes, self.after_state = None, 0, 1
        with self.assertRaises(talk.TalkUncertain):
            await talk.start_recording("abc123", "audio", current["version"])
        self.assertEqual(self.writes, 1)

    async def test_rejected_write_and_lost_read_access_do_not_become_success(self):
        current = await self.snapshot()
        self.write_error = nc.NextcloudError("Synthetic denied", status=403)
        with self.assertRaises(talk.TalkError) as caught:
            await talk.start_recording("abc123", "audio", current["version"])
        self.assertNotIsInstance(caught.exception, talk.TalkUncertain)
        self.write_error, self.writes, self.after_error = None, 0, True
        with self.assertRaises(talk.TalkUncertain):
            await talk.start_recording("abc123", "audio", current["version"])
        self.assertEqual(self.writes, 1)

    async def test_new_call_after_write_is_uncertain(self):
        current = await self.snapshot()
        self.after_call_start = self.room["callStartTime"]+100
        with self.assertRaises(talk.TalkUncertain):
            await talk.start_recording("abc123", "audio", current["version"])
        self.assertEqual(self.writes, 1)

    async def test_existing_recording_is_not_restarted_and_empty_recording_not_stopped(self):
        current = await self.snapshot()
        with self.assertRaises(talk.TalkError):
            await talk.stop_recording("abc123", current["version"])
        for state in ACTIVE_STATES:
            self.room["callRecording"] = state
            current = await self.snapshot()
            with self.subTest(state=state), self.assertRaises(talk.TalkError):
                await talk.start_recording("abc123", "audio", current["version"])
        self.assertEqual(self.writes, 0)

    async def test_room_list_does_not_export_chat_messages_or_session_credentials(self):
        self.room.update(lastMessage={"message": "Synthetic private chat"}, sessionId="synthetic-session", attendeePin="0000")
        value = await talk.rooms()
        self.assertNotIn("lastMessage", value["rooms"][0])
        self.assertNotIn("sessionId", value["rooms"][0])
        self.assertNotIn("attendeePin", value["rooms"][0])
        self.assertIn("noStatusUpdate=1", self.calls[-1][1])

    async def test_untrusted_room_token_is_rejected_before_network(self):
        for token in ("../abc", "abc?x=y", "https://other.test/call/x", "", "a"*65):
            with self.subTest(token=token), self.assertRaises(talk.TalkError):
                await talk.recording_snapshot(token)
        self.request.assert_not_called()


ACTIVE_STATES = (1, 2, 3, 4, 5)
