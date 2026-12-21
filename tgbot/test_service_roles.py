import asyncio
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, main
from unittest.mock import AsyncMock, Mock, patch
import workflow_store as store
from service_roles import CORE, TELEGRAM, worker_enabled, require_schema


class ServiceRoleTests(IsolatedAsyncioTestCase):
    async def test_real_startup_selects_owners_and_workers(self):
        import bot
        import identity, telegram_protocol_jobs, service_runtime, service_roles
        import bitrix_schedule, bitrix_self
        for role in ('core','telegram','summary','automatic','legacy'):
            with tempfile.TemporaryDirectory() as directory:
                with patch.dict(os.environ,{'REVIEW_DB_PATH':str(Path(directory)/'test.sqlite3'),
                    'BOT_TOKEN':'123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA','MEETINGBOT_ROLE':role,
                    'TELEMOST_SPOOL':directory,'WEB_STATE_PATH':directory},clear=True):
                    store.initialize()
                    seen=set()
                    async def supervise(worker,states):
                        seen.add(worker.name)
                        await asyncio.Event().wait()
                    async def wait(tasks,event):
                        self.assertNotIn(None,tasks)
                        await asyncio.sleep(.01)
                    transport=SimpleNamespace(session=SimpleNamespace(close=AsyncMock()),
                        set_my_commands=AsyncMock(),delete_my_commands=AsyncMock())
                    dispatcher=SimpleNamespace(include_router=Mock())
                    patches=[patch.object(bot,'allowed_user_ids',return_value=set()),
                        patch.object(bot,'initialize_review_store',wraps=store.initialize),
                        patch.object(identity,'initialize_key'),patch.object(identity,'verify_vault'),
                        patch.object(identity,'recover'),patch.object(store,'recover_interrupted_materials'),
                        patch.object(telegram_protocol_jobs,'recover'),patch.object(service_roles,'require_schema'),
                        patch.object(bot,'Bot',return_value=transport),patch.object(bot,'DurableDispatcher',return_value=dispatcher),
                        patch.object(bot,'configure_chat_menu',new=AsyncMock()),
                        patch.object(bot.telemost_jobs,'spool'),patch.object(bot.telemost_jobs,'initialize'),
                        patch.object(bot.telemost_schedule,'initialize'),patch.object(bitrix_schedule,'initialize'),
                        patch.object(bitrix_schedule,'enabled',return_value=True),patch.object(bitrix_self,'initialize'),
                        patch.object(service_runtime,'supervise',new=supervise),
                        patch.object(service_runtime,'wait_for_workers',new=wait)]
                    from contextlib import ExitStack
                    with ExitStack() as stack:
                        mocks=[stack.enter_context(p) for p in patches]
                        await bot.run()
                        expected=(CORE-{'zoom_results'} if role=='core' else TELEGRAM if role=='telegram' else {'summary_commands'} if role=='summary' else {'automatic_protocols'} if role=='automatic' else (CORE-{'zoom_results'})|TELEGRAM)|{'runtime_status'}
                        self.assertEqual(seen,expected)
                        self.assertEqual(mocks[1].call_count,0 if role in {'telegram','summary','automatic'} else 1)
                        self.assertEqual(mocks[4].call_count,1 if role in {'legacy','telegram'} else 0)
                        self.assertEqual(mocks[5].call_count,0 if role in {'telegram','summary','automatic'} else 1)
                        self.assertEqual(mocks[6].call_count,0 if role in {'telegram','summary','automatic'} else 1)
                        self.assertEqual(mocks[7].call_count,1 if role in {'telegram','summary','automatic'} else 0)
                        self.assertEqual(transport.set_my_commands.await_count,1 if role in {'legacy','telegram'} else 0)
                        transport.session.close.assert_awaited_once()

    def test_health_rejects_stale_status_and_wrong_role(self):
        from service_role_health import check
        snapshot={'pid':7,'updated':100,'workers':{n:{'state':'running'} for n in TELEGRAM|{'runtime_status'}}}
        check(snapshot,'telegram',105)
        with self.assertRaises(RuntimeError):check(snapshot,'telegram',130)
        snapshot['workers']['media_processing']={'state':'running'}
        with self.assertRaises(RuntimeError):check(snapshot,'telegram',105)

    def test_core_recovery_does_not_invalidate_other_process_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ,{'REVIEW_DB_PATH':str(Path(directory)/'test.sqlite3')},clear=True):
                store.initialize()
                with store._connect() as db:
                    db.execute("INSERT INTO object_actions(token,user_id,kind,resource_json,value_json,phase,created_at) VALUES('ongoing',101,'external','{}','{}','running',1)")
                    db.execute("INSERT INTO drafts(id,user_id,source_name,approved_text,created_at) VALUES('draft',101,'fixture','text',1)")
                    db.execute("INSERT INTO items(id,draft_id,kind,position,payload_json,status,updated_at) VALUES('item','draft','wiki',0,'{}','publishing',1)")
                store.recover_interrupted_materials(external_actions=False)
                with store._connect() as db:
                    self.assertEqual(db.execute("SELECT phase FROM object_actions WHERE token='ongoing'").fetchone()[0],'running')
                    self.assertEqual(db.execute("SELECT status FROM items WHERE id='item'").fetchone()[0],'publishing')
                store.recover_interrupted_materials()
                with store._connect() as db:
                    self.assertEqual(db.execute("SELECT phase FROM object_actions WHERE token='ongoing'").fetchone()[0],'attention')

    def test_role_contract_unknown_names_fail_closed(self):
        with self.assertRaises(ValueError):worker_enabled('core','new_unassigned_worker')
        with self.assertRaises(ValueError):worker_enabled('typo','telegram_polling')
        self.assertFalse(worker_enabled('core','telegram_polling'))
        self.assertFalse(worker_enabled('telegram','media_processing'))

    def test_schema_check_refuses_uninitialized_state(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ,{'REVIEW_DB_PATH':str(Path(directory)/'empty.sqlite3')},clear=True):
                with self.assertRaises(RuntimeError):require_schema()


if __name__=='__main__':main()
