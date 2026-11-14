"""Personal authorization boundaries; all accounts and transports are synthetic."""
import asyncio
import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Chat, Message, Update, User

import identity as auth
from identity_ui import IdentityMiddleware
import identity_ui
import nextcloud_objects as nc
from test_phone_flow import SyntheticSession
import workflow_store as store


def account(uid, **fields):
    return {"ocs": {"meta": {"statuscode": 200}, "data": {
        "id": uid, "displayname": "Одинаковое имя", "enabled": True, **fields}}}


class IdentityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.enterContext(patch.dict(os.environ, {
            "REVIEW_DB_PATH": str(self.root / "state.sqlite"),
            "IDENTITY_KEY_FILE": str(self.root / "vault.key"),
            "NEXTCLOUD_PUBLIC_URL": "https://cloud.example",
            "NEXTCLOUD_BASE_URL": "http://service.internal",
            "NEXTCLOUD_USER": "meeting_bot", "NEXTCLOUD_PASSWORD": "synthetic-service-secret",
            "NEXTCLOUD_SERVICE_UID": "",
            "ALLOWED_TELEGRAM_USER_IDS": "101,202",
        }, clear=True))
        store.initialize()
        auth.initialize_key()

    async def preview(self, user=101, uid="person-a", login="email-alias@example", password="synthetic-app-key"):
        with patch.object(auth, "request_json", new=AsyncMock(side_effect=[
            {"poll": {"endpoint": "https://cloud.example/login/v2/poll", "token": "synthetic-poll-token"},
             "login": "https://cloud.example/login/v2/flow/synthetic"},
            {"server": "https://cloud.example", "loginName": login, "appPassword": password},
            account(uid),
        ])):
            started = await auth.start_flow(user, user)
            job = auth.claim_pending()
            self.assertEqual(job["id"], started["id"])
            self.assertTrue(await auth.poll_once(job))
            self.assertTrue(await auth.verify_flow(auth.flow(job["id"], user)))
        return auth.flow(job["id"], user)

    async def connect(self, user=101, uid="person-a", **kwargs):
        job = await self.preview(user, uid, **kwargs)
        with patch.object(auth, "request_json", new=AsyncMock(return_value=account(uid))):
            await auth.confirm_flow(job["id"], user)
        return job

    async def test_verified_alias_is_distinct_from_uid_and_never_uses_service_credentials(self):
        await self.connect()
        self.assertEqual(auth.binding(101)["uid"], "person-a")
        self.assertNotIn("secret", auth.binding(101))
        with self.assertRaises(auth.IdentityError):
            auth.credentials()
        with auth.acting_as(101):
            current = auth.credentials()
            self.assertEqual((current.base, current.login, current.uid),
                             ("https://cloud.example", "email-alias@example", "person-a"))
            self.assertNotIn(current.password, repr(current))
        with auth.acting_as(202), self.assertRaises(auth.IdentityError):
            auth.credentials()
        with auth.service_scope():
            self.assertEqual(auth.credentials().uid, "meeting_bot")
        self.assertIsNone(auth.actor_id())

    async def test_service_uid_can_differ_from_basic_auth_login(self):
        with patch.dict(os.environ, {"NEXTCLOUD_SERVICE_UID": "meeting-bot-canonical"}), auth.service_scope():
            credential = auth.credentials()
        self.assertEqual((credential.uid, credential.login), ("meeting-bot-canonical", "meeting_bot"))

    async def test_vault_does_not_store_plain_secrets_and_ciphertext_cannot_move_between_people(self):
        await self.connect()
        with store._connect() as db:
            row = db.execute("SELECT secret FROM identities WHERE telegram_id=101").fetchone()
            dump = "\n".join(db.iterdump())
        self.assertNotIn("synthetic-app-key", dump)
        self.assertNotIn("synthetic-poll-token", dump)
        self.assertNotIn("email-alias@example", dump)
        with self.assertRaises(auth.IdentityError):
            auth.unseal(202, "binding", row["secret"])
        with self.assertRaises(auth.IdentityError):
            auth.unseal(101, "another-purpose", row["secret"])

    async def test_forwarded_confirmation_and_replay_do_not_bind(self):
        job = await self.preview()
        with patch.object(auth, "request_json", new=AsyncMock(return_value=account("person-a"))) as request:
            with self.assertRaises(auth.IdentityError):
                await auth.confirm_flow(job["id"], 202)
            request.assert_not_awaited()
            await auth.confirm_flow(job["id"], 101)
            with self.assertRaises(auth.IdentityError):
                await auth.confirm_flow(job["id"], 101)
            self.assertEqual(request.await_count, 1)
        self.assertIsNone(auth.binding(202))

    async def test_uid_is_unique_and_disconnect_cannot_enable_a_different_owner(self):
        await self.connect()
        job = await self.preview(202, "person-a")
        with patch.object(auth, "request_json", new=AsyncMock(return_value=account("person-a"))):
            with self.assertRaises(auth.IdentityError):
                await auth.confirm_flow(job["id"], 202)
        self.assertIsNone(auth.binding(202))
        self.assertTrue(auth.disconnect(101, auth.binding(101)["revision"]))
        self.assertFalse(auth.disconnect(101, 1))
        with auth.acting_as(101), self.assertRaises(auth.IdentityError):
            auth.credentials()
        changed = await self.preview(101, "person-b")
        with patch.object(auth, "request_json", new=AsyncMock(return_value=account("person-b"))):
            with self.assertRaises(auth.IdentityError):
                await auth.confirm_flow(changed["id"], 101)
        self.assertEqual(auth.binding(101)["uid"], "person-a")
        await self.connect(101, "person-a", password="synthetic-new-key")
        with auth.acting_as(101):
            self.assertEqual(auth.credentials().password, "synthetic-new-key")

    async def test_technical_disabled_and_changed_accounts_are_rejected(self):
        credential = auth.Credentials("https://cloud.example", "person-a", "alias", "synthetic")
        for value in (account("meeting_bot"), account("person-a", enabled=False),
                      {"ocs": {"meta": {"statuscode": 997}, "data": {}}}):
            with patch.object(auth, "request_json", new=AsyncMock(return_value=value)):
                with self.assertRaises(auth.IdentityError):
                    await auth.verify_account(credential)
        await self.connect()
        with auth.acting_as(101), patch.object(auth, "request_json", new=AsyncMock(return_value=account("person-b"))):
            with self.assertRaises(auth.IdentityError):
                await auth.validate_current()

    async def test_unexpected_origin_http_and_server_change_stop_linking(self):
        for url in ("http://cloud.example/login", "https://other.example/login",
                    "https://cloud.example@other.example/login", "https://cloud.example/../login"):
            with self.assertRaises(auth.IdentityError):
                auth.checked_url(url, "https://cloud.example")
        job = await self.preview()
        os.environ["NEXTCLOUD_PUBLIC_URL"] = "https://different.example"
        with patch.object(auth, "request_json", new=AsyncMock()) as request:
            with self.assertRaises(auth.IdentityError):
                await auth.confirm_flow(job["id"], 101)
            request.assert_not_awaited()
        os.environ["NEXTCLOUD_PUBLIC_URL"] = "http://cloud.example"
        with self.assertRaises(auth.IdentityError):
            auth.server_url()

    async def test_poll_is_checkpointed_before_account_verification_and_survives_restart(self):
        with patch.object(auth, "request_json", new=AsyncMock(return_value={
            "poll": {"endpoint": "https://cloud.example/poll", "token": "synthetic-poll-token"},
            "login": "https://cloud.example/login",
        })):
            start = await auth.start_flow(101, 101)
        with patch.object(auth, "request_json", new=AsyncMock(return_value=None)):
            self.assertFalse(await auth.poll_once(auth.claim_pending()))
        self.assertEqual(auth.flow(start["id"], 101)["state"], "pending")
        with store._connect() as db:
            db.execute("UPDATE identity_flows SET next_poll=0")
        with patch.object(auth, "request_json", new=AsyncMock(return_value={
            "server": "https://cloud.example", "loginName": "alias", "appPassword": "synthetic-one-shot",
        })) as poll:
            self.assertTrue(await auth.poll_once(auth.claim_pending()))
            poll.assert_awaited_once()
        auth.recover()
        job = auth.flow(start["id"], 101)
        self.assertEqual(job["state"], "verifying")
        self.assertIsNone(job["poll_secret"])
        with patch.object(auth, "request_json", new=AsyncMock(return_value=account("person-a"))) as request:
            self.assertTrue(await auth.verify_flow(job))
            self.assertEqual(request.await_args.args[0], "GET")
        self.assertIsNone(auth.binding(101))  # A browser grant alone is insufficient.

    async def test_expired_and_uncertain_logins_cannot_replay_one_shot_poll(self):
        job = await self.preview()
        with store._connect() as db:
            db.execute("UPDATE identity_flows SET state='verifying',created_at=?", (int(time.time())-1201,))
        auth.expire_flows()
        self.assertIsNone(auth.flow(job["id"], 101))
        with store._connect() as db:
            saved = db.execute("SELECT * FROM identity_flows").fetchone()
            self.assertEqual(saved["state"], "failed")
            self.assertIsNone(saved["credential_secret"])
            db.execute("UPDATE identity_flows SET state='polling',poll_secret='synthetic'")
        auth.recover()
        self.assertIsNone(auth.claim_pending())

    async def test_key_loss_never_generates_a_replacement_over_saved_credentials(self):
        await self.connect()
        self.assertEqual(auth.verify_vault(), 1)
        original = (self.root / "vault.key").read_bytes()
        (self.root / "vault.key").unlink()
        with self.assertRaises(auth.IdentityError):
            auth.initialize_key()
        self.assertFalse((self.root / "vault.key").exists())
        (self.root / "vault.key").write_bytes(original)
        (self.root / "vault.key").chmod(0o600)
        auth.initialize_key()
        with auth.acting_as(101):
            self.assertEqual(auth.credentials().uid, "person-a")
        from cryptography.fernet import Fernet
        (self.root / "vault.key").write_bytes(Fernet.generate_key())
        with self.assertRaises(auth.IdentityError):
            auth.verify_vault()

    async def test_server_revocation_requires_ocs_success(self):
        with patch.object(auth, "request_json", new=AsyncMock(return_value={"ocs": {"meta": {"statuscode": 997}}})):
            with self.assertRaises(auth.IdentityError):
                await auth.revoke(auth.Credentials("https://cloud.example", "a", "a", "synthetic"))

    async def test_login_transport_reads_split_json_and_rejects_redirect_or_oversize(self):
        status, chunks, captured = 200, [b'{"ok":', b'true}'], []
        class Response:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            @property
            def status(self): return status
            @property
            def content(self): return self
            async def iter_chunked(self, size):
                for chunk in chunks:
                    yield chunk
        class Session:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            def request(self, *args, **kwargs):
                captured.append(kwargs)
                return Response()
        with patch.object(auth.aiohttp, "ClientSession", Session):
            self.assertEqual(await auth.request_json("POST", "https://cloud.example/login"), {"ok": True})
            for status in (302, 401):
                with self.assertRaises(auth.IdentityError):
                    await auth.request_json("POST", "https://cloud.example/login")
            status, chunks = 200, [b"x" * 32000, b"x" * 32001]
            with self.assertRaises(auth.IdentityError):
                await auth.request_json("POST", "https://cloud.example/login")
        self.assertTrue(all(item["allow_redirects"] is False and item["ssl"] is True for item in captured))

    async def test_concurrent_requests_do_not_inherit_another_persons_context(self):
        await self.connect()
        await self.connect(202, "person-b", login="second-alias", password="synthetic-b")
        async def request(user, expected):
            with auth.acting_as(user):
                await asyncio.sleep(0)
                self.assertEqual(auth.credentials().uid, expected)
                await asyncio.sleep(0)
                self.assertEqual(auth.actor_id(), user)
        await asyncio.gather(request(101, "person-a"), request(202, "person-b"))
        self.assertIsNone(auth.actor_id())

    async def test_native_gateway_uses_personal_auth_and_never_retries_as_bot(self):
        await self.connect()
        captured = []
        class Response:
            status = 403
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            async def read(self): return b'private error body'
        class Session:
            def __init__(self, **kwargs): captured.append({"session": kwargs})
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            def request(self, method, url, **kwargs):
                captured.append({"method": method, "url": url, **kwargs})
                return Response()
        with auth.acting_as(101), patch.object(nc.aiohttp, "ClientSession", Session):
            with self.assertRaises(nc.NextcloudError) as raised:
                await nc.list_boards()
        self.assertNotIn("private error body", str(raised.exception))
        self.assertEqual(len(captured), 2)
        self.assertEqual(captured[0]["session"]["auth"].login, "email-alias@example")
        self.assertTrue(captured[1]["url"].startswith("https://cloud.example/"))
        self.assertFalse(captured[1]["allow_redirects"])
        self.assertIs(captured[1]["ssl"], True)

    async def test_dispatcher_denies_cached_materials_after_revocation_and_in_group_chats(self):
        await self.connect()
        await self.connect(202, "person-b", login="second-alias")
        dispatcher, router, calls = Dispatcher(), Router(), []
        dispatcher.update.outer_middleware(IdentityMiddleware())
        @router.message()
        async def read_private(message):
            calls.append(auth.credentials().uid)
            await message.answer("Private result for " + auth.credentials().uid)
        dispatcher.include_router(router)
        session = SyntheticSession()
        bot = Bot("999:synthetic-test-token", session=session)
        async def dispatch(user=101, group=False):
            message = Message(message_id=1, date=datetime.now(timezone.utc),
                              chat=Chat(id=-1 if group else user, type="group" if group else "private"),
                              from_user=User(id=user, is_bot=False, first_name="Same name"), text="Мои материалы")
            await dispatcher.feed_update(bot, Update(update_id=1, message=message))
        async def verify(method, url, *, credentials, **kwargs):
            return account(credentials.uid)
        with patch.object(auth, "request_json", new=AsyncMock(side_effect=verify)):
            await asyncio.gather(dispatch(), dispatch(202))
            self.assertCountEqual(calls, ["person-a", "person-b"])
            await dispatch(group=True)
            self.assertEqual(len(calls), 2)
            auth.disconnect(101, auth.binding(101)["revision"])
            await dispatch()
            self.assertEqual(len(calls), 2)
            self.assertIn("подключите личный Nextcloud", session.calls[-1].text)
            self.assertEqual(session.calls[-1].reply_markup.inline_keyboard[0][0].callback_data, "a:account")
        with patch.object(auth, "request_json", new=AsyncMock(side_effect=auth.IdentityError("HTTP 401"))):
            await dispatch(202)
            self.assertEqual(len(calls), 2)
        self.assertIsNone(auth.actor_id())

    async def test_personal_sources_do_not_grant_access_to_global_owner(self):
        await self.connect()
        os.environ["NEXTCLOUD_OWNER_USER"] = "somebody-else"
        with auth.acting_as(101), patch.object(nc, "_request", new=AsyncMock(return_value=(207, b""))) as request, \
                patch.object(nc, "_json", new=AsyncMock()) as share:
            await nc.ensure_source_access("Записи встреч")
            self.assertIn("/files/person-a/", request.await_args.args[1])
            share.assert_not_awaited()
        with auth.acting_as(101), patch.object(nc, "_request", new=AsyncMock(return_value=(404, b""))), \
                patch.object(nc, "_json", new=AsyncMock()) as share:
            with self.assertRaises(nc.NextcloudError):
                await nc.ensure_source_access("Записи встреч")
            share.assert_not_awaited()

    async def test_account_flow_through_real_routing_requires_final_owner_confirmation(self):
        dispatcher, router = Dispatcher(), Router()
        dispatcher.update.outer_middleware(IdentityMiddleware())
        router.message.register(identity_ui.account_command, Command("account"))
        router.message.register(identity_ui.login_command, Command("login"))
        router.callback_query.register(identity_ui.callback, F.data.startswith("a:"))
        dispatcher.include_router(router)
        session = SyntheticSession()
        bot = Bot("999:synthetic-test-token", session=session)
        count = 0
        async def send(text=None, button=None, user=101):
            nonlocal count
            count += 1
            sender = User(id=user, is_bot=False, first_name="Synthetic")
            message = Message(message_id=count, date=datetime.now(timezone.utc),
                              chat=Chat(id=user, type="private"), from_user=sender, text=text or "Account")
            update = Update(update_id=count, message=message) if text else Update(update_id=count,
                callback_query=CallbackQuery(id=str(count), from_user=sender, chat_instance="synthetic",
                                             message=message, data=button))
            await dispatcher.feed_update(bot, update)
        await send(text="/account")
        self.assertIn("Личный Nextcloud", session.calls[-1].text)
        self.assertIn("Проекты и файлы доступны", session.calls[-1].text)
        self.assertEqual(session.calls[-1].reply_markup.inline_keyboard[0][0].callback_data, "a:request")
        with patch.object(auth, "request_json", new=AsyncMock(side_effect=[
            {"poll": {"endpoint": "https://cloud.example/poll", "token": "synthetic-poll-token"},
             "login": "https://cloud.example/login"},
            {"server": "https://cloud.example", "loginName": "alias", "appPassword": "synthetic-app-key"},
            account("person-a"),
        ])):
            await send(button="a:start")
            self.assertIn("VPN", session.calls[-1].text)
            await send(button="a:ready")
            self.assertEqual(session.calls[-1].reply_markup.inline_keyboard[0][0].url, "https://cloud.example/login")
            self.assertIn("https://cloud.example/login", session.calls[-1].text)
            self.assertTrue(session.calls[-1].link_preview_options.is_disabled)
            pending = auth.claim_pending()
            await auth.poll_once(pending)
            await auth.verify_flow(auth.flow(pending["id"], 101))
        await send(button="a:check:" + pending["id"])
        self.assertIn("person-a", session.calls[-1].text)
        self.assertIsNone(auth.binding(101))
        confirm = session.calls[-1].reply_markup.inline_keyboard[0][0].callback_data
        await send(button=confirm, user=202)
        self.assertIsNone(auth.binding(202))
        with patch.object(auth, "request_json", new=AsyncMock(return_value=account("person-a"))):
            await send(button=confirm)
        self.assertEqual(auth.binding(101)["uid"], "person-a")
        await send(button=confirm)
        self.assertIn("устарело", session.calls[-1].text)

    async def test_failed_notification_preserves_verified_flow_for_manual_check(self):
        job = await self.preview()
        with store._connect() as db:
            db.execute("UPDATE identity_flows SET state='verifying' WHERE id=?", (job["id"],))
        notified = asyncio.Event()
        async def notify(*args, **kwargs):
            notified.set()
            raise RuntimeError("synthetic Telegram outage")
        from types import SimpleNamespace
        with patch.object(auth, "request_json", new=AsyncMock(return_value=account("person-a"))):
            task = asyncio.create_task(identity_ui.serve(SimpleNamespace(send_message=notify), lambda: {101}))
            try:
                await asyncio.wait_for(notified.wait(), 2)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(auth.flow(job["id"], 101)["state"], "preview")


if __name__ == "__main__":
    unittest.main()
