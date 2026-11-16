import asyncio
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import material_checks as checks
import workflow_store as store
from material_check_ui import process
from moderation import ModerationResult, render_processed_copy


class CheckFixture:
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = patch.dict(os.environ, {'REVIEW_DB_PATH': str(Path(directory.name) / 'test.sqlite3')})
        env.start()
        self.addCleanup(env.stop)
        store.initialize()
        self.ident = store.create_material(101, 'synthetic.m4a', 'meeting')
        self.original = 'Стоимость сто тысяч рублей. Подготовить план.'
        self.cleaned = render_processed_copy('Стоимость [СКРЫТО: Денежные суммы]. Подготовить план.',
                                             ModerationResult('review', (), 'old-policy'), 'synthetic.m4a')
        store.update_material(self.ident, 101, status='review', raw_text=self.original,
                              checked_text=self.cleaned, policy_hash='old-policy', cloud_saved=1,
                              transcript_name='original.md', checked_name='old.checked.md')

    def pending(self):
        return checks.prepare(self.ident, 101)

    def running(self):
        job = self.pending()
        self.assertTrue(checks.enqueue(job['id'], 101, 101))
        return checks.claim_next({101})

class CheckStoreTests(CheckFixture, unittest.TestCase):
    def test_automatic_recheck_runs_once_for_a_changed_copy(self):
        with store._connect() as db:
            self.assertTrue(checks.enqueue_cleaned_after_transcription(db, self.ident, 101, 0))
        job = checks.claim_next({101})
        self.assertIn('[СКРЫТО:', job['candidate'])
        self.assertEqual(store.get_material(self.ident, 101)['raw_text'], self.original)
        checks.finish(job, self.cleaned, ModerationResult('review', (), 'policy'), checked_name='new.md')
        with store._connect() as db:
            self.assertFalse(checks.enqueue_cleaned_after_transcription(db, self.ident, 101, 0))

    def test_automatic_recheck_skips_an_unchanged_copy(self):
        store.update_material(self.ident, 101, checked_text=self.original)
        with store._connect() as db:
            self.assertFalse(checks.enqueue_cleaned_after_transcription(db, self.ident, 101, 0))

    def test_owner_immutable_candidate_and_one_time_queue_claim(self):
        self.assertIsNone(checks.prepare(self.ident, 202))
        job = self.pending()
        self.assertEqual(job['previous_text'], self.cleaned)
        self.assertEqual(job['previous_policy_hash'], 'old-policy')
        self.assertIsNone(checks.get(job['id'], 202))
        self.assertNotIn('# Проверенная копия', job['candidate'])
        self.assertFalse(checks.enqueue(job['id'], 202, 202))
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: checks.enqueue(job['id'], 101, 101), range(2)))
        self.assertEqual(sorted(results), [False, True])
        self.assertIsNotNone(checks.claim_next({101}))
        self.assertIsNone(checks.claim_next({101}))
        item = store.get_material(self.ident, 101)
        self.assertIsNone(store.claim_generation(self.ident, 101, store.material_version(item)))

    def test_stale_preview_cannot_check_another_version(self):
        job = self.pending()
        store.update_material(self.ident, 101, checked_text='replacement')
        self.assertFalse(checks.enqueue(job['id'], 101, 101))

    def test_new_preview_invalidates_the_old_button(self):
        first = self.pending()
        second = checks.prepare(self.ident, 101, 'Полный исправленный текст')
        self.assertFalse(checks.enqueue(first['id'], 101, 101))
        self.assertTrue(checks.enqueue(second['id'], 101, 101))

    def test_expired_preview_is_rejected(self):
        job = self.pending()
        with patch('material_checks.time.time', return_value=job['created_at'] + checks.PREVIEW_TTL + 1):
            self.assertFalse(checks.enqueue(job['id'], 101, 101))

    def test_replayed_message_returns_same_candidate(self):
        version = store.material_version(store.get_material(self.ident, 101))
        first = checks.prepare(self.ident, 101, 'Тестовая исправленная копия', base_version=version, receipt='t:101:1')
        second = checks.prepare(self.ident, 101, 'Тестовая исправленная копия', base_version=version, receipt='t:101:1')
        self.assertEqual(first['id'], second['id'])
        self.assertFalse(checks.begin_input(self.ident, 202))

    def test_success_preserves_original_and_requires_new_cloud_consent(self):
        before = store.get_material(self.ident, 101)
        old_version = store.material_version(before)
        job = self.running()
        result = ModerationResult('passed', (), 'fresh-policy', 1)
        text = render_processed_copy(job['candidate'], result, 'synthetic.m4a')
        self.assertTrue(checks.finish(job, text, result, checked_name='new.checked.md'))
        item = store.get_material(self.ident, 101)
        self.assertEqual(item['raw_text'], self.original)
        self.assertEqual(item['transcript_name'], 'original.md')
        self.assertEqual(item['status'], 'passed')
        self.assertEqual(item['generation_state'], 'ready')
        self.assertIsNone(item['draft_id'])
        self.assertIsNone(store.claim_generation(self.ident, 101, old_version))
        self.assertIsNotNone(store.claim_generation(self.ident, 101, store.material_version(item)))
        self.assertIsNone(store.claim_generation(self.ident, 101, store.material_version(item)))
        self.assertFalse(checks.finish(job, 'late result', result, checked_name='late.md'))

    def test_replaced_copy_cannot_be_overwritten_by_late_worker(self):
        job = self.running()
        store.update_material(self.ident, 101, checked_text='New independent version', status='review')
        self.assertFalse(checks.finish(job, 'Old result', ModerationResult('passed', (), 'p'), checked_name='old-result.md'))
        self.assertEqual(store.get_material(self.ident, 101)['checked_text'], 'New independent version')

    def test_revoked_user_job_cannot_run(self):
        job = self.pending()
        checks.enqueue(job['id'], 101, 101)
        self.assertIsNone(checks.claim_next({202}))
        self.assertEqual(store.get_material(self.ident, 101)['status'], 'review')

    def test_restart_preserves_candidate_and_blocks_interrupted_work(self):
        job = self.running()
        store.initialize()  # migration can be safely re-run on populated state
        store.recover_interrupted_materials()
        item = store.get_material(self.ident, 101)
        self.assertEqual(item['raw_text'], self.original)
        self.assertEqual(item['checked_text'], self.cleaned)
        self.assertEqual(item['status'], 'review')
        self.assertEqual(checks.get(job['id'], 101)['candidate'], job['candidate'])
        self.assertIsNone(checks.claim_next({101}))
        self.assertIsNotNone(self.pending())

    def test_queued_job_survives_restart(self):
        job = self.pending()
        checks.enqueue(job['id'], 101, 101)
        store.recover_interrupted_materials()
        self.assertIsNotNone(checks.claim_next({101}))

    def test_interrupted_external_generation_cannot_be_rechecked(self):
        store.update_material(self.ident, 101, status='passed')
        item = store.get_material(self.ident, 101)
        store.claim_generation(self.ident, 101, store.material_version(item))
        store.recover_interrupted_materials()
        store.update_material(self.ident, 101, status='review')
        self.assertIsNone(self.pending())


