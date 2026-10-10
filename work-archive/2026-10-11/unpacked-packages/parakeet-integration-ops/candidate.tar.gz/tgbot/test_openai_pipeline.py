import asyncio
import os
import unittest

from openai_pipeline import create_meeting_draft, render_draft_markdown


class OpenAIGatingTests(unittest.TestCase):
    def test_api_call_fails_closed_without_key(self):
        old_key = os.environ.pop("OPENAI_API_KEY", None)
        try:
            with self.assertRaisesRegex(RuntimeError, "not configured"):
                asyncio.run(create_meeting_draft("synthetic transcript"))
        finally:
            if old_key is not None:
                os.environ["OPENAI_API_KEY"] = old_key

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
