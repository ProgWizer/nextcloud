import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import bot
import conference_import as imports
import identity
import media_jobs as jobs
import talk_recording_files as files
import workflow_store as store
import test_media_pipeline as fixtures


class DurableMediaTests(unittest.IsolatedAsyncioTestCase):
    download = fixtures.MediaPipelineTests.download
    upload = fixtures.MediaPipelineTests.upload
    moderate = fixtures.MediaPipelineTests.moderate
    send_document = fixtures.MediaPipelineTests.send_document
    submit = fixtures.MediaPipelineTests.submit

    async def asyncSetUp(self):
        await fixtures.MediaPipelineTests.asyncSetUp(self)
        self.message.chat = SimpleNamespace(id=101)
        self.message.message_id = 42
        self.status.message_id = 777
        self.telegram.send_message = AsyncMock(return_value=self.status)
        self.telegram.edit_message_text = AsyncMock()

    async def remote_download(self, name, destination, **kwargs):
        Path(destination).write_bytes(b'synthetic-only-media')

    async def test_talk_queue_uses_personal_source_in_the_regular_worker(self):
        job, _ = jobs.enqueue(101, submission_key='talk:synthetic', chat_id=101,
            file_id=imports.SOURCE, file_size=32, source_name='talk.ogg', kind='meeting',
            original_filename='talk.ogg', stamp='synthetic', recording_target='synthetic_talk.ogg')
        recorded = {'file_id': 99, 'etag': '"fixture"', 'size': 32}

        async def verify_source(queued):
            self.assertEqual(identity.actor_id(), 101)
            self.assertEqual(queued['material_id'], job['material_id'])
            return recorded

        async def download(source, destination):
            self.assertEqual(identity.actor_id(), 101)
            self.assertEqual(source, recorded)
            Path(destination).write_bytes(b'synthetic-only-media')

        with patch.object(imports, 'source', new=AsyncMock(side_effect=verify_source)), \
             patch.object(files, 'download', new=AsyncMock(side_effect=download)) as transfer:
            await bot.resume_media_jobs(self.telegram)
        transfer.assert_awaited_once()
        self.telegram.get_file.assert_not_awaited()
        bot.transcribe_file.assert_called_once()
        self.assertEqual(jobs.get(job['material_id'], 101)['state'], 'done')
        self.assertEqual(store.get_material(job['material_id'], 101)['recording_name'], 'synthetic_talk.ogg')

    async def test_media_intake_returns_while_other_job_holds_worker(self):
        await bot.job_lock.acquire()
        try:
            await asyncio.wait_for(bot.media_handler(self.message,self.telegram,selected_mode='meeting'),.5)
            self.assertEqual(jobs.get(store.recent_materials(101)[0]['id'],101)['state'],'queued')
            self.telegram.get_file.assert_not_awaited()
            bot.get_model.assert_not_awaited()
        finally:
            bot.job_lock.release()

    async def test_attached_audio_goes_directly_to_transcription_without_a_mode_question(self):
        self.message.audio = SimpleNamespace()
        await bot.media_handler(self.message, self.telegram)
        material = store.recent_materials(101)[0]
        self.assertEqual(material['kind'], 'meeting')
        self.assertEqual(jobs.get(material['id'], 101)['state'], 'queued')
        self.assertNotIn('голосовое поручение', self.message.answer.await_args.args[0])
        self.telegram.get_file.assert_not_awaited()

    async def test_expired_callback_does_not_lose_accepted_recording(self):
        await bot.media_handler(self.message,self.telegram)
        callback=self.message.answer.await_args.kwargs['reply_markup'].inline_keyboard[1][0].callback_data
        query=SimpleNamespace(from_user=SimpleNamespace(id=101),message=self.message,data=callback,
                              answer=AsyncMock(side_effect=RuntimeError('synthetic expired callback')))
        with self.assertLogs(level='WARNING'):
            await bot.upload_choice_callback(query,self.telegram)
        self.assertEqual(len(store.recent_materials(101)),1)
        self.assertEqual(jobs.get(store.recent_materials(101)[0]['id'],101)['state'],'queued')
        self.telegram.get_file.assert_not_awaited()

    async def resume(self):
        store.initialize()
        store.recover_interrupted_materials()
        with patch('bot.download_from_nextcloud_recording',new=AsyncMock(side_effect=self.remote_download)):
            await bot.resume_media_jobs(self.telegram)

    async def test_receipt_survives_crash_before_asr_and_keeps_voice_mode(self):
        bot.transcribe_file.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.submit(self.message,self.telegram,selected_mode='card')
        original = store.recent_materials(101)[0]
        job = jobs.get(original['id'],101)
        self.assertEqual(job['state'],'running')
        self.assertTrue(original['recording_name'])
        bot.transcribe_file.side_effect = None
        await self.resume()
        final = store.recent_materials(101)
        self.assertEqual(len(final),1)
        self.assertEqual(final[0]['id'],original['id'])
        self.assertEqual(final[0]['kind'],'voice_card')
        self.assertTrue(final[0]['draft_id'])
        self.assertEqual(final[0]['recording_name'],original['recording_name'])
        self.assertEqual(jobs.get(original['id'],101)['state'],'done')
        await bot.resume_media_jobs(self.telegram)
        self.telegram.get_file.assert_awaited_once()
        bot.create_meeting_draft.assert_not_awaited()

    async def test_transcript_checkpoint_skips_second_download_and_asr(self):
        bot.fetch_policy.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.submit(self.message,self.telegram,selected_mode='meeting')
        original = store.recent_materials(101)[0]
        self.assertTrue(original['raw_text'])
        self.assertTrue(jobs.get(original['id'],101)['transcript_json'])
        bot.fetch_policy.side_effect = None
        await self.resume()
        bot.transcribe_file.assert_called_once()
        await bot.resume_media_jobs(self.telegram)
        self.telegram.get_file.assert_awaited_once()
        final = store.get_material(original['id'],101)
        self.assertEqual(final['raw_text'],original['raw_text'])
        self.assertEqual(final['status'],'passed')
        self.assertTrue(final['checked_text'])

    async def test_final_checkpoint_does_not_repeat_moderation(self):
        save = bot.media_runner.save_local_card
        bot.media_runner.save_local_card = AsyncMock(side_effect=asyncio.CancelledError())
        try:
            with self.assertRaises(asyncio.CancelledError):
                await self.submit(self.message,self.telegram,selected_mode='card')
        finally:
            bot.media_runner.save_local_card = save
        material = store.recent_materials(101)[0]
        self.assertEqual(jobs.get(material['id'],101)['phase'],'finalizing')
        await self.resume()
        bot.moderate_transcript.assert_awaited_once()
        bot.transcribe_file.assert_called_once()
        self.assertTrue(store.get_material(material['id'],101)['draft_id'])

    async def test_crash_after_attaching_draft_does_not_duplicate_it(self):
        save = bot.media_runner.save_local_card
        async def attach_then_crash(*args,**kwargs):
            await save(*args,**kwargs)
            raise asyncio.CancelledError()
        bot.media_runner.save_local_card = attach_then_crash
        try:
            with self.assertRaises(asyncio.CancelledError):
                await self.submit(self.message,self.telegram,selected_mode='card')
        finally:
            bot.media_runner.save_local_card = save
        material = store.recent_materials(101)[0]
        draft_id = material['draft_id']
        self.assertTrue(draft_id)
        await self.resume()
        self.assertEqual(store.get_material(material['id'],101)['draft_id'],draft_id)
        self.assertEqual(len(store.recent_drafts(101)),1)
        self.assertTrue(store.citation_valid(store.list_items(draft_id,101)[0]))

    async def test_repeated_telegram_update_and_upload_choice_have_one_receipt(self):
        await self.submit(self.message,self.telegram)
        await self.submit(self.message,self.telegram)
        callback = self.message.answer.await_args.kwargs['reply_markup'].inline_keyboard[1][0].callback_data
        first = self.message.answer.await_args_list[-2].kwargs['reply_markup'].inline_keyboard[1][0].callback_data
        self.assertEqual(first,callback)
        query = SimpleNamespace(from_user=SimpleNamespace(id=101),message=self.message,data=callback,answer=AsyncMock())
        await bot.upload_choice_callback(query,self.telegram)
        await bot.upload_choice_callback(query,self.telegram)
        await self.submit(self.message,self.telegram)
        self.assertEqual(len(store.recent_materials(101)),1)
        await bot.resume_media_jobs(self.telegram)
        self.telegram.get_file.assert_awaited_once()

    async def test_owner_retry_keeps_material_and_cannot_repeat_finished_job(self):
        bot.transcribe_file.side_effect = RuntimeError('synthetic failure')
        with self.assertLogs(level='ERROR'):
            await self.submit(self.message,self.telegram,selected_mode='meeting')
        material = store.recent_materials(101)[0]
        self.assertTrue(jobs.can_retry(material['id'],101))
        self.assertFalse(jobs.retry(material['id'],202))
        self.assertFalse(jobs.get(material['id'],202))
        bot.transcribe_file.side_effect = None
        query = SimpleNamespace(from_user=SimpleNamespace(id=101),message=self.message,
                                data=f'm:retry:{material["id"]}',answer=AsyncMock())
        with patch('bot.download_from_nextcloud_recording',new=AsyncMock(side_effect=self.remote_download)):
            await bot.retry_media_handler(query,self.telegram)
            await bot.resume_media_jobs(self.telegram)
            await bot.retry_media_handler(query,self.telegram)
            await bot.resume_media_jobs(self.telegram)
        self.assertEqual(len(store.recent_materials(101)),1)
        self.assertEqual(bot.transcribe_file.call_count,2)
        self.assertEqual(jobs.get(material['id'],101)['state'],'done')

    async def test_revoked_owner_does_not_download_queued_recording(self):
        await bot.job_lock.acquire()
        task = asyncio.create_task(bot.media_handler(self.message,self.telegram,selected_mode='meeting'))
        for _ in range(5):
            await asyncio.sleep(0)
        material = store.recent_materials(101)[0]
        await task
        self.assertTrue(task.done())
        bot.job_lock.release()
        os.environ['ALLOWED_TELEGRAM_USER_IDS'] = '202'
        await self.resume()
        self.telegram.get_file.assert_not_awaited()
        self.assertEqual(jobs.get(material['id'],101)['state'],'paused')

    async def test_queue_is_fifo_and_downloads_one_recording_at_a_time(self):
        await bot.job_lock.acquire()
        tasks = []
        names = ['one.wav','two.wav','three.wav']
        for index,name in enumerate(names):
            message = SimpleNamespace(from_user=SimpleNamespace(id=101),chat=SimpleNamespace(id=101),
                                      document=None,message_id=50+index,answer=AsyncMock(return_value=self.status))
            tasks.append(asyncio.create_task(bot.media_handler(message,self.telegram,
                attachment_override=(f'file-{index}',name,20),selected_mode='meeting')))
            for _ in range(3):
                await asyncio.sleep(0)
        self.assertEqual(len(store.recent_materials(101)),3)
        self.telegram.get_file.assert_not_awaited()
        seen = []
        def transcribe(model,source):
            seen.append(Path(source).name)
            return [self.segment],self.info
        bot.transcribe_file.side_effect = transcribe
        bot.job_lock.release()
        await asyncio.gather(*tasks)
        await bot.resume_media_jobs(self.telegram)
        self.assertEqual(seen,names)
        self.assertEqual(self.telegram.get_file.await_count,3)
        self.assertTrue(all(item['status']=='passed' for item in store.recent_materials(101)))

    async def test_progress_failure_does_not_discard_completed_material(self):
        self.message.answer.side_effect = RuntimeError('synthetic Telegram outage')
        with self.assertLogs(level='WARNING'):
            await self.submit(self.message,self.telegram,selected_mode='meeting')
        material = store.recent_materials(101)[0]
        self.assertEqual(material['status'],'passed')
        self.assertTrue(material['raw_text'])
        self.assertEqual(jobs.get(material['id'],101)['state'],'done')

    async def test_restart_never_repeats_generation_or_uncertain_publication(self):
        await self.submit(self.message,self.telegram,selected_mode='card')
        material = store.recent_materials(101)[0]
        item = store.list_items(material['draft_id'],101)[0]
        self.assertTrue(store.claim_publish(item['id'],101))
        store.update_material(material['id'],101,status='passed',checked_text='synthetic checked',policy_hash='p')
        current = store.get_material(material['id'],101)
        self.assertIsNotNone(store.claim_generation(material['id'],101,store.material_version(current)))
        await self.resume()
        current = store.get_material(material['id'],101)
        self.assertEqual(current['generation_state'],'attention')
        self.assertEqual(store.get_item(item['id'],101)['status'],'attention')
        self.assertIsNone(store.claim_generation(material['id'],101,store.material_version(current)))
        self.assertFalse(store.claim_publish(item['id'],101))
        bot.create_meeting_draft.assert_not_awaited()

    async def test_legacy_interrupted_material_keeps_its_existing_transcript(self):
        ident = store.create_material(101,'legacy.wav','meeting')
        store.update_material(ident,101,status='checking',raw_text='synthetic legacy transcript')
        await self.resume()
        material = store.get_material(ident,101)
        self.assertEqual(material['status'],'failed')
        self.assertEqual(material['raw_text'],'synthetic legacy transcript')
        self.telegram.get_file.assert_not_awaited()

    async def test_full_queue_does_not_consume_a_pending_choice(self):
        os.environ['MAX_PENDING_MEDIA_PER_USER'] = '0'
        await self.submit(self.message,self.telegram)
        callback = self.message.answer.await_args.kwargs['reply_markup'].inline_keyboard[1][0].callback_data
        query = SimpleNamespace(from_user=SimpleNamespace(id=101),message=self.message,data=callback,answer=AsyncMock())
        await bot.upload_choice_callback(query,self.telegram)
        self.assertIsNotNone(jobs.pending_upload(callback.split(':')[2],101))
        self.assertEqual(store.recent_materials(101),[])
        self.telegram.get_file.assert_not_awaited()

    async def test_restart_budget_stops_automatic_local_retry(self):
        os.environ['MAX_MEDIA_RESUME_ATTEMPTS'] = '1'
        bot.transcribe_file.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.submit(self.message,self.telegram,selected_mode='meeting')
        material = store.recent_materials(101)[0]
        await self.resume()
        self.assertEqual(jobs.get(material['id'],101)['state'],'failed')
        self.assertTrue(jobs.can_retry(material['id'],101))
        bot.transcribe_file.assert_called_once()

    async def test_unicode_names_leave_space_for_persisted_source_prefix(self):
        name = bot.safe_filename('Совещание' * 40 + '.wav')
        stem = bot.safe_stem('日本語' * 80 + '.wav')
        self.assertTrue(name.endswith('.wav'))
        self.assertLessEqual(len(('2026-10-11_12-00-00_abcdef_' + name).encode('utf-8')),255)
        self.assertLessEqual(len(('2026-10-11_12-00-00_abcdef_' + stem + '.checked.md').encode('utf-8')),255)


if __name__=='__main__':
    unittest.main()
