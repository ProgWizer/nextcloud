import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from local_check import check_copy
from moderation import Finding, ModerationResult, render_processed_copy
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
            'миллион рублей', 'миллионом рублей', 'полмиллиона рублей',
            'пол-миллиона рублей', 'пол миллиона рублей', 'тысяча евро',
            'от тысячи до двух тысяч рублей', 'от миллиона до полутора миллионов рублей',
            'с пятисот до тысячи рублей', '1 млн 250 тыс. руб.', '250тыс. руб.',
            'два миллиона 200 тысяч рублей', 'от 1 млн ₽ до 2 млн ₽', '1 млн ₽ – 2 млн ₽',
            'два миллиона 200 рублей',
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
            'Тысяча участников, полмиллиона записей и от миллиона до двух миллионов заявок.',
            'Рост от тысячи до двух тысяч процентов. Срок с 10:00 до 11:00.',
            'Бюджет: [СКРЫТО: Денежные суммы]',
        ]
        for text in examples:
            with self.subTest(text=text):
                self.assertEqual(mask_money(text), (text, 0))

    def test_already_masked_text_is_stable(self):
        text, hits = mask_money('Заплатили 100 рублей.')
        self.assertEqual(hits, 1)
        self.assertEqual(mask_money(text), (text, 0))

    def test_previously_partially_masked_range_loses_the_remaining_bound(self):
        self.assertEqual(mask_money(f'Бюджет от тысячи до {MARKER}.'), (f'Бюджет {MARKER}.', 1))

    def test_price_on_the_same_line_as_a_time_keeps_the_time(self):
        self.assertEqual(mask_money('В 14:00 — 200 рублей.'), (f'В 14:00 — {MARKER}.', 1))
        self.assertEqual(mask_money('Цена:100 рублей.'), (f'Цена:{MARKER}.', 1))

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
        text = '1 млн ' * 16_000
        self.assertEqual(mask_money(text), (text, 0))


class LocalMoneyCheckTests(unittest.IsolatedAsyncioTestCase):
    async def test_partial_model_hit_covers_the_entire_original_range(self):
        finding = Finding('Денежные суммы', 'двух тысяч рублей', '', 'Денежная сумма')
        backend = SimpleNamespace(fetch_policy=AsyncMock(return_value='test-policy'),
                                  moderate_transcript=AsyncMock(return_value=ModerationResult('flagged', (finding,), 'test', 1)),
                                  unload_moderator=AsyncMock(), render_processed_copy=render_processed_copy)
        cleaned, result = await check_copy(backend, 'Цена от тысячи до двух тысяч рублей. Встреча в 12:30.', 'synthetic')
        self.assertEqual(result.status, 'passed')
        backend.moderate_transcript.assert_awaited_once()
        self.assertIn(f'Цена {MARKER}. Встреча в 12:30.', cleaned)

    async def test_model_miss_is_masked_and_continues_without_rechecking(self):
        backend = SimpleNamespace(fetch_policy=AsyncMock(return_value='test-policy'),
                                  moderate_transcript=AsyncMock(return_value=ModerationResult('passed', (), 'test', 1)),
                                  unload_moderator=AsyncMock(), render_processed_copy=render_processed_copy)
        cleaned, result = await check_copy(backend, 'Цена от тысячи до двух тысяч рублей.', 'synthetic')
        self.assertEqual(result.status, 'passed')
        self.assertIn(MARKER, cleaned)
        self.assertNotIn('тысяч', cleaned)
        self.assertNotIn('Нужна ручная проверка', cleaned)
        backend.moderate_transcript.assert_awaited_once()

    async def test_completed_uncertain_scan_continues_with_known_findings_redacted(self):
        finding = Finding('Пароли и ключи', 'Demo8!z', '', 'Пароль')
        backend = SimpleNamespace(fetch_policy=AsyncMock(return_value='test-policy'),
                                  moderate_transcript=AsyncMock(return_value=ModerationResult('review', (finding,), 'test', 0.7)),
                                  unload_moderator=AsyncMock(), render_processed_copy=render_processed_copy)
        cleaned, result = await check_copy(backend, 'пароль: Demo8!z', 'synthetic')
        self.assertEqual(result.status, 'passed')
        self.assertNotIn('Demo8!z', cleaned)
        self.assertNotIn('Нужна ручная проверка', cleaned)
        self.assertIn('Однократная проверка выполнена', cleaned)
        backend.moderate_transcript.assert_awaited_once()

    async def test_failed_scan_does_not_masquerade_as_completed(self):
        backend = SimpleNamespace(fetch_policy=AsyncMock(return_value='test-policy'),
                                  moderate_transcript=AsyncMock(side_effect=TimeoutError()),
                                  unload_moderator=AsyncMock(), render_processed_copy=render_processed_copy)
        cleaned, result = await check_copy(backend, 'Обычный текст', 'synthetic')
        self.assertEqual(result.status, 'review')
        backend.moderate_transcript.assert_awaited_once()