class CheckWorkerTests(CheckFixture, unittest.IsolatedAsyncioTestCase):
    def backend(self, result=None):
        return SimpleNamespace(
            fetch_policy=AsyncMock(return_value='fresh-policy'),
            moderate_transcript=AsyncMock(return_value=result or ModerationResult('passed', (), 'fresh-policy', 1)),
            render_processed_copy=render_processed_copy, unload_moderator=AsyncMock(),
            upload_to_nextcloud=AsyncMock(), create_meeting_draft=AsyncMock(),
        )

    async def test_local_check_success_has_no_external_generator_call(self):
        job, backend = self.running(), self.backend()
        await process(job, backend, SimpleNamespace(answer=AsyncMock()))
        backend.moderate_transcript.assert_awaited_once_with(job['candidate'], 'fresh-policy')
        backend.create_meeting_draft.assert_not_awaited()
        backend.unload_moderator.assert_awaited_once()
        item = store.get_material(self.ident, 101)
        self.assertEqual(item['status'], 'passed')
        self.assertEqual(item['raw_text'], self.original)
        self.assertNotEqual(item['checked_name'], 'old.checked.md')

    async def test_upload_failure_preserves_result_locally_and_blocks_cloud(self):
        job, backend = self.running(), self.backend()
        backend.upload_to_nextcloud.side_effect = TimeoutError()
        await process(job, backend, SimpleNamespace(answer=AsyncMock()))
        item = store.get_material(self.ident, 101)
        self.assertEqual(item['status'], 'review')
        self.assertEqual(item['cloud_saved'], 0)
        self.assertTrue(checks.get(job['id'], 101)['result_text'])
        self.assertIsNone(store.claim_generation(self.ident, 101, store.material_version(item)))
        backend.create_meeting_draft.assert_not_awaited()

    async def test_policy_or_model_failure_never_passes(self):
        for failing_method in ('fetch_policy', 'moderate_transcript'):
            with self.subTest(failing_method=failing_method):
                job, backend = self.running(), self.backend()
                getattr(backend, failing_method).side_effect = RuntimeError('synthetic')
                await process(job, backend, SimpleNamespace(answer=AsyncMock()))
                self.assertEqual(store.get_material(self.ident, 101)['status'], 'review')
                backend.create_meeting_draft.assert_not_awaited()

    async def test_corrected_text_with_money_is_blocked_even_if_model_misses_it(self):
        job = checks.prepare(self.ident, 101, 'Цена 250 тысяч рублей.')
        checks.enqueue(job['id'], 101, 101)
        await process(checks.claim_next({101}), self.backend(), SimpleNamespace(answer=AsyncMock()))
        item = store.get_material(self.ident, 101)
        self.assertEqual(item['status'], 'review')
        self.assertNotIn('250 тысяч', item['checked_text'])

    async def test_interrupted_upload_keeps_checked_result_in_version_history(self):
        job, backend = self.running(), self.backend()
        backend.upload_to_nextcloud.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await process(job, backend, SimpleNamespace(answer=AsyncMock()))
        store.recover_interrupted_materials()
        saved = checks.get(job['id'], 101)
        self.assertIn('Текст готов к следующему этапу.', saved['result_text'])
        self.assertEqual(saved['state'], 'failed')
        self.assertEqual(store.get_material(self.ident, 101)['status'], 'review')
        self.assertEqual(checks.history(self.ident, 101)[0]['id'], job['id'])
        self.assertEqual(checks.history(self.ident, 202), [])
        backend.create_meeting_draft.assert_not_awaited()
