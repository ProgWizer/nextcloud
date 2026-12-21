"""Startup must fail clearly without publishing a token-bearing error URL."""
from contextlib import redirect_stdout
import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import telegram_preflight


class TelegramPreflightTests(unittest.TestCase):
    def result(self):
        stream = io.StringIO()
        with redirect_stdout(stream):
            code = telegram_preflight.main()
        return code, json.loads(stream.getvalue()), stream.getvalue()

    def test_ready_api_does_not_start_polling(self):
        with patch('healthcheck._check_telegram') as check:
            code, data, _ = self.result()
        self.assertEqual(code, 0)
        self.assertTrue(data['telegram_preflight'])
        self.assertFalse(data['polling_started'])
        check.assert_called_once_with()

    def test_network_timeout_stops_startup(self):
        with patch('healthcheck._check_telegram', side_effect=TimeoutError):
            code, data, _ = self.result()
        self.assertEqual(code, 1)
        self.assertFalse(data['telegram_preflight'])
        self.assertEqual(data['error_class'], 'TimeoutError')

    def test_unauthorized_request_does_not_print_token_or_url(self):
        error = HTTPError('https://synthetic.invalid/bot-private-token/getMe', 401, 'synthetic', None, None)
        with patch('healthcheck._check_telegram', side_effect=error):
            code, data, output = self.result()
        self.assertEqual(code, 1)
        self.assertEqual(data['error_class'], 'HTTPError')
        self.assertNotIn('private-token', output)
        self.assertNotIn('synthetic.invalid', output)
