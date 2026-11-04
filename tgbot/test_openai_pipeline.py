import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from openai_pipeline import UnsupportedOpenAIRegion, create_meeting_draft, render_draft_markdown


class OpenAIGatingTests(unittest.TestCase):
    def test_api_call_fails_closed_without_key(self):
        old_key = os.environ.pop("OPENAI_API_KEY", None)
        try:
            with self.assertRaisesRegex(RuntimeError, "not configured"):
                asyncio.run(create_meeting_draft("synthetic transcript"))
        finally:
            if old_key is not None:
                os.environ["OPENAI_API_KEY"] = old_key

    def test_region_denial_uses_only_the_bounded_provider_error_code(self):
        response = SimpleNamespace(status=403, content_type="application/json", content=SimpleNamespace())
        request = MagicMock()
        request.__aenter__.return_value = response
        session = MagicMock()
        session.__aenter__.return_value = SimpleNamespace(post=MagicMock(return_value=request))
        cases = [
            (b'{"error":{"code":"unsupported_country_region_territory","message":"private"}}',
             UnsupportedOpenAIRegion, "denied access"),
            (b'{"error":{"code":"permission_denied","message":"private"}}', RuntimeError, "HTTP 403"),
        ]
        for body, kind, message in cases:
            with self.subTest(kind=kind), patch.dict(os.environ, {"OPENAI_API_KEY": "fixture"}), \
                 patch("aiohttp.ClientSession", return_value=session):
                response.content.readexactly = AsyncMock(side_effect=asyncio.IncompleteReadError(body, 4097))
                with self.assertRaisesRegex(kind, message) as failure:
                    asyncio.run(create_meeting_draft("synthetic transcript"))
                self.assertIs(type(failure.exception), kind)
                self.assertNotIn("private", str(failure.exception))
                response.content.readexactly.assert_awaited_once_with(4097)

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
