"""Current, permission-scoped Wiki answers, source grounding, and real intake."""
import asyncio
import copy
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import unquote

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Chat, Message, Update, User

import identity
from identity_ui import IdentityMiddleware
import intake
import material_ui
import nextcloud_objects as nc
import telegram_receipts
from test_phone_flow import SyntheticSession
import wiki_answers as answers
import wiki_sources as wiki
import wiki_ui
import workflow_store as store

BASE = "https://cloud.example"
TEXT = ("Статус документа: действующая\n\n# Подключение Zoom\n\n"
        "1. Откройте Zoom и включите локальную запись.\n"
        "2. Пригласите бота по ссылке встречи.\n"
        "3. Дождитесь подтверждения входа.")


def descriptor(title="Подключение Zoom", path=""):
    return {"id": "5/801", "page": {"id": 801, "title": title, "filePath": path, "fileName": "page-801.md"},
            "collective": {"id": 5, "name": "Работа", "canEdit": False}}


class WikiLogicTests(unittest.TestCase):
    def test_document_currency_is_explicit_and_inactive_cannot_be_reactivated_by_order(self):
        entry = descriptor()
        self.assertEqual(wiki.metadata(TEXT, entry)["state"], "active")
        for text in ("Действует до: 2020-01-01\nСтатус документа: действующая",
                     "Статус документа: действующая\nДействует с: 2099-01-01",
                     "Статус документа: проект\nСтатус документа: действующая",
                     "Статус документа: неизвестный статус"):
            self.assertEqual(wiki.metadata(text, entry, today=date(2026, 10, 20))["state"], "inactive")
        self.assertEqual(wiki.metadata(TEXT, descriptor(path="Архив/2025"))["state"], "inactive")
        self.assertEqual(wiki.metadata("Статус: в работе\nЗадачи проекта", entry)["state"], "current")

    def test_exact_quotes_and_known_source_numbers_are_mandatory(self):
        passages = [{"text": "Пригласите бота по ссылке встречи."}]
        value = {"status": "answered", "fragments": [{"source": 0, "quote": passages[0]["text"]}]}
        self.assertEqual(answers.validate_selection(value, passages), value)
        for changed in ({"source": 99, "quote": passages[0]["text"]},
                        {"source": True, "quote": passages[0]["text"]},
                        {"source": 0, "quote": "Введите произвольный пароль и откройте другое приложение."},
                        {"source": 0, "quote": "бот"}):
            with self.assertRaises(ValueError):
                answers.validate_selection({"status": "answered", "fragments": [changed]}, passages)
        with self.assertRaises(ValueError):
            answers.validate_selection({"status": "answered", "fragments": [], "answer": "invented"}, passages)

    def test_zoom_question_does_not_choose_telemost_and_long_headings_are_bounded(self):
        first = {**descriptor(), "title": "Подключение Zoom", "text": TEXT, "hash": "one"}
        second = {**descriptor("Подключение Телемоста"), "id": "5/802",
                  "title": "Подключение Телемоста", "text": "Пригласите бота в Телемост по ссылке.", "hash": "two"}
        found = wiki.retrieve("Как подключить бота к Zoom?", [second, first])
        self.assertTrue(found)
        self.assertTrue(all(item["document"]["id"] == "5/801" for item in found))
        chunks = wiki.passages("# "+"д"*2000+"\n\n"+"а"*4000)
        self.assertTrue(chunks)
        self.assertTrue(all(len(chunk) <= 1100 for chunk in chunks))


class WikiFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        env = patch.dict(os.environ, {"REVIEW_DB_PATH": str(Path(temporary.name)/"state.sqlite3"),
                                      "ALLOWED_TELEGRAM_USER_IDS": "101,202", "NEXTCLOUD_PUBLIC_URL": BASE}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        store.initialize()
        self.collections = {5: {"id": 5, "name": "Работа", "canEdit": False},
                            7: {"id": 7, "name": "Закрытый раздел", "canEdit": False}}
        self.allowed = {101: {5, 7}, 202: {5}}
        self.pages = {5: {801: {"id": 801, "title": "Подключение Zoom", "timestamp": 100, "size": len(TEXT),
                               "filePath": "", "fileName": "page-801.md", "parentId": 800}},
                      7: {901: {"id": 901, "title": "Секретный Zoom", "timestamp": 100, "size": 80,
                               "filePath": "", "fileName": "page-901.md", "parentId": 900}}}
        self.texts = {801: TEXT, 901: "Статус документа: действующая\n\n# Секретный Zoom\n\nЗакрытый шаг: синтетический код АЛЬФА-901."}
        self.requests = []
        for name, replacement in [
            ("_json", AsyncMock(side_effect=self.json_request)),
            ("_request", AsyncMock(side_effect=self.request)),
            ("_configuration", lambda: (BASE, "person-"+str(identity.actor_id()), "synthetic")),
        ]:
            patcher = patch.object(nc, name, new=replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(identity, "validate_current", new=AsyncMock())
        patcher.start()
        self.addCleanup(patcher.stop)

    async def json_request(self, method, path, **kwargs):
        await asyncio.sleep(0)
        self.assertEqual(method, "GET")
        user = identity.actor_id()
        if path.endswith("/collectives"):
            return {"collectives": [copy.deepcopy(self.collections[key]) for key in self.allowed[user]]}
        if path.endswith("user_folder"):
            return {"user_folder": "/.Collectives"}
        collective = int(path.split("/collectives/")[-1].split("/")[0])
        if collective not in self.allowed[user]:
            raise nc.NextcloudError("Denied", status=403)
        return {"pages": copy.deepcopy(list(self.pages[collective].values()))}

    async def request(self, method, path, **kwargs):
        await asyncio.sleep(0)
        self.assertEqual(method, "GET")
        user = identity.actor_id()
        self.requests.append((user, path))
        self.assertTrue(path.startswith(f"/remote.php/dav/files/person-{user}/"))
        decoded = unquote(path)
        page_id = int(decoded.rsplit("page-", 1)[-1].split(".")[0])
        collective = next(key for key, values in self.pages.items() if page_id in values)
        if collective not in self.allowed[user]:
            raise nc.NextcloudError("Denied", status=403)
        return 200, self.texts[page_id].encode(), {"ETag": f'"v{self.pages[collective][page_id]["timestamp"]}"'}

    async def selection(self, query, passages):
        index = next(index for index, passage in enumerate(passages) if passage["document"]["id"] == "5/801")
        quote = passages[index]["text"]
        return {"status": "answered", "fragments": [{"source": index, "quote": quote}]}

    async def ask(self, query="Как подключить бота к Zoom?", *, user=101, selector=None, scope=None):
        with identity.acting_as(user):
            return await answers.answer(query, selector=selector or self.selection, scope=scope)

    async def test_read_only_articles_produce_short_answer_with_stable_real_source_link(self):
        result = await self.ask()
        self.assertEqual(result["status"], "answered")
        self.assertIn("Zoom", result["fragments"][0]["quote"])
        self.assertIn("fileId=801", result["sources"][0]["url"])
        with identity.acting_as(202):
            self.assertEqual(await nc.list_collectives(), [])
            self.assertEqual([entry["id"] for entry in await nc.list_collectives(include_readonly=True)], [5])
        self.assertTrue(all("/remote.php/dav/files/" in path for _, path in self.requests))

    async def test_private_sections_never_enter_another_users_context_or_answer(self):
        async def private(query, passages):
            self.assertTrue(any("АЛЬФА-901" in passage["text"] for passage in passages))
            passage = next(passage for passage in passages if passage["document"]["id"] == "7/901")
            return {"status": "answered", "fragments": [{"source": passages.index(passage), "quote": passage["text"]}]}
        result = await self.ask("Секретный Zoom?", selector=private)
        self.assertIn("АЛЬФА-901", result["fragments"][0]["quote"])
        async def public_only(query, passages):
            self.assertTrue(all("АЛЬФА-901" not in passage["text"] for passage in passages))
            return {"status": "not_found", "fragments": []}
        result = await self.ask("Секретный Zoom?", user=202, selector=public_only)
        self.assertNotIn("АЛЬФА-901", json.dumps(result, ensure_ascii=False))
        self.assertFalse(any(user == 202 and "page-901" in path for user, path in self.requests))

    async def test_expired_draft_and_superseded_articles_do_not_replace_current(self):
        self.texts[901] = "Статус документа: архив\n\n# Zoom\n\nУстаревший шаг АЛЬФА-901."
        self.pages[5][803] = {**self.pages[5][801], "id": 803, "fileName": "page-803.md",
                              "title": "Новая инструкция Zoom", "timestamp": 200}
        self.texts[803] = "Статус документа: проект\nЗаменяет: 5/801\n\n# Zoom\n\nНепроверенный новый порядок."
        result = await self.ask()
        self.assertEqual(result["status"], "answered")
        self.assertEqual(result["sources"][0]["id"], "5/801")
        self.texts[803] = self.texts[803].replace("проект", "действующая")
        async def current(query, passages):
            self.assertTrue(all(passage["document"]["id"] != "5/801" for passage in passages))
            return {"status": "answered", "fragments": [{"source": 0, "quote": passages[0]["text"]}]}
        result = await self.ask(selector=current)
        self.assertEqual(result["sources"][0]["id"], "5/803")

    async def test_changed_body_or_new_replacement_during_answer_suppresses_old_quotes(self):
        async def changed(query, passages):
            choice = await self.selection(query, passages)
            self.texts[801] += "\nИзменение после поиска."
            return choice
        result = await self.ask(selector=changed)
        self.assertEqual(result["status"], "changed")
        self.assertEqual(result["fragments"], [])
        async def new_page(query, passages):
            choice = await self.selection(query, passages)
            self.pages[5][804] = {**self.pages[5][801], "id": 804, "fileName": "page-804.md", "timestamp": 400}
            self.texts[804] = "Статус документа: действующая\nЗаменяет: 5/801\n\nАктуальный Zoom."
            return choice
        result = await self.ask(selector=new_page)
        self.assertEqual(result["status"], "changed")

    async def test_revoked_access_mid_request_does_not_deliver_cached_text(self):
        async def revoked(query, passages):
            choice = await self.selection(query, passages)
            self.allowed[101] = set()
            return choice
        result = await self.ask(selector=revoked)
        self.assertEqual(result["status"], "changed")
        self.assertEqual(result["sources"], [])

    async def test_hallucinated_local_output_falls_back_to_labelled_exact_excerpts(self):
        async def hallucinate(query, passages):
            return {"status": "answered", "fragments": [{"source": 0, "quote": "Неподтверждённый порядок действий модели."}]}
        result = await self.ask(selector=hallucinate)
        self.assertEqual(result["status"], "sources")
        self.assertTrue(all(fragment["quote"] in "\n".join(self.texts.values()) for fragment in result["fragments"]))

    async def test_missing_instruction_returns_explicit_no_answer_without_model(self):
        selector = AsyncMock()
        result = await self.ask("Как настроить квантовый стабилизатор?", selector=selector)
        self.assertEqual(result["status"], "not_found")
        selector.assert_not_awaited()

    async def test_same_title_different_instructions_require_scope_clarification(self):
        self.pages[7][901]["title"] = self.pages[5][801]["title"]
        self.texts[901] = TEXT.replace("локальную запись", "другой режим записи")
        selector = AsyncMock()
        result = await self.ask(selector=selector)
        self.assertEqual(result["status"], "clarify")
        self.assertEqual(result["fragments"], [])
        self.assertEqual(len(result["sources"]), 2)
        selector.assert_not_awaited()

    async def test_requests_for_different_people_keep_separate_contexts(self):
        first, second = await asyncio.gather(self.ask(user=101), self.ask(user=202))
        self.assertEqual(first["status"], "answered")
        self.assertEqual(second["status"], "answered")
        self.assertTrue(any(user == 101 for user, _ in self.requests))
        self.assertTrue(any(user == 202 for user, _ in self.requests))

    async def test_real_routing_questions_scopes_cancel_and_task_edit_are_separate(self):
        dispatcher, router, app_router = Dispatcher(), Router(), Router()
        dispatcher.update.outer_middleware(IdentityMiddleware())
        router.message.register(wiki_ui.entry_message, Command("wiki"))
        router.message.register(wiki_ui.entry_message, F.text == wiki_ui.LABEL)
        router.message.register(wiki_ui.natural_message, F.text)
        router.callback_query.register(wiki_ui.callback, F.data.startswith("w:"))
        intake.register(app_router, SimpleNamespace(reprocess_command=AsyncMock(), is_allowed=lambda message: True))
        dispatcher.include_router(router)
        dispatcher.include_router(app_router)
        session = SyntheticSession()
        client = Bot("999:synthetic-test-token", session=session)
        count = 0
        async def send(text=None, button=None, user_id=101):
            nonlocal count
            count += 1
            user = User(id=user_id, is_bot=False, first_name="Synthetic")
            message = Message(message_id=count, date=datetime.now(timezone.utc), from_user=user,
                              chat=Chat(id=user_id, type="private"), text=text or "Wiki")
            update = Update(update_id=count, message=message) if text is not None else Update(
                update_id=count, callback_query=CallbackQuery(id=str(count), from_user=user, message=message,
                    chat_instance="synthetic", data=button))
            await dispatcher.feed_update(client, update)
            return update
        with patch.object(answers, "select_fragments", side_effect=self.selection):
            update = await send(text="Как подключить бота к Zoom?")
            self.assertIn("По актуальным статьям", session.calls[-1].text)
            self.assertIn("fileId=801", session.calls[-1].reply_markup.inline_keyboard[0][0].url)
            self.assertFalse(telegram_receipts.may_replay(update))
            await send(text=wiki_ui.LABEL)
            self.assertIsNotNone(wiki_ui.input_request(101))
            await send(text="подключение Zoom")
            self.assertEqual(store.recent_materials(101), [])
            await send(text="/wiki")
            await send(text="/cancel")
            self.assertIsNone(wiki_ui.input_request(101))
            await send(button="w:scope:7", user_id=202)
            self.assertIsNone(wiki_ui.scope(202))
            await send(text=material_ui.CARD)
            await send(text="Как подготовить план?")
            self.assertEqual(len(store.recent_materials(101)), 1)

    async def test_expired_input_is_consumed_without_creating_a_card(self):
        message = SimpleNamespace(from_user=SimpleNamespace(id=101), text="Вопрос Wiki", answer=AsyncMock())
        with store._connect() as db:
            db.execute("INSERT INTO wiki_inputs VALUES(101,0)")
        self.assertTrue(await wiki_ui.consume_text(message))
        self.assertEqual(store.recent_materials(101), [])
        self.assertIsNone(wiki_ui.input_request(101))

    async def test_model_false_negative_keeps_relevant_sources_with_explicit_unconfirmed_label(self):
        result = await self.ask(selector=AsyncMock(return_value={"status": "not_found", "fragments": []}))
        self.assertEqual(result["status"], "sources")
        self.assertTrue(result["fragments"])
        self.assertIn("fileId=801", result["sources"][0]["url"])
        originals = {source["number"]: self.texts[int(source["id"].split("/")[1])] for source in result["sources"]}
        self.assertTrue(all(fragment["quote"] in originals[fragment["number"]] for fragment in result["fragments"]))


class LocalModelTests(unittest.IsolatedAsyncioTestCase):
    async def test_model_is_local_bounded_serialized_and_unloaded(self):
        lock, unload = asyncio.Lock(), AsyncMock()
        answers.configure(lock, unload)
        self.addCleanup(answers.configure, None, None)
        passage = {"text": "Пригласите бота по ссылке встречи.", "document": {"title": "Подключение Zoom"}}
        content = {"status": "answered", "fragments": [{"source": 0, "quote": passage["text"]}]}
        captured = []
        body = json.dumps({"message": {"content": json.dumps(content)}}).encode()
        class Response:
            status = 200
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            @property
            def content(self): return self
            async def iter_chunked(self, size): yield body
        class Session:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            def post(self, url, **kwargs):
                captured.append((url, kwargs, lock.locked()))
                return Response()
        with patch.dict(os.environ, {"OLLAMA_BASE_URL": "http://127.0.0.1:11434", "OLLAMA_MODEL": "qwen3.5:4b-q4_K_M",
                                     "OLLAMA_DRAFT_NUM_PREDICT": "0"}, clear=True), \
             patch.object(answers.aiohttp, "ClientSession", Session):
            self.assertEqual(await answers.select_fragments("Как подключить Zoom?", [passage]), content)
        self.assertEqual(captured[0][0], "http://127.0.0.1:11434/api/chat")
        payload = captured[0][1]["json"]
        self.assertTrue(captured[0][2])
        self.assertFalse(payload["think"])
        self.assertEqual((payload["options"]["num_thread"], payload["options"]["num_ctx"]), (4, 8192))
        self.assertEqual(payload["keep_alive"], 0)
        unload.assert_awaited_once()
        self.assertFalse(lock.locked())
        async with lock:
            with self.assertRaises(RuntimeError):
                await answers.select_fragments("Вопрос", [passage])
        unload.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
