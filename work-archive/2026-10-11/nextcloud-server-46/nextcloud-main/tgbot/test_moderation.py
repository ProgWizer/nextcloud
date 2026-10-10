import unittest

from moderation import Finding, ModerationResult, mask_transcript, render_processed_copy


class MaskingTests(unittest.TestCase):
    def setUp(self):
        self.transcript = (
            "# Расшифровка: demo.m4a\n\n"
            "## Текст с таймкодами\n\n"
            "- **00:00:01.000–00:00:02.000** пароль: TEST-ONLY-SECRET-12345\n"
        )

    def test_masks_exact_match_but_preserves_timecode_and_context(self):
        quote = "TEST-ONLY-SECRET-12345"
        finding = Finding("Пароли и ключи", quote, "00:00:01.000", "тест")
        result, count = mask_transcript(self.transcript, (finding,))
        self.assertEqual(count, 1)
        self.assertIn("00:00:01.000", result)
        self.assertIn("пароль: [СКРЫТО: Пароли и ключи]", result)
        self.assertNotIn(quote, result)
        self.assertIn(quote, self.transcript)

    def test_ambiguous_or_unmatched_quote_raises(self):
        finding = Finding("Пароли и ключи", "absent-secret", "00:00:01.000", "тест")
        with self.assertRaises(ValueError):
            mask_transcript(self.transcript, (finding,))

    def test_wrong_timecode_still_masks_unique_quote(self):
        finding = Finding("Пароли и ключи", "TEST-ONLY-SECRET-12345", "00:09:09.000", "тест")
        result, count = mask_transcript(self.transcript, (finding,))
        self.assertEqual(count, 1)
        self.assertNotIn("TEST-ONLY-SECRET-12345", result)

    def test_manual_review_stays_blocked_and_redacts_known_finding(self):
        finding = Finding("Пароли и ключи", "TEST-ONLY-SECRET-12345", "00:00:01.000", "тест")
        result = ModerationResult("review", (finding,), "deadbeef1234")
        rendered = render_processed_copy(self.transcript, result, "demo.m4a")
        self.assertIn("Нужно проверить вручную", rendered)
        self.assertIn("[СКРЫТО: Пароли и ключи]", rendered)
        self.assertNotIn("TEST-ONLY-SECRET-12345", rendered)


if __name__ == "__main__":
    unittest.main()
