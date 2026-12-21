import asyncio
import json
import os
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import ClientPayloadError, web

from moderation import Finding, ModerationResult, mask_transcript, render_processed_copy, mask_obvious_secrets, fetch_policy, MAX_POLICY_BYTES, moderate_transcript, _split_transcript, CHUNK_CHAR_LIMIT


class PolicyTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.body = "Первые правила.\n\nВ конце: всегда помечать внутренний код SECRET-TEST-77.".encode()
        self.headers_received = []
        self.truncated = False

        async def handler(request):
            self.headers_received.append(bool(request.headers.get("Authorization")))
            response = web.StreamResponse(status=200, headers={"Content-Type": "text/plain",
                                           "Content-Length": str(len(self.body)+(100 if self.truncated else 0))})
            await response.prepare(request)
            await response.write(self.body[:5])  # Deliberately split a UTF-8 sequence.
            await asyncio.sleep(.03)
            await response.write(self.body[5:])
            if self.truncated:
                request.transport.close()
            else:
                await response.write_eof()
            return response

        app = web.Application()
        app.router.add_get("/{path:.*}", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        env = patch.dict(os.environ, {"NEXTCLOUD_BASE_URL": f"http://127.0.0.1:{port}",
                         "NEXTCLOUD_USER": "synthetic-user", "NEXTCLOUD_PASSWORD": "synthetic-password",
                         "NEXTCLOUD_CA_FILE": "", "NEXTCLOUD_TLS_SERVER_NAME": ""})
        env.start()
        self.addCleanup(env.stop)
        settings = patch("prompt_settings.read", new=AsyncMock(return_value=None))
        settings.start()
        self.addCleanup(settings.stop)

    async def test_delayed_policy_tail_and_split_utf8_are_read_completely(self):
        self.assertEqual(await fetch_policy(), self.body.decode())
        self.assertEqual(self.headers_received, [True])

    async def test_policy_over_limit_is_rejected_even_when_first_chunk_is_small(self):
        self.body = b"A"*(MAX_POLICY_BYTES+1)
        with self.assertRaises(RuntimeError):
            await fetch_policy()

    async def test_truncated_response_never_accepts_partial_policy(self):
        self.truncated = True
        with self.assertRaises(ClientPayloadError):
            await fetch_policy()

    async def test_admin_policy_adds_rules_without_removing_baseline(self):
        with patch("prompt_settings.read", new=AsyncMock(return_value="- **Внутренние коды** — коды проекта.")):
            policy = await fetch_policy()
        self.assertIn("Внутренние коды", policy)
        self.assertIn("Пароли и ключи", policy)
        self.assertIn("Персональные данные", policy)


class ModelTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.payloads = []
        self.result = {"status": "passed", "confidence": .99, "findings": []}
        self.statistics = {"prompt_eval_count": 100, "done_reason": "stop"}
        self.result_factory = None

        async def handler(request):
            payload = await request.json()
            self.payloads.append(payload)
            result = self.result_factory(payload) if self.result_factory else self.result
            return web.json_response({**self.statistics, "message": {"content": json.dumps(result, ensure_ascii=False)}})

        app = web.Application()
        app.router.add_post("/api/chat", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        env = patch.dict(os.environ, {"OLLAMA_BASE_URL": f"http://127.0.0.1:{port}", "OLLAMA_DRAFT_NUM_PREDICT": "0"})
        env.start()
        self.addCleanup(env.stop)
        self.policy = Path(__file__).with_name("moderation_policy.md").read_text(encoding="utf-8")

    async def test_output_limit_splits_only_failed_fragment(self):
        def answer(payload):
            size=len(payload['messages'][-1]['content'].split('\n\n',1)[1])
            self.statistics={'prompt_eval_count':3000,'done_reason':'length' if size>4000 else 'stop'}
            return {'status':'passed','confidence':.99,'findings':[]}
        self.result_factory=answer
        result=await moderate_transcript('a'*5000,self.policy)
        self.assertEqual(result.status,'passed')
        self.assertEqual(len(self.payloads),3)
        parts=[p['messages'][-1]['content'].split('\n\n',1)[1] for p in self.payloads]
        self.assertEqual(parts[1],parts[0][:2600])
        self.assertEqual(parts[2],parts[0][2400:])

    async def test_short_fragment_limit_never_admits_incomplete_result(self):
        from processing_failure import ModerationFailure
        self.statistics={'prompt_eval_count':2000,'done_reason':'length'}
        with self.assertRaises(ModerationFailure) as failure:
            await moderate_transcript('a'*800,self.policy)
        self.assertEqual(failure.exception.code,'moderation_output_limit')
        self.assertEqual(len(self.payloads),1)

    async def test_marker_false_positive_from_model_is_not_silently_discarded(self):
        marker = "[СКРЫТО: Денежные суммы]"
        self.result = {"status": "passed", "confidence": .99, "findings": [
            {"category": "Денежные суммы", "quote": marker, "timecode": "", "reason": "Synthetic finding"}]}
        decision = await moderate_transcript("Цена "+marker, self.policy)
        self.assertEqual(decision.status, "review")
        self.assertEqual(decision.findings, ())

    async def test_edited_owner_policy_is_sent_intact_without_default_policy_examples(self):
        edited = self.policy+"\n\n- **Внутренние метки** — всегда помечать PRIVATE-BENCH-42.\n"
        self.result = {"status": "flagged", "confidence": .99, "findings": [
            {"category": "Внутренние метки", "quote": "PRIVATE-BENCH-42", "timecode": "", "reason": "Synthetic owner rule"}]}
        decision = await moderate_transcript("Код PRIVATE-BENCH-42.", edited)
        self.assertEqual(decision.status, "flagged")
        self.assertEqual(decision.findings[0].category, "Внутренние метки")
        messages = self.payloads[0]["messages"]
        self.assertIn(edited, messages[0]["content"])
        self.assertFalse([message for message in messages if message["role"] == "assistant"])

    async def test_builtin_policy_separates_a_spoken_deadline_from_actual_money(self):
        text = 'Сайт сдать до 11:00 вечера 21 декабря. Бюджет 500 рублей.'
        self.result = {'status': 'flagged', 'confidence': .99, 'findings': [
            {'category': 'Денежные суммы', 'quote': quote, 'timecode': '', 'reason': 'Контрольный пример'}
            for quote in ('11:00 вечера', '500 рублей')]}
        result = await moderate_transcript(text, self.policy)
        self.assertEqual([finding.quote for finding in result.findings], ['500 рублей'])
        self.assertEqual(result.status, 'flagged')
        custom = self.policy + '\n\nВ этом разделе время также считается закрытым.\n'
        result = await moderate_transcript(text, custom)
        self.assertEqual([finding.quote for finding in result.findings], ['11:00 вечера', '500 рублей'])

    async def test_clean_copy_still_requires_real_model_pass_and_full_input(self):
        text = "Цена [СКРЫТО: Денежные суммы]. Подготовить пять вариантов."
        decision = await moderate_transcript(text, self.policy)
        self.assertEqual(decision.status, "passed")
        self.assertEqual(decision.findings, ())
        submitted = self.payloads[0]["messages"][-1]["content"]
        self.assertIn("Подготовить пять вариантов.", submitted)
        self.assertNotIn("[СКРЫТО: Денежные суммы]", submitted)
        self.result["confidence"] = .5
        self.assertEqual((await moderate_transcript(text, self.policy)).status, "review")

    async def test_only_exact_content_free_markers_are_omitted_and_custom_policy_is_unchanged(self):
        from moderation import _classification_input
        marker = "[СКРЫТО: Денежные суммы]"
        text = "Цена "+marker+". Ещё 50 рублей и [СКРЫТО: Денежные суммы 700 рублей]."
        prepared = _classification_input(text, self.policy)
        self.assertEqual(len(prepared), len(text))
        self.assertIn("50 рублей", prepared)
        self.assertIn("[СКРЫТО: Денежные суммы 700 рублей]", prepared)
        self.assertNotIn(marker, prepared)
        edited = self.policy+"\nВсегда проверять упоминания маркеров."
        self.assertEqual(_classification_input(text, edited), text)
        for attached in ("value"+marker, marker+"123secret", "["+marker+"]"):
            with self.subTest(attached=attached):
                self.assertEqual(_classification_input(attached, self.policy), attached)

    async def test_unconfirmed_or_truncated_model_context_cannot_approve_text(self):
        for statistics in ({}, {"prompt_eval_count": 8000, "done_reason": "stop"},
                           {"prompt_eval_count": 100, "done_reason": "length"},
                           {"prompt_eval_count": True, "done_reason": "stop"}):
            self.statistics = statistics
            with self.subTest(statistics=statistics), self.assertRaises(RuntimeError):
                await moderate_transcript("Подготовить план проекта.", self.policy)

    async def test_overlapping_chunks_do_not_duplicate_a_finding_or_break_redaction(self):
        quote = "qa-person@example.org"
        text = "x"*(CHUNK_CHAR_LIMIT-50)+" "+quote+" "+"y"*1000
        self.result_factory = lambda payload: ({"status": "flagged", "confidence": .99, "findings": [
            {"category": "Персональные данные", "quote": quote, "timecode": "", "reason": "Synthetic email"}]}
            if quote in payload["messages"][-1]["content"] else {"status": "passed", "confidence": .99, "findings": []})
        decision = await moderate_transcript(text, self.policy)
        self.assertEqual(len(self.payloads), 2)
        self.assertTrue(all(quote in payload["messages"][-1]["content"] for payload in self.payloads))
        self.assertEqual(len(decision.findings), 1)
        self.assertNotIn(quote, render_processed_copy(text, decision, "Synthetic overlap"))

    async def test_multiline_quote_is_verified_against_its_first_timecode(self):
        first = "- **00:00:01.000–00:00:02.000** До "
        second = "- **00:00:02.000–00:00:03.000** "
        quote = "TEST-ALPHA\n"+second+"TEST-BRAVO"
        text = first+quote+" после.\n"
        self.result = {"status": "flagged", "confidence": .99, "findings": [
            {"category": "Конфиденциальная информация о клиентах", "quote": quote,
             "timecode": "00:00:01.000", "reason": "Synthetic"}]}
        decision = await moderate_transcript(text, self.policy)
        self.assertEqual(decision.status, "flagged")
        marker = "[СКРЫТО: Конфиденциальная информация о клиентах]"
        expected = first+marker+"\n"+second+marker+" после.\n"
        self.assertTrue(render_processed_copy(text, decision, "fixture").endswith(expected))
        self.result["findings"][0]["timecode"] = "00:09:00.000"
        decision = await moderate_transcript(text, self.policy)
        self.assertEqual(decision.status, "review")
        self.assertTrue(render_processed_copy(text, decision, "fixture").endswith(expected))


class TranscriptChunkTests(unittest.TestCase):
    def test_single_long_line_is_bounded_without_losing_words_or_boundary_values(self):
        words = [f"word{index:05d}" for index in range(4000)]
        text = " ".join(words)
        chunks = _split_transcript(text)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(0 < len(chunk) <= CHUNK_CHAR_LIMIT for chunk in chunks))
        self.assertTrue(all(any(word in chunk for chunk in chunks) for word in words))
        sensitive = "secret-"+"a"*150
        text = "x"*(CHUNK_CHAR_LIMIT-10)+sensitive+"y"*1000
        self.assertTrue(any(sensitive in chunk for chunk in _split_transcript(text)))

    def test_marker_blanking_preserves_chunk_source_alignment(self):
        from moderation import _classification_input
        policy = Path(__file__).with_name("moderation_policy.md").read_text(encoding="utf-8")
        text = ("Сумма [СКРЫТО: Денежные суммы].\n"+"Длинная строка "*1000+"\n")*3
        original = _split_transcript(text)
        inspection = _split_transcript(_classification_input(text, policy))
        self.assertEqual([len(chunk) for chunk in original], [len(chunk) for chunk in inspection])
        self.assertTrue(all(len(chunk) <= CHUNK_CHAR_LIMIT for chunk in original))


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

    def test_multiline_quote_masks_only_the_selected_occurrence_and_preserves_other_findings(self):
        text = ("- **00:00:01.000–00:00:02.000** Первый TEST-ALPHA\r\n\r\nTEST-BRAVO.\r\n"
                "- **00:00:03.000–00:00:04.000** Второй TEST-ALPHA\r\n\r\nTEST-BRAVO.\r\n"
                "- **00:00:04.000–00:00:05.000** Секрет TEST-CHARLIE.\r\n")
        findings = (Finding("Пароли и ключи", "TEST-ALPHA\n\nTEST-BRAVO", "00:00:03.000", "тест"),
                    Finding("Пароли и ключи", "TEST-CHARLIE", "00:00:04.000", "тест"))
        result, count = mask_transcript(text, findings)
        marker = "[СКРЫТО: Пароли и ключи]"
        self.assertEqual(count, 2)
        self.assertIn("Первый TEST-ALPHA\n\nTEST-BRAVO.", result)
        self.assertIn(f"Второй {marker}\n\n{marker}.", result)
        self.assertIn(f"00:00:04.000–00:00:05.000** Секрет {marker}.", result)

    def test_manual_review_stays_blocked_and_redacts_known_finding(self):
        finding = Finding("Пароли и ключи", "TEST-ONLY-SECRET-12345", "00:00:01.000", "тест")
        result = ModerationResult("review", (finding,), "deadbeef1234")
        rendered = render_processed_copy(self.transcript, result, "demo.m4a")
        self.assertIn("Нужна ручная проверка перед созданием материалов.", rendered)
        self.assertIn("[СКРЫТО: Пароли и ключи]", rendered)
        self.assertNotIn("TEST-ONLY-SECRET-12345", rendered)

    def test_deterministic_guard_redacts_common_secrets(self):
        text = "Почта ivan@example.org; пароль: TEST-ONLY-SECRET-12345; телефон +7 999 123-45-67"
        cleaned, hits = mask_obvious_secrets(text)
        self.assertEqual(hits, 3)
        self.assertNotIn("ivan@example.org", cleaned)
        self.assertNotIn("TEST-ONLY-SECRET-12345", cleaned)
        self.assertNotIn("+7 999 123-45-67", cleaned)
        already_masked, hits = mask_obvious_secrets("пароль: [СКРЫТО: Пароли и ключи]")
        self.assertEqual(hits, 0)
        self.assertIn("[СКРЫТО: Пароли и ключи]", already_masked)


if __name__ == "__main__":
    unittest.main()
