import asyncio
import os
import tempfile
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, main
from unittest.mock import patch
import workflow_store as store
import web_commands as commands
import web_workflow as workflow
from bot_lock import exclusive_state


class SummaryPartitionTests(IsolatedAsyncioTestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        env=patch.dict(os.environ,{'REVIEW_DB_PATH':str(Path(temp.name)/'reviews.sqlite3'),'WEB_STATE_PATH':temp.name},clear=True)
        env.start();self.addCleanup(env.stop)
        store.initialize();commands.initialize()

    def enqueue(self,ident,action):commands.enqueue(ident,action,{'material_id':'m'})

    def material(self,nonce):
        with store._connect() as db:
            db.execute("""INSERT INTO materials(id,user_id,source_name,kind,status,checked_text,policy_hash,protocol_text,generation_state,generation_nonce,created_at,updated_at)
                VALUES('m',101,'fixture','meeting','passed','words','p','old protocol','generating',?,1,1)""",(nonce,))

    def test_consumers_claim_only_their_own_actions(self):
        self.enqueue('summary','regenerate');self.enqueue('light','people')
        self.assertEqual(commands.claim('commands')['id'],'light')
        self.assertEqual(commands.claim('summary')['id'],'summary')
        self.assertIsNone(commands.claim('commands'));self.assertIsNone(commands.claim('summary'))
        with self.assertRaises(ValueError):commands.claim('typo')

    def test_recovery_never_touches_neighbor_or_purge(self):
        self.enqueue('s','regenerate');self.enqueue('c','people');self.enqueue('p','purge')
        commands.claim('summary');commands.claim('commands')
        with commands.connect() as db:db.execute("UPDATE commands SET state='purge_running' WHERE id='p'")
        commands.recover('summary')
        self.assertEqual(commands.result('s')['state'],'error')
        self.assertEqual(commands.result('c')['state'],'running')
        self.assertEqual(commands.result('p')['state'],'purge_running')

    def test_core_restart_preserves_active_web_summary(self):
        self.material('web:summary:s')
        store.recover_interrupted_materials(external_actions=False)
        self.assertEqual(store.get_material('m',101)['generation_state'],'generating')

    def test_summary_restart_blocks_uncertain_request_preserving_old_protocol(self):
        self.enqueue('s','regenerate');commands.claim('summary');self.material('web:summary:s')
        workflow.recover_worker('summary')
        self.assertEqual(store.get_material('m',101)['generation_state'],'attention')
        self.assertEqual(store.get_material('m',101)['protocol_text'],'old protocol')
        self.assertIsNone(commands.claim('summary'))

    def test_cross_database_recovery_completes_after_partial_failure(self):
        self.enqueue('s','regenerate');commands.claim('summary');self.material('web:summary:s')
        commands.recover('summary')
        self.assertEqual(store.get_material('m',101)['generation_state'],'generating')
        workflow.recover_worker('summary');workflow.recover_worker('summary')
        self.assertEqual(store.get_material('m',101)['generation_state'],'attention')

    def test_recovery_does_not_change_successful_protocol(self):
        self.enqueue('s','regenerate');commands.claim('summary');self.material('web:summary:s')
        with store._connect() as db:db.execute("UPDATE materials SET generation_state='done' WHERE id='m'")
        workflow.recover_worker('summary')
        self.assertEqual(store.get_material('m',101)['generation_state'],'done')

    def test_new_role_excludes_duplicate_summary_consumers(self):
        path=store.database_path()
        with exclusive_state(path,role='core'),exclusive_state(path,role='telegram'),exclusive_state(path,role='summary'):
            with self.assertRaises(RuntimeError):
                with exclusive_state(path,role='summary'):pass
            with self.assertRaises(RuntimeError):
                with exclusive_state(path):pass

    async def test_light_command_finishes_while_model_request_waits(self):
        started,release,fast=asyncio.Event(),asyncio.Event(),asyncio.Event()
        async def execute(command):
            if command['action']=='regenerate':
                started.set();await release.wait()
            else:fast.set()
            return {'message':'synthetic'}
        self.enqueue('slow','regenerate')
        with patch.object(workflow,'execute',new=execute):
            tasks=[asyncio.create_task(workflow.serve('summary')),asyncio.create_task(workflow.serve('commands'))]
            try:
                await asyncio.wait_for(started.wait(),3)
                self.enqueue('fast','people')
                await asyncio.wait_for(fast.wait(),3)
                self.assertEqual(commands.result('fast')['state'],'done')
                self.assertEqual(commands.result('slow')['state'],'running')
                release.set()
                for _ in range(20):
                    if commands.result('slow')['state']=='done':break
                    await asyncio.sleep(.05)
                self.assertEqual(commands.result('slow')['state'],'done')
            finally:
                for task in tasks:task.cancel()
                await asyncio.gather(*tasks,return_exceptions=True)


if __name__=='__main__':main()
