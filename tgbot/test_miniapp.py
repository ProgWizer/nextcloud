"""Exercise signed Telegram requests, owner isolation and durable cabinet actions."""

import asyncio
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import quote, urlencode

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup
from aiohttp.test_utils import TestClient, TestServer

import identity
import identity_ui
import intake
import local_protocol
import material_check_ui
import material_checks
import material_ui
import media_jobs
import miniapp
import miniapp_uploads
import nextcloud_objects
import project_reports
import report_ui
import review_ui
import telemost_jobs
from telegram_receipts import DurableDispatcher
from telemost_bridge import write_json
import workflow_store as store


TOKEN = "123:synthetic-cabinet-token"
OWNER, PEER, UNLINKED = 101, 102, 103


def signed_data(user, timestamp=None):
    fields = {"auth_date": str(int(time.time()) if timestamp is None else timestamp),
              "user": json.dumps({"id": user, "first_name": "Тест"})}
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    key = hmac.digest(b"WebAppData", TOKEN.encode(), "sha256")
    fields["hash"] = hmac.new(key, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


class CabinetTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.spool = root / "telemost"
        self.spool.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "REVIEW_DB_PATH": str(root / "reviews.sqlite3"), "MEETING_TIMEZONE": "Europe/Moscow",
            "TELEMOST_SPOOL": str(self.spool), "MAX_MEDIA_BYTES": "1024",
            "ALLOWED_TELEGRAM_USER_IDS": f"{OWNER},{PEER},{UNLINKED}",
        }))
        store.initialize()
        miniapp_uploads.prune()
        telemost_jobs.initialize()
        write_json(self.spool / "worker-status.json", {"capacity": 2, "updated_at": time.time()})

        async def current():
            user = identity.actor_id()
            if user == UNLINKED:
                raise identity.IdentityError("fixture without access")
            return identity.Credentials("https://nextcloud.example", str(user), str(user), "fixture")

        self.enterContext(patch.object(identity, "validate_current", side_effect=current))
        self.enterContext(patch.object(identity, "binding", side_effect=lambda user: {
            "server": "https://nextcloud.example", "uid": str(user), "revision": 1} if user != UNLINKED else None))
        allowed = lambda: {OWNER, PEER, UNLINKED}
        self.dispatcher = DurableDispatcher(allowed)
        self.enterContext(patch.object(material_ui, "authorized", side_effect=lambda user: user in allowed()))
        app = miniapp.create_app(TOKEN, allowed, "fixture_bot", {".mp3"}, True, self.dispatcher)
        self.client = TestClient(TestServer(app))
        self.addAsyncCleanup(self.client.close)
        await self.client.start_server()

    async def request(self, route, *, user=OWNER, method="GET", auth=None, headers=None, **kwargs):
        supplied = {"Authorization": "tma " + (signed_data(user) if auth is None else auth)}
        supplied.update(headers or {})
        return await self.client.request(method, "/miniapp/api/" + route, headers=supplied, **kwargs)

    async def test_tampered_expired_duplicate_and_unlinked_sessions_fail_closed(self):
        for bad in ("", signed_data(OWNER).replace("101", "102", 1),
                    signed_data(OWNER, 10), signed_data(OWNER) + "&user=%7B%22id%22%3A102%7D"):
            response = await self.request("archive", auth=bad)
            self.assertEqual(response.status, 401)
        self.assertEqual((await self.request("session", user=1000)).status, 403)
        response = await self.request("session", user=UNLINKED)
        self.assertFalse((await response.json())["linked"])
        self.assertEqual((await self.request("archive", user=UNLINKED)).status, 403)

    async def test_private_archive_dates_search_pages_and_checked_text(self):
        earlier = int(datetime(2026, 11, 8, 6, 35, tzinfo=timezone.utc).timestamp())
        later = int(datetime(2026, 11, 8, 11, 10, tzinfo=timezone.utc).timestamp())
        with patch("workflow_store.time.time", return_value=earlier):
            morning = store.create_material(OWNER, "План поставок", "meeting")
            store.create_material(PEER, "Чужая встреча", "meeting")
        with patch("workflow_store.time.time", return_value=later):
            afternoon = store.create_material(OWNER, "План поставок", "meeting")
            store.create_material(OWNER, "План поставок: поручение", "text_card")
        store.update_material(morning, OWNER, status="passed", raw_text="fixture original",
                              checked_text="## Текст с таймкодами\nПроверенная запись")
        store.update_material(afternoon, OWNER, status="review", raw_text="hidden fixture", checked_text="not released")
        response = await self.request("archive", params={"q": "ПОСТАВОК", "from": "2026-11-08", "to": "2026-11-08"})
        result = await response.json()
        self.assertEqual([(row["id"], row["time"]) for row in result["items"]], [(afternoon, "14:10"), (morning, "09:35")])
        self.assertEqual((await self.request("record/" + morning, user=PEER)).status, 404)
        response = await self.request("record/" + morning)
        data = await response.json()
        self.assertEqual(data["text"], "Проверенная запись")
        self.assertNotIn("fixture original", json.dumps(data))
        response = await self.request("record/" + afternoon)
        self.assertEqual((await response.json())["text"], "")
        for _ in range(25):
            store.create_material(OWNER, "Старая запись", "meeting")
        first = await (await self.request("archive")).json()
        second = await (await self.request("archive", params={"cursor": first["next"]})).json()
        self.assertEqual(len({row["id"] for row in first["items"] + second["items"]}), 27)

    async def test_meeting_report_is_personal_and_uses_inclusive_local_dates(self):
        def create_at(user, title, hour):
            stamp = datetime(2026, 11, 7, hour, 0, tzinfo=timezone.utc).timestamp()
            with patch("workflow_store.time.time", return_value=stamp):
                return store.create_material(user, title, "meeting")

        before = create_at(OWNER, "До полуночи", 20)
        ready = create_at(OWNER, "=Встреча", 21)
        pending = create_at(OWNER, "В обработке", 22)
        create_at(PEER, "Чужой материал", 22)
        store.update_material(ready, OWNER, status="passed", raw_text="private raw text", checked_text="checked fixture")
        store.update_material(ready, OWNER, protocol_text="private protocol")
        store.update_material(pending, OWNER, status="transcribing")
        params = {"from": "2026-11-08", "to": "2026-11-08"}
        response = await self.request("meeting-report", params=params)
        self.assertEqual(response.status, 200)
        report = await response.json()
        self.assertEqual([(row["id"], row["time"], row["state"], row["has_protocol"]) for row in report["items"]],
                         [(pending, "01:00", "active", False), (ready, "00:00", "ready", True)])
        self.assertNotIn("private", json.dumps(report))
        self.assertNotIn(before, json.dumps(report))
        self.assertEqual((await self.request("meeting-report", params={"from": "2026-11-09", "to": "2026-11-08"})).status, 400)
        self.assertEqual((await self.request("meeting-report", params={"from": "2026-01-01", "to": "2026-11-08"})).status, 400)
        self.assertEqual((await self.request("meeting-report", auth="", params=params)).status, 401)

    async def test_local_protocol_queue_deduplicates_and_saves_only_checked_text(self):
        ident = store.create_material(OWNER, "Встреча", "meeting")
        store.update_material(ident, OWNER, status="passed", raw_text="Исходный текст",
                              checked_text="Проверенная копия", policy_hash="fixture")
        path = "record/" + ident
        result = await (await self.request(path)).json()
        self.assertEqual(result["protocol_state"], "available")
        self.assertEqual((await self.request(path + "/protocol", user=PEER, method="POST")).status, 404)
        self.assertEqual((await self.request(path + "/protocol", auth="", method="POST")).status, 401)
        for _ in range(2):
            self.assertEqual((await self.request(path + "/protocol", method="POST")).status, 202)
        self.assertEqual((await (await self.request(path)).json())["protocol_state"], "queued")
        with patch.object(local_protocol, "generate", new=AsyncMock(return_value="Готовый протокол")) as generate:
            self.assertTrue(await local_protocol.process_next(lambda: {OWNER}, AsyncMock()))
            self.assertFalse(await local_protocol.process_next(lambda: {OWNER}, AsyncMock()))
        generate.assert_awaited_once_with("Проверенная копия")
        result = await (await self.request(path)).json()
        self.assertEqual(result["protocol"], "Готовый протокол")
        self.assertEqual((await self.request(path + "/protocol", method="POST")).status, 200)
        store.update_material(ident, OWNER, status="review")
        self.assertEqual((await self.request(path + "/protocol", method="POST")).status, 409)
        self.assertEqual((await (await self.request(path)).json())["protocol"], "")

    async def test_local_protocol_recovers_queued_and_unlocks_interrupted_run(self):
        ident = store.create_material(OWNER, "Встреча", "meeting")
        store.update_material(ident, OWNER, status="passed", checked_text="Проверенная копия", policy_hash="fixture")
        local_protocol.enqueue(OWNER, ident)
        store.recover_interrupted_materials()
        self.assertEqual(local_protocol.state(store.get_material(ident, OWNER)), "queued")
        interrupted = local_protocol.claim()
        store.recover_interrupted_materials()
        self.assertEqual(local_protocol.state(store.get_material(ident, OWNER)), "failed")
        local_protocol.enqueue(OWNER, ident)
        local_protocol.complete(interrupted, "Устаревший результат")
        self.assertEqual(local_protocol.state(store.get_material(ident, OWNER)), "queued")

    async def test_edit_protocol_is_private_versioned_and_persists_only_the_protocol(self):
        ident = store.create_material(OWNER, "Встреча", "meeting")
        store.update_material(ident, OWNER, status="passed", raw_text="Исходник",
                              checked_text="Расшифровка", policy_hash="fixture")
        store.update_material(ident, OWNER, protocol_text="Первая версия")
        record = "record/" + ident
        version = (await (await self.request(record)).json())["protocol_version"]
        edit = {"text": "  Правка 📝\nРешение: продолжить.\n", "version": version}
        for options, status in (({"user": PEER}, 404), ({"auth": ""}, 401), ({"user": UNLINKED}, 403)):
            self.assertEqual((await self.request(record + "/protocol", method="PUT", json=edit, **options)).status, status)
        for invalid, status in ((" \n", 400), ("\0", 400), ("\ud800", 400), ("а" * 100_001, 413)):
            response = await self.request(record + "/protocol", method="PUT", json={**edit, "text": invalid})
            self.assertEqual(response.status, status)
        response = await self.request(record + "/protocol", method="PUT", json=edit)
        self.assertEqual(response.status, 200)
        saved = await response.json()
        self.assertNotEqual(saved["version"], version)
        self.assertEqual((await self.request(record + "/protocol", method="PUT", json=edit)).status, 200)
        stale = await self.request(record + "/protocol", method="PUT", json={**edit, "text": "Устаревшая правка"})
        self.assertEqual(stale.status, 409)
        reopened = await (await self.request(record)).json()
        self.assertEqual((reopened["protocol"], reopened["protocol_version"]), (edit["text"], saved["version"]))
        item = store.get_material(ident, OWNER)
        self.assertEqual((item["raw_text"], item["checked_text"], item["policy_hash"]), ("Исходник", "Расшифровка", "fixture"))
        store.update_material(ident, OWNER, status="review")
        response = await self.request(record + "/protocol", method="PUT", json=edit)
        self.assertEqual(response.status, 409)

    async def test_office_buttons_are_private_and_export_uses_the_view_that_created_them(self):
        seen = []

        @self.dispatcher.message(Command("report"))
        async def report(message):
            seen.append(message.from_user.id)
            await message.answer("Личный отчёт", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Скачать", callback_data="rep:export:xlsx"),
                InlineKeyboardButton(text="Дальше", callback_data="rep:list:1"),
                InlineKeyboardButton(text="Внешний сайт", url="https://untrusted.example/"),
                InlineKeyboardButton(text="Произвольная команда", callback_data="gpt:other"),
            ]]))

        @self.dispatcher.callback_query(F.data == "rep:list:1")
        async def page(query):
            await query.answer()
            await query.message.edit_text("Следующая страница")

        async def export(message, value, extension):
            self.assertEqual((value, extension), ({"first": "original"}, "xlsx"))
            await message.answer_document(BufferedInputFile(b"fixture XLSX", filename="Отчёт.xlsx"))

        with patch.object(project_reports, "view", return_value={"first": "original"}) as filters, \
                patch.object(report_ui, "export", side_effect=export):
            query = {"tool": "report", "args": ""}
            response = await self.request("office", method="POST", json=query)
            self.assertEqual(response.status, 200)
            view = await response.json()
            self.assertEqual(seen, [OWNER])
            buttons = view["messages"][0]["buttons"][0]
            self.assertEqual([button["label"] for button in buttons], ["Скачать", "Дальше"])
            download, next_page = ({"key": button["key"]} for button in buttons)
            self.assertEqual((await self.request("office", method="POST", json=download, user=PEER)).status, 409)
            self.assertEqual((await self.request("office", method="POST", json={"key": "rep:list:1"})).status, 409)
            filters.return_value = {"first": "changed"}
            result = await self.request("office", method="POST", json=download)
            self.assertEqual(result.status, 200)
            self.assertEqual(await result.read(), b"fixture XLSX")
            self.assertEqual(result.headers["X-Cabinet-Filename"], quote("Отчёт.xlsx"))
            result = await self.request("office", method="POST", json=next_page)
            self.assertEqual((await result.json())["messages"][0]["text"], "Следующая страница")
            self.assertEqual((await self.request("office", method="POST", json=next_page)).status, 409)
            result = await (await self.request("office", method="POST", json=query)).json()
            self.dispatcher.owner_revisions[OWNER] = 1
            key = result["messages"][0]["buttons"][0][0]["key"]
            self.assertEqual((await self.request("office", method="POST", json={"key": key})).status, 409)

    async def test_office_text_drafts_retry_without_taking_over_chat_input(self):
        router = Router()
        backend = SimpleNamespace(reprocess_command=AsyncMock(), is_allowed=lambda message: True,
                                  transcribe=AsyncMock(), create_meeting_draft=AsyncMock())
        with patch.object(material_ui, "reprocess_handler", create=True):
            intake.register(router, backend)
            self.dispatcher.include_router(router)
            store.set_input_mode(OWNER, "meeting")
            chat_draft = store.save_draft(OWNER, "Чат", "Проверить задачу",
                                          intake.draft_from_text("Проверить задачу"), source_kind="text")
            chat_item = store.list_items(chat_draft, OWNER)[0]["id"]
            store.set_edit_request(OWNER, chat_item, "title")
            for command, text in (("task", "Проверить график поставок"),
                                  ("event", "Поставки; начало: завтра в 14:00; длительность: 45 минут")):
                request = {"tool": command, "args": text, "submission": "a" * 32}
                for _ in range(2):
                    response = await self.request("office", method="POST", json=request)
                    self.assertEqual(response.status, 200)
                    self.assertTrue((await response.json())["messages"])
                saved = store.text_by_receipt(OWNER, f"cabinet:{command}:" + "a" * 32)
                self.assertEqual(saved["raw_text"], text)
                self.assertTrue(saved["draft_id"])
            self.assertEqual(len(store.recent_drafts(OWNER)), 3)
            self.assertEqual(store.get_input_mode(OWNER), "meeting")
            self.assertEqual(store.get_edit_request(OWNER)["item_id"], chat_item)

    async def test_unlinked_account_workflow_is_private_and_does_not_schedule_a_chat_message(self):
        router = Router()
        router.message.register(identity_ui.account_command, Command("account"))
        router.callback_query.register(identity_ui.callback, F.data.startswith("a:"))
        self.dispatcher.include_router(router)
        request = {"tool": "account", "args": ""}
        with patch.object(identity, "server_url", return_value="https://nextcloud.example"), \
                patch.object(identity, "start_flow", new=AsyncMock(return_value={
                    "id": "fixture", "login_url": "https://nextcloud.example/index.php/login/v2/flow"})) as start:
            self.assertEqual((await self.request("account", method="POST", json=request, auth="")).status, 401)
            page = await self.request("account", method="POST", json=request, user=UNLINKED)
            buttons = (await page.json())["messages"][0]["buttons"]
            key = buttons[0][0]["key"]
            self.assertEqual((await self.request("account", method="POST", json={"key": key}, user=PEER)).status, 409)
            page = await self.request("account", method="POST", json={"key": key}, user=UNLINKED)
            result = (await page.json())["messages"][-1]["buttons"]
            self.assertEqual(result[0][0]["url"], "https://nextcloud.example/index.php/login/v2/flow")
            start.assert_awaited_once_with(UNLINKED, 0)

    async def test_cabinet_draft_field_preview_is_private_and_rejects_stale_save(self):
        router = Router()
        for prefix, handler in (("r:field:", review_ui.field_callback), ("r:save:", review_ui.save_edit_callback)):
            router.callback_query.register(handler, F.data.startswith(prefix))
        self.dispatcher.include_router(router)
        draft = store.save_draft(OWNER, "Поставки", "Уточнить срок", intake.draft_from_text("Уточнить срок"),
                                 source_kind="text")
        item = store.list_items(draft, OWNER)[0]["id"]
        store.set_edit_request(OWNER, item, "description")

        @router.message(Command("drafts"))
        async def drafts(message):
            await message.answer("Черновик", reply_markup=material_ui.markup([[
                material_ui.button("Название", f"r:field:{item}:title")]]))

        async def request(data, user=OWNER):
            return await self.request("office", user=user, method="POST", json=data)

        async def preview(title):
            listing = await (await request({"tool": "drafts", "args": ""})).json()
            key = listing["messages"][0]["buttons"][0][0]["key"]
            form = await (await request({"key": key})).json()
            text = {"key": form["input_key"], "text": title}
            self.assertEqual((await request(text, PEER)).status, 409)
            page = await (await request(text)).json()
            self.assertIsNone(page["input_key"])
            return {"key": page["messages"][-1]["buttons"][0][0]["key"]}

        stale = await preview("Уточнение")
        store.change_payload(item, OWNER, {"title": "Версия из чата"})
        result = await (await request(stale)).json()
        self.assertIn("Предпросмотр устарел", result["messages"][0]["text"])
        self.assertEqual(store.get_item(item, OWNER)["payload"]["title"], "Версия из чата")
        saved = await preview("Новая версия")
        self.assertEqual((await request(saved)).status, 200)
        self.assertEqual((await request(saved)).status, 409)
        self.assertEqual(store.get_item(item, OWNER)["payload"]["title"], "Новая версия")
        self.assertEqual(store.get_edit_request(OWNER)["field"], "description")

    async def test_originals_download_from_private_storage_with_owner_scope(self):
        ident = store.create_material(OWNER, "Встреча", "meeting")
        store.update_material(ident, OWNER, raw_text="Исходный текст", recording_name="Встреча.ogg")
        record = "record/" + ident
        detail = await (await self.request(record)).json()
        self.assertTrue(detail["original_text"] and detail["original_recording"])
        self.assertNotIn("Исходный текст", json.dumps(detail, ensure_ascii=False))
        for kind in ("recording", "text"):
            self.assertEqual((await self.request(f"{record}/files/{kind}", user=PEER)).status, 404)
            self.assertEqual((await self.request(f"{record}/files/{kind}", auth="")).status, 401)
        result = await self.request(record + "/files/text")
        self.assertEqual(await result.text(encoding="utf-8"), "Исходный текст")
        self.assertEqual(result.headers["Cache-Control"], "no-store")

        async def download(name, destination):
            self.assertEqual(name, "Встреча.ogg")
            destination.write_bytes(b"private fixture")

        with patch.object(nextcloud_objects, "download_recording", side_effect=download):
            response = await self.request(record + "/files/recording")
            self.assertEqual(await response.read(), b"private fixture")
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.headers["X-Cabinet-Filename"], quote("Встреча.ogg"))

    async def test_checked_copy_can_be_edited_and_queued_without_chat(self):
        router = Router()
        wake = asyncio.Event()
        material_check_ui.register(router, SimpleNamespace(wake=wake))
        self.dispatcher.include_router(router)
        ident = store.create_material(OWNER, "Встреча", "meeting")
        store.update_material(ident, OWNER, status="review", raw_text="Исходный текст", checked_text="Очищенный текст")
        self.assertTrue(material_checks.begin_input(ident, OWNER))

        @router.message(Command("materials"))
        async def material(message):
            await message.answer("Встреча", reply_markup=material_ui.markup([[
                material_ui.button("Исправить текст", f"v:edit:{ident}")]]))

        async def office(data):
            result = await self.request("office", method="POST", json=data)
            self.assertEqual(result.status, 200)
            return await result.json()

        listing = await office({"tool": "materials", "args": ""})
        form = await office({"key": listing["messages"][0]["buttons"][0][0]["key"]})
        preview = await office({"key": form["input_key"], "text": "Исправленная копия"})
        self.assertIsNone(preview["input_key"])
        confirm = preview["messages"][-1]["buttons"][0][0]["key"]
        await office({"key": confirm})
        self.assertTrue(wake.is_set())
        job = material_checks.claim_next({OWNER})
        self.assertEqual((job["chat_id"], job["candidate"]), (0, "Исправленная копия"))
        self.assertIsNotNone(material_checks.input_request(OWNER))
        self.assertEqual(store.get_material(ident, OWNER)["raw_text"], "Исходный текст")

    async def test_upload_is_durable_and_repeated_request_enqueues_once(self):
        headers = {"Idempotency-Key": "a" * 32, "X-Recording-Name": quote("Поставки.mp3")}
        store.set_input_mode(OWNER, "card")
        uploaded = await self.request("upload", method="POST", headers=headers, data=b"fixture")
        self.assertEqual(uploaded.status, 201)
        ident = (await uploaded.json())["material"]
        duplicate = await self.request("upload", method="POST", headers=headers, data=b"fixture")
        self.assertEqual((await duplicate.json())["material"], ident)
        self.assertEqual(store.get_input_mode(OWNER), "card")
        job = media_jobs.get(ident, OWNER)
        self.assertEqual(job["chat_id"], 0)
        conflict = await self.request("upload", method="POST", headers={**headers, "X-Recording-Kind": "voice_card"},
                                      data=b"fixture")
        self.assertEqual(conflict.status, 409)
        voice = await self.request("upload", method="POST",
                                   headers={**headers, "Idempotency-Key": "c" * 32, "X-Recording-Kind": "voice_card"},
                                   data=b"fixture")
        voice_id = (await voice.json())["material"]
        self.assertEqual(store.get_material(voice_id, OWNER)["kind"], "voice_card")
        target = self.spool / "copy"
        miniapp_uploads.copy(job, target)
        self.assertEqual(target.read_bytes(), b"fixture")
        voice_job = media_jobs.get(voice_id, OWNER)
        self.assertCountEqual(list(miniapp_uploads.root().iterdir()),
                              [miniapp_uploads.source(job), miniapp_uploads.source(voice_job)])
        result = await (await self.request("active")).json()
        self.assertEqual(result["processing"][0]["id"], ident)
        self.assertEqual(result["processing"][0]["date_label"], "Загружено")
        too_big = await self.request("upload", method="POST", headers=headers, data=b"x" * 1025)
        self.assertEqual(too_big.status, 413)

    async def test_start_stop_and_retry_use_existing_recording_jobs(self):
        command = {"url": "https://telemost.yandex.ru/j/123456789?from=test", "key": "b" * 32}
        first = await self.request("start", method="POST", json=command)
        result = await first.json()
        second = await self.request("start", method="POST", json=command)
        self.assertEqual(await second.json(), result)
        run = self.spool / result["id"]
        self.assertTrue((run / "request.json").is_file())
        denied = await self.request("stop/" + result["id"], user=PEER, method="POST")
        self.assertEqual(denied.status, 404)
        self.assertFalse((run / "stop.json").exists())
        stopped = await self.request("stop/" + result["id"], method="POST")
        self.assertTrue((await stopped.json())["stopping"])
        self.assertTrue((run / "stop.json").is_file())
        active = await (await self.request("active")).json()
        self.assertFalse(active["items"][0]["can_stop"])
        self.assertEqual(active["processing"], [])

    async def test_entry_point_assets_and_chat_fallback(self):
        for path in ("", "app.css", "app.js"):
            response = await self.client.get("/miniapp/" + path)
            self.assertEqual(response.status, 200)
            self.assertTrue(await response.read())
        self.assertEqual((await self.client.get("/miniapp/../miniapp.py")).status, 404)
        with patch.dict(os.environ, {"MINIAPP_PUBLIC_URL": "https://cabinet.example/miniapp/"}):
            keyboard = material_ui.cabinet_keyboard("abcdefgh1234")
            self.assertTrue(keyboard.inline_keyboard[0][0].web_app.url.endswith("?material=abcdefgh1234"))
        with patch.dict(os.environ, {"MINIAPP_PUBLIC_URL": "http://cabinet.example/miniapp/"}):
            with self.assertRaises(ValueError):
                material_ui.cabinet_url()
