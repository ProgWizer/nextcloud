from types import SimpleNamespace
import unittest

from telemost_ui import links, meeting_url


class TelegramDomains(unittest.TestCase):
    def test_duplicates_and_embedded_link(self):
        old = 'https://telemost.yandex.ru/j/1234567890'
        new = 'https://telemost.360.yandex.ru/j/1234567890'
        msg = SimpleNamespace(text=new+'?from=chat '+old, entities=[SimpleNamespace(url=new)])
        self.assertEqual(links(msg), [old])
        msg.text = 'Join'
        self.assertEqual(links(msg), [old])
        self.assertEqual(meeting_url(new), old)

    def test_reject_untrusted_or_invalid(self):
        for url in ('https://telemost.360.yandex.ru.example.org/j/1234567890',
                    'https://telemost.360.yandex.ru@evil.example/j/1234567890',
                    'http://telemost.360.yandex.ru/j/1234567890',
                    'https://telemost.360.yandex.ru/j/not-a-room'):
            self.assertIsNone(meeting_url(url))
