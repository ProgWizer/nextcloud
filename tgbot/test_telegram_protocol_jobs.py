import ast
import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, main
from unittest.mock import AsyncMock, patch
import workflow_store as store
import telegram_protocol_jobs as jobs
from service_recovery import recover_startup


class ProtocolQueueTests(IsolatedAsyncioTestCase):
    def setUp(self):
        temp=TemporaryDirectory();self.addCleanup(temp.cleanup)
        env=patch.dict(os.environ,{'REVIEW_DB_PATH':str(Path(temp.name)/'test.sqlite3')},clear=True)
        env.start();self.addCleanup(env.stop)
        store.initialize();jobs.initialize()
        with store._connect() as db:
            db.execute("""INSERT INTO materials(id,user_id,source_name,kind,status,checked_text,policy_hash,created_at,updated_at)
                VALUES('m',101,'fixture','meeting','passed','Test words','policy',1,1)""")
        self.item=store.get_material('m',101)
        self.version=store.generation_version(self.item)

    def enqueue(self):
        return jobs.enqueue('m',101,self.version,101)

    def receipt(self):
        with store._connect() as db:
            return dict(db.execute('SELECT * FROM telegram_protocol_jobs').fetchone())

    def test_concurrent_enqueue_commits_one_claim(self):
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda _:self.enqueue(),range(2)))
        self.assertEqual(sum(bool(result) for result in results),1)
        with store._connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM telegram_protocol_jobs').fetchone()[0],1)

    def test_failed_claim_rolls_back_receipt(self):
        import sqlite3
        with store._connect() as db:
            db.execute("CREATE TRIGGER reject_claim BEFORE UPDATE OF generation_state ON materials BEGIN SELECT RAISE(ABORT,'synthetic'); END")
        with self.assertRaises(sqlite3.IntegrityError):self.enqueue()
        with store._connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM telegram_protocol_jobs').fetchone()[0],0)
        self.assertEqual(store.get_material('m',101)['generation_state'],'ready')

    def test_owner_version_policy_guards(self):
        self.assertIsNone(jobs.enqueue('m',102,self.version,102))
        self.assertIsNone(jobs.enqueue('m',101,'stale',101))
        store.update_material('m',101,status='review')
        self.assertIsNone(self.enqueue())
        with store._connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM telegram_protocol_jobs').fetchone()[0],0)

    def test_enqueue_atomic_duplicate_claim_and_no_text_snapshot(self):
        self.assertTrue(self.enqueue())
        self.assertIsNone(self.enqueue())
        self.assertEqual(store.get_material('m',101)['generation_state'],'generating')
        job,item=jobs.claim_next({101})
        self.assertEqual(item['checked_text'],'Test words')
        self.assertIsNone(jobs.claim_next({101}))
        self.assertNotIn('Test words',str(job))

    def test_queued_survives_generic_recovery(self):
        self.enqueue()
        jobs.recover();store.recover_interrupted_materials()
        self.assertEqual(self.receipt()['state'],'queued')
        self.assertEqual(store.get_material('m',101)['generation_state'],'generating')
        self.assertIsNotNone(jobs.claim_next({101}))

    def test_running_never_replayed_after_restart(self):
        self.enqueue();jobs.claim_next({101})
        jobs.recover();store.recover_interrupted_materials()
        self.assertEqual(self.receipt()['state'],'attention')
        self.assertEqual(store.get_material('m',101)['generation_state'],'attention')
        self.assertIsNone(jobs.claim_next({101}))

    def test_completed_before_receipt_survives_restart(self):
        self.enqueue();jobs.claim_next({101})
        with store._connect() as db:db.execute("UPDATE materials SET generation_state='done',protocol_text='saved' WHERE id='m'")
        jobs.recover()
        self.assertEqual(self.receipt()['state'],'done')
        self.assertEqual(store.get_material('m',101)['protocol_text'],'saved')

    def test_changed_text_cancels_without_generation(self):
        self.enqueue()
        self.assertFalse(store.update_material('m',101,checked_text='Blocked edit'))
        with store._connect() as db:db.execute("UPDATE materials SET checked_text='Changed' WHERE id='m'")
        self.assertIsNone(jobs.claim_next({101}))
        self.assertEqual(self.receipt()['reason'],'source_changed')

    def test_revoked_access_cancels(self):
        self.enqueue()
        self.assertIsNone(jobs.claim_next(set()))
        self.assertEqual(self.receipt()['state'],'cancelled')

    def test_trash_blocks_generation(self):
        self.enqueue()
        self.assertIsNone(jobs.claim_next({101},{'m'}))
        self.assertEqual(self.receipt()['state'],'cancelled')

    def test_failure_does_not_overwrite_new_claim(self):
        self.enqueue();job,_=jobs.claim_next({101})
        with store._connect() as db:db.execute("UPDATE materials SET generation_nonce='other-claim' WHERE id='m'")
        jobs.recover()
        self.assertEqual(store.get_material('m',101)['generation_nonce'],'other-claim')
        self.assertEqual(store.get_material('m',101)['generation_state'],'generating')

    def test_auth_failure_preserves_existing_retry_token(self):
        self.enqueue();job,_=jobs.claim_next({101})
        store.generation_attention('m',101,failure_stage='openai_auth')
        nonce=store.get_material('m',101)['generation_nonce']
        jobs.finish(job)
        current=store.get_material('m',101)
        self.assertEqual(current['generation_nonce'],nonce)
        self.assertTrue(store.can_retry_generation(current))
        self.assertTrue(jobs.enqueue('m',101,store.generation_version(current),101))

    async def test_worker_uses_existing_generator_once_despite_notification_outage(self):
        self.enqueue()
        async def generate(item,channel):
            await channel.answer('progress')
            with store._connect() as db:db.execute("UPDATE materials SET generation_state='done',protocol_text='result' WHERE id='m'")
        backend=SimpleNamespace(allowed_user_ids=lambda:{101},generate_protocol=AsyncMock(side_effect=generate))
        bot=SimpleNamespace(send_message=AsyncMock(side_effect=ConnectionError('private')))
        with patch('identity.validate_current',new=AsyncMock()):
            self.assertTrue(await jobs.process_next(backend,bot))
            self.assertFalse(await jobs.process_next(backend,bot))
        backend.generate_protocol.assert_awaited_once()
        self.assertEqual(self.receipt()['state'],'done')

    async def test_cancellation_keeps_uncertain_receipt(self):
        self.enqueue()
        backend=SimpleNamespace(allowed_user_ids=lambda:{101},generate_protocol=AsyncMock(side_effect=asyncio.CancelledError()))
        with patch('identity.validate_current',new=AsyncMock()):
            with self.assertRaises(asyncio.CancelledError):await jobs.process_next(backend,None)
        self.assertEqual(self.receipt()['state'],'running')
        jobs.recover()
        self.assertEqual(self.receipt()['state'],'attention')

    def test_recovery_ownership(self):
        for role,expected in [('telegram',['identity']),('core',['protocol','material']),('legacy',['identity','protocol','material'])]:
            called=[]
            recover_startup(role,identity_recover=lambda:called.append('identity'),
                material_recover=lambda:called.append('material'),protocol_recover=lambda:called.append('protocol'))
            self.assertEqual(called,expected)
        with self.assertRaises(ValueError):
            recover_startup('typo',identity_recover=lambda:None,material_recover=lambda:None,protocol_recover=lambda:None)

    def test_callback_handoff_and_core_drain_wiring(self):
        tree=ast.parse(Path('/app/intake.py').read_text())
        callback=next(n for n in ast.walk(tree) if isinstance(n,ast.AsyncFunctionDef) and n.name=='approve_gpt_handler')
        calls=[ast.unparse(n.func) for n in ast.walk(callback) if isinstance(n,ast.Call)]
        self.assertIn('telegram_protocol_jobs.enqueue',calls)
        self.assertNotIn('generate_protocol',calls)
        self.assertNotIn('store.claim_generation',calls)
        tree=ast.parse(Path('/app/media_runner.py').read_text())
        self.assertTrue(any(isinstance(n,ast.Call) and ast.unparse(n.func)=='telegram_protocol_jobs.process_next' for n in ast.walk(tree)))


if __name__=='__main__':main()
