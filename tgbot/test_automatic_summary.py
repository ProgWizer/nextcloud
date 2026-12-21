import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import automatic_summary as automatic
import media_jobs
import workflow_store as store


class AutomaticSummaryTests(IsolatedAsyncioTestCase):
    async def test_single_completed_uncertain_scan_flows_to_generation_once(self):
        from local_check import check_copy
        from moderation import ModerationResult, render_processed_copy
        checker=SimpleNamespace(fetch_policy=AsyncMock(return_value='policy'),
            moderate_transcript=AsyncMock(return_value=ModerationResult('review', (), 'p', 0.7)),
            unload_moderator=AsyncMock(),render_processed_copy=render_processed_copy)
        cleaned,result=await check_copy(checker,'Стоимость 250 рублей. Подготовить план.','fixture')
        ident=self.ready('single-pass',status=result.status)
        store.update_material(ident,101,checked_text=cleaned)
        with patch('identity.validate_current',new=AsyncMock()):
            await automatic.generate_ready(self.backend,None)
            await automatic.generate_ready(self.backend,None)
        checker.moderate_transcript.assert_awaited_once()
        self.backend.generate_protocol.assert_awaited_once()
        self.assertNotIn('250 рублей',self.backend.generate_protocol.await_args.args[0]['checked_text'])

    def setUp(self):
        temp=TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env=patch.dict(os.environ,{'REVIEW_DB_PATH':str(Path(temp.name)/'test.sqlite3'),
                                   'OPENAI_API_KEY':'synthetic-only'},clear=True)
        env.start(); self.addCleanup(env.stop)
        store.initialize()
        self.backend=SimpleNamespace(allowed_user_ids=lambda:{101},generate_protocol=AsyncMock())

    def ready(self,source='upload',status='passed',enroll=True):
        job,_=media_jobs.enqueue(101,submission_key=source,chat_id=101,file_id='fixture',file_size=10,
            source_name=source,kind='meeting',original_filename='fixture.wav',stamp='test',recording_target='fixture.wav')
        ident=job['material_id']
        store.update_material(ident,101,status=status,checked_text='Обычная встреча.',policy_hash='p',
                              raw_text='Обычная встреча.',cloud_saved=1,cloud_access=1)
        with store._connect() as db: db.execute("UPDATE media_jobs SET state='done' WHERE material_id=?",(ident,))
        if enroll: automatic.enroll(ident)
        return ident

    async def test_all_sources_generate_once_and_old_materials_are_not_replayed(self):
        for source in ('calendar','private-link','video','voice'): self.ready(source)
        self.ready('historical',enroll=False)
        with patch('identity.validate_current',new=AsyncMock()):
            await automatic.generate_ready(self.backend,None)
            await automatic.generate_ready(self.backend,None)
        self.assertEqual(self.backend.generate_protocol.await_count,4)

    async def test_incomplete_check_and_partial_capture_never_reach_external_model(self):
        self.ready('review',status='review')
        partial=self.ready('partial')
        with store._connect() as db: db.execute('UPDATE materials SET capture_partial=1 WHERE id=?',(partial,))
        with patch('identity.validate_current',new=AsyncMock()):
            await automatic.generate_ready(self.backend,None)
        self.backend.generate_protocol.assert_not_awaited()
