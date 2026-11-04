import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from openai_pipeline import InvalidOpenAIKey, UnsupportedOpenAIRegion, create_meeting_draft, render_draft_markdown


class OpenAIGatingTests(unittest.TestCase):
    def test_proxy_is_used_only_for_the_verified_openai_endpoint(self):
        from aiohttp import BasicAuth

        request = MagicMock()
        request.__aenter__.return_value = SimpleNamespace(status=502)
        post = MagicMock(return_value=request)
        session = MagicMock()
        session.__aenter__.return_value = SimpleNamespace(post=post)
        with tempfile.TemporaryDirectory() as folder:
            proxy = Path(folder) / 'proxy.json'
            proxy.write_text(json.dumps({'type': 'http-connect', 'host': 'proxy.test', 'port': 8123,
                                         'username': 'fixture', 'password': 'password'}))
            proxy.chmod(0o600)
            with patch.dict(os.environ, {'OPENAI_API_KEY': 'fixture', 'OPENAI_EGRESS_PROXY_FILE': str(proxy)}), \
                 patch('aiohttp.ClientSession', return_value=session) as factory:
                with self.assertRaisesRegex(RuntimeError, 'HTTP 502'):
                    asyncio.run(create_meeting_draft('synthetic transcript'))
                self.assertEqual(post.call_args.args, ('https://api.openai.com/v1/responses',))
                options = post.call_args.kwargs
                self.assertEqual(options['proxy'], 'http://proxy.test:8123')
                self.assertEqual(options['proxy_auth'], BasicAuth('fixture', 'password'))
                self.assertIs(options['allow_redirects'], False)
                self.assertIs(options['json']['store'], False)
                factory.reset_mock()
                proxy.write_text('{bad config}')
                with self.assertRaisesRegex(RuntimeError, 'Invalid private OpenAI'):
                    asyncio.run(create_meeting_draft('synthetic transcript'))
                factory.assert_not_called()

    def test_api_call_fails_closed_without_key(self):
        old_key = os.environ.pop("OPENAI_API_KEY", None)
        try:
            with self.assertRaisesRegex(RuntimeError, "not configured"):
                asyncio.run(create_meeting_draft("synthetic transcript"))
        finally:
            if old_key is not None:
                os.environ["OPENAI_API_KEY"] = old_key

    def test_denial_uses_only_the_bounded_provider_error_code(self):
        response = SimpleNamespace(content_type="application/json", content=SimpleNamespace())
        request = MagicMock()
        request.__aenter__.return_value = response
        session = MagicMock()
        session.__aenter__.return_value = SimpleNamespace(post=MagicMock(return_value=request))
        cases = [
            (403, b'{"error":{"code":"unsupported_country_region_territory","message":"private"}}',
             UnsupportedOpenAIRegion, "denied access"),
            (403, b'{"error":{"code":"permission_denied","message":"private"}}', RuntimeError, "HTTP 403"),
        ]
        for status, body, kind, message in cases:
            with self.subTest(kind=kind), patch.dict(os.environ, {"OPENAI_API_KEY": "fixture"}), \
                 patch("aiohttp.ClientSession", return_value=session):
                response.status = status
                response.content.readexactly = AsyncMock(side_effect=asyncio.IncompleteReadError(body, 4097))
                with self.assertRaisesRegex(kind, message) as failure:
                    asyncio.run(create_meeting_draft("synthetic transcript"))
                self.assertIs(type(failure.exception), kind)
                self.assertNotIn("private", str(failure.exception))
                response.content.readexactly.assert_awaited_once_with(4097)

    def test_unauthorized_response_without_a_json_body_rejects_api_authentication(self):
        request = MagicMock()
        request.__aenter__.return_value = SimpleNamespace(status=401, content_type='text/plain')
        session = MagicMock()
        session.__aenter__.return_value = SimpleNamespace(post=MagicMock(return_value=request))
        with patch.dict(os.environ, {'OPENAI_API_KEY': 'fixture'}), patch('aiohttp.ClientSession', return_value=session):
            with self.assertRaisesRegex(InvalidOpenAIKey, 'rejected API authentication'):
                asyncio.run(create_meeting_draft('synthetic transcript'))

    def test_rendered_draft_never_claims_objects_were_created(self):
        draft = {
            "summary": "Обсудили тестовый план.",
            "decisions": [],
            "tasks": [],
            "wiki_draft": {"title": "Тест", "body": "Тестовая статья."},
            "calendar_events": [],
            "open_questions": ["Какую доску выбрать?"],
        }
        rendered = render_draft_markdown(
            draft,
            {"model": "gpt-6-luna", "input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        )
        self.assertIn("ничего не создано", rendered)
        self.assertIn("Deck, Calendar или Wiki", rendered)
        self.assertIn("Какую доску выбрать?", rendered)


if __name__ == "__main__":
    unittest.main()
