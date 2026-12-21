import json
import os
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer

import local_protocol


class LocalProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_model_returns_only_transcript_fragments(self):
        received = []

        async def answer(request):
            received.append(await request.json())
            value = {"discussion": [], "decisions": [1], "actions": [2], "questions": []}
            return web.json_response({"message": {"content": json.dumps(value)}, "done_reason": "stop",
                                      "prompt_eval_count": 400})

        app = web.Application()
        app.router.add_post("/api/chat", answer)
        async with TestServer(app) as server:
            with patch.dict(os.environ, {"OLLAMA_BASE_URL": str(server.make_url("/")), "OPENAI_API_KEY": "ignored"}):
                text = "# Заголовок файла\n## Текст с таймкодами\nСогласовали сроки.\nИрина обновит график."
                protocol = await local_protocol.generate(text)
        self.assertIn("- Согласовали сроки.", protocol)
        self.assertIn("- Ирина обновит график.", protocol)
        self.assertNotIn("Заголовок файла", protocol)
        self.assertNotIn("Заголовок файла", received[0]["messages"][1]["content"])
        self.assertEqual(received[0]["model"], "qwen3.5:4b-q4_K_M")

    async def test_protocol_request_does_not_follow_redirect(self):
        contacted = []

        async def redirect(request):
            raise web.HTTPTemporaryRedirect("/another")

        async def another(request):
            contacted.append(True)
            return web.Response()

        app = web.Application()
        app.router.add_post("/api/chat", redirect)
        app.router.add_post("/another", another)
        async with TestServer(app) as server:
            with patch.dict(os.environ, {"OLLAMA_BASE_URL": str(server.make_url("/"))}):
                with self.assertRaises(RuntimeError):
                    await local_protocol.generate("Синтетический текст")
        self.assertEqual(contacted, [])

    def test_refuses_public_server_and_incomplete_model_result(self):
        with patch.dict(os.environ, {"OLLAMA_BASE_URL": "http://8.8.8.8:11434"}):
            with self.assertRaises(ValueError):
                local_protocol.model_url()
        with self.assertRaises(ValueError):
            local_protocol.selections({"done_reason": "length", "prompt_eval_count": 100}, ["Фрагмент"])
        wrong = {"discussion": [2], "decisions": [], "actions": [], "questions": []}
        with self.assertRaises(ValueError):
            local_protocol.selections({"done_reason": "stop", "prompt_eval_count": 100,
                                       "message": {"content": json.dumps(wrong)}}, ["Фрагмент"])
