import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from local_check import check_copy
from moderation import ModerationResult, render_processed_copy
from monetary_redaction import MARKER, mask_money


class MoneyTests(unittest.TestCase):
    def test_explicit_amounts_are_removed_in_full(self):
        examples = [
            '125 000 рублей', '125\u00a0000,50 ₽', '1\u202f250\u202f000 руб.',
            'сто двадцать пять тысяч рублей', 'два с половиной миллиона рублей',
            'полтора миллиарда рублей', 'один миллион двести тысяч рублей',
            '100–200 тыс. руб.', 'от ста рублей',
            'от 100 до 200 рублей', '$1,250.50', 'USD 250', '€99.50',
            '250 USD', '300 евро', 'две тысячи тенге', '50 копеек',
            'сто рублей и пятьдесят копеек',
            '100руб', '100–200₽', 'USD100', 'KZT 250', 'двадцать рублей',
        ]
        for amount in examples:
            with self.subTest(amount=amount):
                masked, count = mask_money(f'Цена {amount}; согласовано.')
                self.assertGreater(count, 0)
                self.assertEqual(masked, f'Цена {MARKER}; согласовано.')

    def test_money_labels_without_currency_require_a_scale(self):
        for amount in ('250 тысяч', 'два миллиона', 'сто двадцать пять тысяч'):
            with self.subTest(amount=amount):
                self.assertEqual(mask_money('Бюджет составит '+amount), ('Бюджет составит '+MARKER, 1))

    def test_public_prices_are_not_exempt(self):
        self.assertEqual(mask_money('Публичная цена 100 руб.'), ('Публичная цена '+MARKER, 1))

    def test_dates_counts_timecodes_and_percentages_stay(self):
        examples = [
            'Встреча 20.10.2026 в 10:30, 25 участников и две тысячи заявок.',
            'Бюджет обсуждаем 20.10.2026. Рост 25 процентов.',
            '- **00:00:01.000–00:00:02.000** Код 125000.',
            'Цена изменилась на 10%. Скидка двадцать процентов.',
            'Проверить 15 задач, срок 2026-10-21.',
            'Бюджет: [СКРЫТО: Денежные суммы]',
        ]
        for text in examples:
            with self.subTest(text=text):
                self.assertEqual(mask_money(text), (text, 0))

    def test_already_masked_text_is_stable(self):
        text, hits = mask_money('Заплатили 100 рублей.')
        self.assertEqual(hits, 1)
        self.assertEqual(mask_money(text), (text, 0))

    def test_markers_never_exempt_nearby_values_or_values_inserted_inside_a_marker(self):
        for text in (MARKER+"; ещё 75 000 рублей.", "[СКРЫТО: Денежные суммы 75 000 рублей]"):
            with self.subTest(text=text):
                cleaned, hits = mask_money(text)
                self.assertEqual(hits, 1)
                self.assertNotIn("75 000 рублей", cleaned)

    def test_long_numeric_transcript_without_currency_keeps_all_content(self):
        # A full input-size numeric run must be handled without suffix retries.
        text = 'сто ' * 25_000
        self.assertEqual(mask_money(text), (text, 0))


class LocalMoneyCheckTests(unittest.IsolatedAsyncioTestCase):
    async def test_model_miss_is_masked_but_stays_blocked(self):
        backend = SimpleNamespace(fetch_policy=AsyncMock(return_value='test-policy'),
                                  moderate_transcript=AsyncMock(return_value=ModerationResult('passed', (), 'test', 1)),
                                  unload_moderator=AsyncMock(), render_processed_copy=render_processed_copy)
        cleaned, result = await check_copy(backend, 'Цена сто тысяч рублей.', 'synthetic')
        self.assertEqual(result.status, 'review')
        self.assertIn(MARKER, cleaned)
        self.assertNotIn('сто тысяч', cleaned)
        self.assertIn('Нужна ручная проверка', cleaned)
