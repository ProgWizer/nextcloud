import asyncio
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot
import material_ui as ui
import workflow_store as store
from card_draft import draft_from_text
from review_ui import _item_text
import review_ui


class MaterialTests(unittest.TestCase):
    def test_generation_claim_does_not_scan_an_already_admitted_copy_again(self):
        ident = self.passed_material()
        store.update_material(ident, 101, checked_text='Архивная проверенная версия: 250 рублей.')
        item = store.get_material(ident, 101)
        with patch('monetary_redaction.money_spans', side_effect=AssertionError('Second scan')):
            self.assertIsNotNone(store.claim_generation(ident, 101, store.generation_version(item)))
            self.assertIsNone(store.claim_generation(ident, 101, store.generation_version(item)))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.env = patch.dict(os.environ,{'REVIEW_DB_PATH':str(Path(self.temp.name)/'state.sqlite3'),
                                         'ALLOWED_TELEGRAM_USER_IDS':'101'},clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        store.initialize()

    def passed_material(self):
        ident = store.create_material(101,'Синтетическая встреча','meeting')
        store.update_material(ident,101,status='passed',raw_text='исходник',checked_text='проверенная копия',policy_hash='policy-v1')
        return ident

    def test_old_database_migrates_without_losing_drafts(self):
        path = store.database_path()
        connection = sqlite3.connect(path)
        connection.execute('DROP TABLE materials')
        connection.execute('ALTER TABLE drafts DROP COLUMN source_kind')
        connection.execute('INSERT INTO drafts(id,user_id,source_name,approved_text,created_at) VALUES(?,?,?,?,?)',('old',101,'старый','текст',1))
        connection.commit()
        connection.close()
        store.initialize()
        self.assertEqual(store.recent_drafts(101)[0]['id'],'old')

    def test_owner_restart_and_single_generation_claim(self):
        ident = self.passed_material()
        self.assertIsNone(store.get_material(ident,202))
        store.initialize()
        item = store.get_material(ident,101)
        self.assertIsNone(store.claim_generation(ident,202,store.material_version(item)))
        self.assertIsNotNone(store.claim_generation(ident,101,store.material_version(item)))
        self.assertIsNone(store.claim_generation(ident,101,store.material_version(item)))
        store.recover_interrupted_materials()
        self.assertEqual(store.get_material(ident,101)['generation_state'],'attention')

    def test_rechecked_version_rejects_previous_confirmation(self):
        ident = self.passed_material()
        old = store.material_version(store.get_material(ident,101))
        store.update_material(ident,101,checked_text='новая проверенная копия',policy_hash='policy-v2')
        self.assertIsNone(store.claim_generation(ident,101,old))

    def test_checked_copy_cannot_change_during_an_approved_request(self):
        ident = self.passed_material()
        item = store.get_material(ident,101)
        self.assertIsNotNone(store.claim_generation(ident,101,store.material_version(item)))
        self.assertFalse(store.update_material(ident,101,checked_text='подменённый текст'))
        self.assertEqual(store.get_material(ident,101)['checked_text'],item['checked_text'])

    def test_upload_selection_survives_restart_but_expires_and_is_one_time(self):
        ident = store.save_pending_upload(101,'synthetic','test.ogg',10)
        store.initialize()
        self.assertIsNone(store.claim_pending_upload(ident,202))
        self.assertEqual(store.claim_pending_upload(ident,101)['file_id'],'synthetic')
        self.assertIsNone(store.claim_pending_upload(ident,101))
        expired = store.save_pending_upload(101,'synthetic','test.ogg',10)
        with sqlite3.connect(store.database_path()) as connection:
            connection.execute('UPDATE pending_uploads SET created_at=0 WHERE id=?',(expired,))
        connection.close()
        self.assertIsNone(store.claim_pending_upload(expired,101))

    def test_edit_saves_only_latest_owner_preview_once(self):
        ident = store.save_draft(101,'Сообщение','Баннер',draft_from_text('Баннер'),source_kind='text')
        item = store.list_items(ident,101)[0]
        store.set_edit_request(101,item['id'],'title')
        old = store.stage_edit_value(101,item['id'],'Первая версия')
        latest = store.stage_edit_value(101,item['id'],'Вторая версия')
        store.initialize()
        self.assertFalse(store.commit_edit(202,item['id'],latest))
        self.assertFalse(store.commit_edit(101,item['id'],old))
        self.assertEqual(store.get_item(item['id'],101)['payload']['title'],'Баннер')
        self.assertTrue(store.commit_edit(101,item['id'],latest))
        self.assertFalse(store.commit_edit(101,item['id'],latest))
        self.assertEqual(store.get_item(item['id'],101)['payload']['title'],'Вторая версия')

    def test_publication_rejects_payload_changed_during_preflight(self):
        ident = store.save_draft(101,'Сообщение','Баннер',draft_from_text('Баннер'),source_kind='text')
        item = store.list_items(ident,101)[0]
        store.change_payload(item['id'],101,{'description':'Изменено'})
        self.assertFalse(store.claim_publish(item['id'],101,expected_payload=item['payload']))

    def test_flagged_and_review_never_allow_generation(self):
        for status in ['flagged','review','failed','checking']:
            ident = self.passed_material()
            store.update_material(ident,101,status=status)
            item = store.get_material(ident,101)
            self.assertIsNone(store.claim_generation(ident,101,store.material_version(item)))

    def test_no_implicit_person_date_or_board(self):
        task = draft_from_text('Нужен баннер к следующему запуску.')['tasks'][0]
        self.assertIsNone(task['assignee'])
        self.assertIsNone(task['due_date'])
        self.assertIsNone(task['board'])
        explicit = draft_from_text('Подготовить баннер; доска: Маркетинг; исполнитель: Анна; срок: 2026-10-15')['tasks'][0]
        self.assertEqual(explicit['board'],'Маркетинг')
        self.assertEqual(explicit['assignee'],'Анна')
        self.assertEqual(explicit['due_date'],'2026-10-15')

    def test_text_citation_does_not_weaken_voice_or_meeting_validation(self):
        text = 'Подготовить баннер'
        ident = store.save_draft(101,'Сообщение',text,draft_from_text(text),source_kind='text')
        item = store.list_items(ident,101)[0]
        self.assertTrue(store.citation_valid(item))
        item['source_kind']='meeting'
        self.assertFalse(store.citation_valid(item))
        item['source_kind']='text'
        item['payload']['evidence_quote']='несуществующая цитата'
        self.assertFalse(store.citation_valid(item))

    def test_lossless_pagination_handles_long_lines(self):
        source = 'а'*5000+'\n'+'б'*4000+'\n<>&"'
        chunks = ui.pages(source)
        self.assertEqual(''.join(chunks),source)
        self.assertTrue(all(len(chunk)<=2800 for chunk in chunks))
        boundary = 'а'*2800+'\n'+'б'
        self.assertEqual(''.join(ui.pages(boundary)),boundary)
        self.assertTrue(all(len(chunk)<=2800 for chunk in ui.pages(boundary)))

    def test_card_screen_uses_names_and_hides_internal_identifiers(self):
        ident = store.save_draft(101,'Сообщение','Баннер',draft_from_text('Баннер'),source_kind='text')
        item = store.list_items(ident,101)[0]
        item['payload'].update(board_id=987654,stack_id=456789,board_title='Маркетинг',stack_title='В работе',assignee_name='Анна')
        shown = _item_text(item)
        self.assertIn('Доска: Маркетинг',shown)
        self.assertIn('Колонка: В работе',shown)
        self.assertNotIn('987654',shown)
        self.assertNotIn(item['id'],shown)


class IntakeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        env = patch.dict(os.environ,{'REVIEW_DB_PATH':str(Path(self.temp.name)/'state.sqlite3'),
                                     'ALLOWED_TELEGRAM_USER_IDS':'101'},clear=True)
        env.start()
        self.addCleanup(env.stop)
        store.initialize()
        bot.job_lock=asyncio.Lock()
        self.message=SimpleNamespace(from_user=SimpleNamespace(id=101),chat=SimpleNamespace(id=101,type='private'),message_id=1,
                                     date=datetime.now(timezone.utc),
                                     text='Подготовить баннер',answer=AsyncMock())

    async def test_stale_card_mode_does_not_create_tasks(self):
        store.set_input_mode(101,'card')
        with patch('bot.create_meeting_draft',new=AsyncMock()) as cloud, patch('bot.get_model',new=AsyncMock()) as model:
            await bot.text_handler(self.message)
        self.assertEqual(store.recent_materials(101), [])
        cloud.assert_not_awaited()
        model.assert_not_awaited()

    async def test_task_command_and_old_task_button_do_not_create_tasks(self):
        self.message.text = '/task Подготовить баннер'
        await bot.text_handler(self.message)
        ident, _ = store.admit_text(101, 'legacy-task', 'Подготовить баннер')
        old = SimpleNamespace(data=f't:card:{ident["id"]}', from_user=self.message.from_user,
                              message=self.message, answer=AsyncMock())
        handler = next(entry.callback for entry in bot.router.callback_query.handlers
                       if entry.callback.__name__ == 'text_card_callback')
        await handler(old)
        self.assertIsNone(store.get_material(ident['id'],101)['draft_id'])
        self.assertIn('недоступно', old.answer.await_args.args[0])

    async def test_recording_bot_ignores_old_card_mode_for_audio_upload(self):
        store.set_input_mode(101, 'card')
        self.message.caption = 'Телемост — Тестовый отдел — План недели'
        with patch.object(bot.media_runner, 'accept', new=AsyncMock()):
            await bot.media_handler(self.message, None, owner_id=101,
                                    attachment_override=('fake-recording', 'Запись.ogg', 50))
        material = store.recent_materials(101)[0]
        self.assertEqual(material['kind'], 'meeting')
        self.assertEqual(material['source_name'], self.message.caption)

    async def test_menu_clears_edit_instead_of_writing_menu_text_into_card(self):
        ident=store.save_draft(101,'Сообщение','Баннер',draft_from_text('Баннер'),source_kind='text')
        item=store.list_items(ident,101)[0]
        store.set_edit_request(101,item['id'],'title')
        self.message.text=ui.MATERIALS
        await bot.menu_handler(self.message)
        self.assertIsNone(store.get_edit_request(101))
        self.assertEqual(store.get_item(item['id'],101)['payload']['title'],'Баннер')

    async def test_stale_cloud_confirmation_does_not_send_any_text(self):
        ident=store.create_material(101,'Тест','meeting')
        store.update_material(ident,101,status='passed',checked_text='Текст',policy_hash='p')
        query=SimpleNamespace(from_user=SimpleNamespace(id=101),message=self.message,data=f'gpt:{ident}:stale',answer=AsyncMock())
        with patch.dict(os.environ,{'OPENAI_API_KEY':'synthetic-not-a-key'}),patch('bot.create_meeting_draft',new=AsyncMock()) as cloud:
            await bot.approve_gpt_handler(query)
        cloud.assert_not_awaited()

    async def test_cabinet_blocks_previously_issued_cloud_confirmation(self):
        ident = store.create_material(101, 'Тест', 'meeting')
        store.update_material(ident, 101, status='passed', checked_text='Текст', policy_hash='p')
        version = store.generation_version(store.get_material(ident, 101))
        query = SimpleNamespace(from_user=SimpleNamespace(id=101), message=self.message,
                                data=f'gpt:{ident}:{version}', answer=AsyncMock())
        with patch.dict(os.environ, {'OPENAI_API_KEY': 'fixture', 'MINIAPP_PUBLIC_URL': 'https://cabinet.example/miniapp/'}), \
             patch('bot.create_meeting_draft', new=AsyncMock()) as cloud:
            await bot.approve_gpt_handler(query)
        cloud.assert_not_awaited()
        self.assertEqual(store.get_material(ident, 101)['generation_state'], 'ready')
        self.assertIn('Создать суммаризацию', query.answer.await_args.args[0])

    async def test_paused_cabinet_and_old_local_button_offer_only_openai(self):
        ident = store.create_material(101, 'Test meeting', 'meeting')
        store.update_material(ident, 101, status='passed', checked_text='Checked text', policy_hash='fixture')
        item = store.get_material(ident, 101)
        with patch.dict(os.environ, {'OPENAI_API_KEY': 'fixture', 'MINIAPP_PAUSED': 'true'}):
            buttons = ui.material_buttons(item, details=True).inline_keyboard
            callbacks = {button.callback_data for row in buttons for button in row}
            self.assertIn(f'gpt2:{ident}:{store.generation_version(item)}', callbacks)
            self.assertNotIn(f'm:consent:{ident}', callbacks)
            self.assertNotIn(f'm:protocol:{ident}', callbacks)
            self.assertIn(f'gpt2:{ident}:{store.generation_version(item)}',
                          {button.callback_data for row in ui.material_buttons(item).inline_keyboard for button in row})
            self.message.edit_text = AsyncMock()
            query = SimpleNamespace(from_user=SimpleNamespace(id=101), message=self.message,
                                    data=f'm:protocol:{ident}', answer=AsyncMock())
            await ui.navigation_callback(query)
            self.assertIn('Создать суммаризацию', self.message.edit_text.await_args.args[0])
            self.assertEqual(store.get_material(ident, 101)['generation_state'], 'ready')

    async def test_pause_resets_global_and_personal_telegram_menu(self):
        client = SimpleNamespace(set_chat_menu_button=AsyncMock())
        with patch.dict(os.environ, {'MINIAPP_PAUSED': '1'}):
            await bot.configure_chat_menu(client, '', {202, 101})
        calls = client.set_chat_menu_button.await_args_list
        self.assertEqual([call.kwargs['chat_id'] for call in calls], [None, 101, 202])
        self.assertEqual([call.kwargs['menu_button'].type for call in calls], ['commands'] * 3)

    async def test_approved_generation_saves_result_and_double_click_does_not_resend(self):
        ident = store.create_material(101,'Тест','meeting')
        store.update_material(ident,101,status='passed',checked_text='Текст',policy_hash='p')
        version = store.material_version(store.get_material(ident,101))
        progress = SimpleNamespace(edit_text=AsyncMock(side_effect=RuntimeError('message is not modified')))
        self.message.answer.return_value = progress
        query = SimpleNamespace(from_user=SimpleNamespace(id=101),message=self.message,data=f'gpt2:{ident}:{version}',answer=AsyncMock())
        with patch.dict(os.environ,{'OPENAI_API_KEY':'synthetic-not-a-key'}), \
             patch('bot.create_meeting_draft',new=AsyncMock(return_value=({'tasks':[],'wiki_draft':{},'calendar_events':[]},{}))) as cloud, \
             patch('openai_pipeline.render_recording_summary',return_value='Синтетический протокол'):
            await asyncio.gather(bot.approve_gpt_handler(query),bot.approve_gpt_handler(query))
        cloud.assert_awaited_once_with('Текст', recorded_at=store.get_material(ident, 101)['created_at'])
        store.initialize()
        material = store.get_material(ident,101)
        self.assertEqual(material['generation_state'],'done')
        self.assertEqual(material['protocol_text'],'Синтетический протокол')

    async def test_editor_updates_owned_summary_and_rejects_stale_version(self):
        from local_protocol import version
        from protocol_edit import PREFIX, receive
        ident = store.create_material(101, 'Тест', 'meeting')
        original = 'Первый итог\n\nВторой итог'
        with store._connect() as db:
            db.execute("UPDATE materials SET status='passed',generation_state='done',protocol_text=? WHERE id=?",
                       (original, ident))
        mode = f'{PREFIX}{ident}:{version(original)}:0'
        store.set_input_mode(101, mode)
        with patch('protocol_storage.sync_one', new=AsyncMock(return_value=True)) as sync, \
             patch('material_ui.send_material', new=AsyncMock()):
            self.assertTrue(await receive(self.message, 'Новый итог'))
            store.set_input_mode(101, mode)
            self.assertTrue(await receive(self.message, 'Устаревшая правка'))
        sync.assert_awaited_once_with(ident, 101)
        self.assertEqual(store.get_material(ident, 101)['protocol_text'], 'Новый итог\n\nВторой итог')

    async def test_transcript_edit_queues_review_before_summarization(self):
        from local_protocol import version
        from protocol_edit import PREFIX, receive
        import material_checks

        ident = store.create_material(101, 'Тест', 'meeting')
        original = 'Старый фрагмент\n\nВторой фрагмент'
        store.update_material(ident, 101, status='passed', raw_text='Исходник',
                              checked_text=original, policy_hash='test')
        item = store.get_material(ident, 101)
        version_before = store.generation_version(item)
        callbacks = lambda details: {b.callback_data for row in ui.material_buttons(item, details=details).inline_keyboard for b in row}
        self.assertIn(f'm:edit-transcript:{ident}', callbacks(True))
        self.assertNotIn(f'm:edit-transcript:{ident}', callbacks(False))
        store.set_input_mode(101, f'{PREFIX}{ident}:{version(original)}:0:transcript')
        self.assertTrue(await receive(self.message, 'Новый фрагмент'))
        self.assertIsNone(store.claim_generation(ident, 101, version_before))
        self.assertEqual(store.get_material(ident, 101)['raw_text'], 'Исходник')
        job = material_checks.claim_next({101})
        self.assertEqual(job['candidate'], 'Новый фрагмент\n\nВторой фрагмент')

    async def test_previously_admitted_copy_does_not_request_a_second_check(self):
        ident = store.create_material(101,'Тест','meeting')
        text = 'Бюджет полмиллиона рублей.'
        store.update_material(ident,101,status='passed',checked_text=text,policy_hash='old-policy')
        version = store.generation_version(store.get_material(ident,101))
        query = SimpleNamespace(from_user=SimpleNamespace(id=101),message=self.message,
                                data=f'gpt2:{ident}:{version}',answer=AsyncMock())
        with patch.dict(os.environ,{'OPENAI_API_KEY':'fixture'}), \
             patch('bot.create_meeting_draft',new=AsyncMock(return_value=({'tasks':[], 'wiki_draft':{}, 'calendar_events':[]}, {}))) as cloud, \
             patch('openai_pipeline.render_recording_summary',return_value='Синтетический протокол'):
            await bot.approve_gpt_handler(query)
        cloud.assert_awaited_once()
        material = store.get_material(ident,101)
        self.assertEqual(material['checked_text'],text)
        self.assertEqual((material['status'],material['generation_state']),('passed','done'))
        self.assertNotIn('Проверить очищенный текст',
                      [button.text for row in ui.material_buttons(material).inline_keyboard for button in row])

    async def test_region_denial_is_persisted_and_confirmation_cannot_repeat(self):
        from openai_pipeline import UnsupportedOpenAIRegion

        ident = store.create_material(101,'Тест','meeting')
        store.update_material(ident,101,status='passed',raw_text='Исходник',checked_text='Копия',policy_hash='p')
        version = store.material_version(store.get_material(ident,101))
        progress = SimpleNamespace(edit_text=AsyncMock())
        self.message.answer.return_value = progress
        query = SimpleNamespace(from_user=SimpleNamespace(id=101),message=self.message,
                                data=f'gpt2:{ident}:{version}',answer=AsyncMock())
        with patch.dict(os.environ,{'OPENAI_API_KEY':'fixture'}), \
             patch('bot.create_meeting_draft',new=AsyncMock(side_effect=UnsupportedOpenAIRegion)) as cloud:
            await bot.approve_gpt_handler(query)
            await bot.approve_gpt_handler(query)
        cloud.assert_awaited_once_with('Копия', recorded_at=store.get_material(ident, 101)['created_at'])
        self.message.answer.assert_awaited_with(ui.PROTOCOL_REGION_UNAVAILABLE)
        material = store.get_material(ident,101)
        self.assertEqual((material['generation_state'],material['failure_stage']),('attention','openai_region'))
        self.assertIn(ui.PROTOCOL_REGION_UNAVAILABLE,ui.material_text(material))
        self.assertEqual(material['raw_text'],'Исходник')

        with patch.dict(os.environ,{'OPENAI_API_KEY':'fixture','OPENAI_EGRESS_PROXY_FILE':'/private/proxy.json'}), \
             patch('bot.create_meeting_draft',new=AsyncMock(side_effect=UnsupportedOpenAIRegion)) as cloud:
            self.assertIn('Создать суммаризацию',
                          [button.text for row in ui.material_buttons(material, details=True).inline_keyboard for button in row])
            await bot.approve_gpt_handler(query)
            cloud.assert_not_awaited()
            retry_version = store.generation_version(material)
            self.assertNotEqual(retry_version,version)
            query.data = f'gpt2:{ident}:{retry_version}'
            await bot.approve_gpt_handler(query)
            await bot.approve_gpt_handler(query)
            cloud.assert_awaited_once_with('Копия', recorded_at=store.get_material(ident, 101)['created_at'])
            current = store.get_material(ident,101)
            self.assertNotEqual(store.generation_version(current),retry_version)
            self.assertIsNotNone(store.claim_generation(ident,101,store.generation_version(current)))
            store.generation_attention(ident,101)
            self.assertFalse(store.can_retry_generation(store.get_material(ident,101)))

    async def test_reading_raw_text_does_not_replace_running_progress_message(self):
        ident = store.create_material(101,'Тест','meeting')
        store.update_material(ident,101,status='checking',raw_text='Синтетическая расшифровка')
        self.message.edit_text = AsyncMock()
        query = SimpleNamespace(from_user=SimpleNamespace(id=101),message=self.message,data=f'm:raw:{ident}',answer=AsyncMock())
        await ui.navigation_callback(query)
        self.message.edit_text.assert_not_awaited()
        self.message.answer.assert_awaited_once()
        self.assertIn('Синтетическая расшифровка', self.message.answer.await_args.args[0])
        self.message.answer.reset_mock()
        self.message.chat = SimpleNamespace(id=-50,type='group')
        query.data = f'm:view:{ident}:raw:0'
        await ui.navigation_callback(query)
        self.message.answer.assert_not_awaited()
        self.assertTrue(query.answer.await_args.kwargs['show_alert'])

    async def test_unconfirmed_edit_blocks_publication(self):
        ident = store.save_draft(101,'Сообщение','Баннер',draft_from_text('Баннер'),source_kind='text')
        item = store.list_items(ident,101)[0]
        store.set_edit_request(101,item['id'],'title')
        store.stage_edit_value(101,item['id'],'Новое название')
        query = SimpleNamespace(from_user=SimpleNamespace(id=101),message=self.message,data=f'r:publish:{item["id"]}',answer=AsyncMock())
        with patch('review_ui._preflight',new=AsyncMock()) as preflight, patch('review_ui.nc.create_card',new=AsyncMock()) as publish:
            await review_ui.publish_callback(query)
        preflight.assert_not_awaited()
        publish.assert_not_awaited()

    async def test_overlong_title_is_rejected_before_publication_can_be_claimed(self):
        ident = store.save_draft(101,'Сообщение','Баннер',draft_from_text('Баннер'),source_kind='text')
        item = store.list_items(ident,101)[0]
        store.set_edit_request(101,item['id'],'title')
        self.message.text = 'а'*256
        await review_ui.edited_text_handler(self.message)
        self.assertIsNone(store.get_edit_request(101)['confirmation_token'])
        self.assertEqual(store.get_item(item['id'],101)['payload']['title'],'Баннер')


if __name__=='__main__':
    unittest.main()
