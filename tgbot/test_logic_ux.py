"""Regression scenarios from the owner's October 10 screenshots; synthetic only."""
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from card_draft import draft_from_text
import identity
import material_ui as ui
import nextcloud_objects as nc
import review_ui as review
import workflow_store as store


class LogicUXTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.env = patch.dict(os.environ, {'REVIEW_DB_PATH': str(Path(self.temp.name) / 'state.sqlite3'),
            'ALLOWED_TELEGRAM_USER_IDS': '101', 'NEXTCLOUD_PUBLIC_URL': 'http://nextcloud.example',
            'OPENAI_API_KEY': 'synthetic-only', 'MEETING_TIMEZONE': 'Europe/Moscow'}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        store.initialize()

    def task(self, text):
        ident = store.save_draft(101, 'Поручение', text, draft_from_text(text), source_kind='text')
        return store.list_items(ident, 101)[0]

    def wiki(self):
        ident = store.save_draft(101, 'test.md', 'Синтетическая расшифровка',
            {'tasks': [], 'wiki_draft': {'title': 'Статья', 'body': 'Синтетическая статья'}, 'calendar_events': []})
        return store.list_items(ident, 101)[0]

    def query(self, data, user=101):
        return SimpleNamespace(data=data, from_user=SimpleNamespace(id=user), answer=AsyncMock(), bot=AsyncMock(),
            message=SimpleNamespace(answer=AsyncMock(), edit_text=AsyncMock(), answer_document=AsyncMock(),
                                    chat=SimpleNamespace(type='private', id=user)))

    async def test_deadline_from_help_example_and_russian_formats(self):
        for value in ['2026-10-15.', '15.10.2026.', '15 октября 2026.', '2026-10-15T18:00+03:00.']:
            with self.subTest(value=value):
                task = draft_from_text('Маркетинг; исполнитель: Анна; срок: ' + value)['tasks'][0]
                self.assertTrue(task['due_date'].startswith('2026-10-15'))
                self.assertIsNone(task['due_date_error'])
        self.assertTrue(draft_from_text('Баннер; срок: завтра')['tasks'][0]['due_date'])
        self.assertEqual(draft_from_text('Баннер; срок: 2026-10-15; заметка: запуск')['tasks'][0]['due_date'], '2026-10-15')

    async def test_spoken_explicit_fields_and_absent_fields(self):
        task = draft_from_text('Подготовить баннер. Исполнитель: Анна. Срок: 2026-10-15.')['tasks'][0]
        self.assertEqual(task['title'], 'Подготовить баннер')
        self.assertEqual(task['assignee'], 'Анна')
        self.assertEqual(task['due_date'], '2026-10-15')
        unlabelled = draft_from_text('Анна обсуждала маркетинг 15 октября.')['tasks'][0]
        self.assertIsNone(unlabelled['assignee'])
        self.assertIsNone(unlabelled['due_date'])

    async def test_inline_fields_and_plain_hour_are_preserved(self):
        reference = datetime(2026, 11, 9, 10, tzinfo=timezone.utc)
        text = 'Подготовить тестовый отчёт срок 10.11.2026 исполнитель минион доска qwe'
        task = draft_from_text(text, reference=reference)['tasks'][0]
        self.assertEqual((task['due_date'], task['assignee'], task['board']), ('2026-11-10', 'минион', 'qwe'))
        users = [{'uid': 'minion', 'displayname': 'minion'}]
        self.assertEqual(review._board_person(users, task['assignee'])['uid'], 'minion')
        for deadline, expected in [('до 11', '2026-11-09T11:00:00+03:00'),
                                   ('до 11 21 декабря', '2026-12-21T11:00:00+03:00'),
                                   ('до 11:00 вечера 21 декабря', '2026-12-21T23:00:00+03:00')]:
            with self.subTest(deadline=deadline):
                task = draft_from_text('Сдать сайт ' + deadline, reference=reference)['tasks'][0]
                self.assertEqual(task['due_date'], expected)
        self.assertIsNone(draft_from_text('Пригласить до 11 человек', reference=reference)['tasks'][0]['due_date'])

    async def test_unresolved_assignee_can_be_left_unassigned(self):
        item = self.task('Сдать сайт; исполнитель: Саша')
        store.change_payload(item['id'], 101, {'board_id': 1, 'stack_id': 2})
        query = self.query(f'r:publish:{item["id"]}')
        with patch.object(nc, 'list_board_users', new=AsyncMock(return_value=[])):
            await review.publish_callback(query)
        keyboard = query.message.answer.await_args.kwargs['reply_markup']
        buttons = {button.text: button for row in keyboard.inline_keyboard for button in row}
        self.assertNotIn('Имя в описании', buttons)
        await review.user_callback(self.query(f'r:user:{item["id"]}:keep'))
        self.assertFalse(store.get_item(item['id'], 101)['payload']['assignee_resolved'])
        await review.user_callback(self.query(buttons['Без исполнителя'].callback_data))
        chosen = store.get_item(item['id'], 101)
        self.assertIsNone(chosen['payload']['assignee_custom'])
        self.assertTrue(chosen['payload']['assignee_resolved'])
        self.assertIsNone(chosen['payload']['assignee_uid'])

    async def test_people_directory_respects_board_membership_and_ambiguous_names(self):
        directory = {'worker': {'саша', 'александр', 'иванов'},
                     'first': {'дима', 'петров'}, 'second': {'дима', 'сидоров'}}
        users = [{'uid': 'worker', 'displayname': 'Worker'}, {'uid': 'first', 'displayname': 'First'}]
        with patch.object(review, '_people_aliases', return_value=directory):
            self.assertEqual(review._board_person(users, 'Саша Иванов')['uid'], 'worker')
            self.assertEqual(review._board_person(users, 'Дима Петров')['uid'], 'first')
            self.assertIsNone(review._board_person(users, 'Дима'))
            self.assertIsNone(review._board_person(users, 'Сидоров'))

    async def test_rejection_refreshes_list_and_hides_rejected_item(self):
        text = 'Сдать сайт'
        draft = draft_from_text(text)
        draft['tasks'].append({**draft['tasks'][0], 'title': 'Проверить сайт'})
        ident = store.save_draft(101, 'Поручение', text, draft)
        first, second = store.list_items(ident, 101)
        query = self.query(f'r:reject:{first["id"]}')
        await review.reject_callback(query)
        notice = query.message.edit_text.await_args
        self.assertIn('Предложения к проверке: 1', notice.args[0])
        buttons = [button for row in notice.kwargs['reply_markup'].inline_keyboard for button in row]
        self.assertNotIn(f'r:item:{first["id"]}', {button.callback_data for button in buttons})
        self.assertTrue(any(button.callback_data == f'r:item:{second["id"]}' and
                            button.text.startswith('(К проверке)') for button in buttons))

    async def test_spoken_fields_are_prefilled_and_checked_against_deck(self):
        text = ('Подготовить график до двенадцатого ноября 2026 года в пятнадцать часов. '
                'Ответственная Анна. Проект «Поставки». Колонка «На неделе». '
                'Контролирующий Пётр Сидоров. Ожидаемый результат График согласован.')
        item = self.task(text)
        self.assertEqual(item['payload']['title'], 'Подготовить график')
        self.assertEqual(item['payload']['due_date'], '2026-11-12T15:00:00+03:00')
        self.assertEqual(item['payload']['task_result'], 'График согласован')
        with patch.object(nc, 'list_boards', new=AsyncMock(return_value=[{'id': 8, 'title': 'Поставки'}])), \
             patch.object(nc, 'list_stacks', new=AsyncMock(return_value=[{'id': 9, 'title': 'На неделе'}])), \
             patch.object(nc, 'list_board_users', new=AsyncMock(return_value=[
                 {'uid': 'worker', 'displayname': 'Анна Иванова'}, {'uid': 'checker', 'displayname': 'Петр Сидоров'}])):
            payload = (await review._resolve_assignee(item, 101))['payload']
        self.assertEqual((payload['board_id'], payload['stack_id'], payload['assignee_uid']), (8, 9, 'worker'))
        self.assertEqual(payload['controllers'][0]['uid'], 'checker')
        self.assertTrue(payload['controllers_confirmed'])

    async def test_two_spoken_deadlines_require_review(self):
        text = 'Подготовить график до 12 ноября 2026. Или до 13 ноября 2026.'
        payload = self.task(text)['payload']
        self.assertIsNone(payload['due_date'])
        self.assertIn('разные сроки', payload['due_date_error'])

    async def test_dictated_backlog_selects_the_matching_column_on_the_requested_board(self):
        text = 'На доске бот-тест нужно сделать задачу, которая будет лежать в бэклоге.'
        item = self.task(text)
        self.assertEqual((item['payload']['board'], item['payload']['stack']), ('бот-тест', 'Бэклог'))
        with patch.object(nc, 'list_boards', new=AsyncMock(return_value=[{'id': 22, 'title': 'qwe'}, {'id': 23, 'title': 'БотТест'}])), \
             patch.object(nc, 'list_stacks', new=AsyncMock(return_value=[{'id': 103, 'title': 'Сделать'}, {'id': 104, 'title': 'бэклог'}])) as stacks:
            resolved = await review._resolve_assignee(item, 101)
        stacks.assert_awaited_once_with(23)
        self.assertEqual((resolved['payload']['board_id'], resolved['payload']['stack_id']), (23, 104))
        another = self.task(text)
        with patch.object(nc, 'list_boards', new=AsyncMock(return_value=[{'id': 22, 'title': 'qwe'}])), \
             patch.object(nc, 'list_stacks', new=AsyncMock()) as stacks:
            resolved = await review._resolve_assignee(another, 101)
        stacks.assert_not_awaited()
        self.assertIsNone(resolved['payload']['board_id'])

    async def test_older_voice_draft_recovers_clear_fields_and_keeps_manual_choice(self):
        text = ('Подготовить график. Исполнитель этой задачи Анна Иванова. '
                'Срок выполнения: 12 ноября 2026 г. Ответственный Пётр.')
        old = {'tasks': [{'title': 'График', 'description': text, 'draft_origin': 'local'}]}
        draft = store.save_draft(101, 'Голосовое поручение', text, old, source_kind='voice')
        item = store.list_items(draft, 101)[0]
        payload = (await review._resolve_assignee(item, 101))['payload']
        self.assertEqual(payload['assignee'], 'Анна Иванова')
        self.assertEqual(payload['due_date'], '2026-11-12')
        self.assertFalse(payload['assignee_resolved'])
        draft = store.save_draft(101, 'Голосовое поручение', text, old, source_kind='voice')
        item = store.list_items(draft, 101)[0]
        store.change_payload(item['id'], 101, {'due_date': None, 'assignee_name': None, 'assignee_resolved': True})
        payload = (await review._resolve_assignee(store.get_item(item['id'], 101), 101))['payload']
        self.assertIsNone(payload['due_date'])
        self.assertNotIn('assignee', payload)

    async def test_bad_or_conflicting_explicit_date_requires_resolution(self):
        for text in ['Баннер; срок: 31.02.2026', 'Баннер; срок: 2026-10-15; срок: 2026-10-20', 'Баннер; срок:']:
            with self.subTest(text=text):
                item = self.task(text)
                self.assertTrue(item['payload']['due_date_error'])
                self.assertIsNone(item['payload']['due_date'])
                self.assertIn('Без срока', await review._preflight(item))
                await review.date_callback(self.query(f'r:date:{item["id"]}:none'))
                updated = store.get_item(item['id'], 101)
                self.assertIsNone(updated['payload']['due_date_error'])
                self.assertNotIn('не распознан', review._item_text(updated))

    async def test_quick_date_clears_warning_and_created_card_has_no_instructions(self):
        item = self.task('Баннер; срок: некорректная дата')
        await review.date_callback(self.query(f'r:date:{item["id"]}:2026-10-15'))
        changed = store.get_item(item['id'], 101)
        self.assertIsNone(changed['payload']['due_date_error'])
        self.assertNotIn('Уточните дату', review._item_text(changed))
        store.claim_publish(item['id'], 101)
        store.complete_publish(item['id'], 'http://nextcloud.example/card/1')
        self.assertNotIn('Уточнить:', review._item_text(store.get_item(item['id'], 101)))

    async def test_legacy_lost_date_requires_confirmation_but_explicit_removal_is_kept(self):
        item = self.task('Баннер; срок: 2026-10-15.')
        item['payload'].update(due_date=None)
        for name in ['draft_origin','due_date_error','due_date_input','due_date_origin']:
            item['payload'].pop(name, None)
        self.assertIn('Подтвердите дату', await review._preflight(item))
        item['payload']['due_date_origin'] = 'user'
        self.assertIsNone(review._task_date_error(item))

    async def test_user_choice_survives_reorder_and_owner_cannot_be_spoofed(self):
        item = self.task('Баннер; исполнитель: Анна')
        store.change_payload(item['id'], 101, {'board_id': 1, 'stack_id': 2})
        users = [{'uid': 'anna', 'displayname': 'Анна'}, {'uid': 'admin', 'displayname': 'admin'}]
        pick = self.query(f'r:users:{item["id"]}')
        with patch.object(nc, 'list_board_users', new=AsyncMock(return_value=users)):
            await review.users_callback(pick)
        button = pick.message.answer.await_args.kwargs['reply_markup'].inline_keyboard[0][0]
        with patch.object(nc, 'list_board_users', new=AsyncMock(return_value=list(reversed(users)))):
            await review.user_callback(self.query(button.callback_data, user=202))
            store.initialize()
            await review.user_callback(self.query(button.callback_data))
        self.assertEqual(store.get_item(item['id'], 101)['payload']['assignee_uid'], 'anna')
        self.assertLessEqual(len(button.callback_data.encode()), 64)

    async def test_calendar_choice_survives_reorder(self):
        ident = store.save_draft(101, 'test.md', 'Синтетическая встреча', {'tasks': [], 'wiki_draft': {},
            'calendar_events': [{'title': 'Встреча'}]})
        item = store.list_items(ident, 101)[0]
        calendars = [{'url_path': '/cal/a/', 'name': 'А'}, {'url_path': '/cal/b/', 'name': 'Б'}]
        pick = self.query(f'r:calendars:{item["id"]}')
        with patch.object(nc, 'list_calendars', new=AsyncMock(return_value=calendars)):
            await review.calendars_callback(pick)
        button = pick.message.answer.await_args.kwargs['reply_markup'].inline_keyboard[0][0]
        with patch.object(nc, 'list_calendars', new=AsyncMock(return_value=list(reversed(calendars)))):
            await review.calendar_callback(self.query(button.callback_data))
        self.assertEqual(store.get_item(item['id'], 101)['payload']['calendar_url'], '/cal/a/')

    async def test_reselecting_same_board_preserves_manual_assignee(self):
        item = self.task('Баннер; исполнитель: Анна')
        store.change_payload(item['id'], 101, {'board_id': 1, 'stack_id': 2, 'assignee_custom': 'Анна', 'assignee_resolved': True})
        with patch.object(nc, 'list_boards', new=AsyncMock(return_value=[{'id': 1, 'title': 'Маркетинг'}])), \
             patch.object(nc, 'list_stacks', new=AsyncMock(return_value=[{'id': 2, 'title': 'Новое'}])):
            await review.board_callback(self.query(f'r:board:{item["id"]}:1'))
        changed = store.get_item(item['id'], 101)['payload']
        self.assertEqual(changed['assignee_custom'], 'Анна')
        self.assertEqual(changed['stack_id'], 2)

    async def test_pending_saving_blocks_protocol_and_preserves_progress(self):
        ident = store.create_material(101, 'test.wav', 'meeting')
        for status in ['checking', 'saving']:
            store.update_material(ident, 101, status=status, raw_text='исходник', checked_text='копия', policy_hash='p1')
            item = store.get_material(ident, 101)
            self.assertIn('появится', ui.material_text(item))
            self.assertNotIn('не подтверждено', ui.material_text(item))
            self.assertIsNone(store.claim_generation(ident, 101, store.material_version(item)))
            query = self.query(f'm:files:{ident}')
            await ui.navigation_callback(query)
            query.message.edit_text.assert_not_awaited()
            query.message.answer.assert_awaited_once()

    async def test_unavailable_nextcloud_browser_links_keep_private_download_choices(self):
        ident = store.create_material(101, 'test.wav', 'meeting')
        store.update_material(ident, 101, status='passed', recording_name='saved.wav',
                              raw_text='исходник', checked_text='копия')
        source = {'label': 'Оригинальная запись', 'folder': 'Записи встреч',
                  'message': 'Сохранено в Nextcloud.', 'url': 'https://nextcloud.example/files/1'}
        with patch.dict(os.environ, {'NEXTCLOUD_BROWSER_FILE_LINKS': '0'}), \
             patch.object(nc, 'material_sources', new=AsyncMock(return_value=[source])):
            query = self.query(f'm:sources:{ident}')
            await ui.navigation_callback(query)
        screen = query.message.edit_text.await_args
        self.assertIn('Сохранено в Nextcloud.', screen.args[0])
        buttons = [entry for row in screen.kwargs['reply_markup'].inline_keyboard for entry in row]
        self.assertFalse(any(entry.url for entry in buttons))
        self.assertEqual(buttons[0].callback_data, f'm:files:{ident}')
        query = self.query(buttons[0].callback_data)
        await ui.navigation_callback(query)
        screen = query.message.edit_text.await_args
        self.assertIn('сохранён в Telegram', screen.args[0])
        buttons = [entry.callback_data for row in screen.kwargs['reply_markup'].inline_keyboard for entry in row]
        self.assertEqual(buttons[:3], [f'm:download:{ident}:{key}' for key in ('recording', 'raw', 'checked')])

    async def test_original_download_uses_owner_account_and_private_chat(self):
        ident = store.create_material(101, 'test.wav', 'meeting')
        store.update_material(ident, 101, recording_name='saved.wav')
        callback = f'm:download:{ident}:recording'
        owner = self.query(callback)
        group = self.query(callback)
        group.message.chat.type = 'group'
        other = self.query(callback, user=202)

        async def download(name, destination):
            self.assertEqual((name, identity.actor_id()), ('saved.wav', 101))
            destination.write_bytes(b'control recording')

        async def send(method, **kwargs):
            self.assertEqual(method.chat_id, 101)
            document = method.document
            self.assertEqual(document.filename, 'saved.wav')
            self.assertEqual(Path(document.path).read_bytes(), b'control recording')

        owner.bot.side_effect = send
        with patch.dict(os.environ, {'ALLOWED_TELEGRAM_USER_IDS': '101,202'}), \
             patch.object(nc, 'download_recording', new=AsyncMock(side_effect=download)) as request:
            await ui.navigation_callback(group)
            await ui.navigation_callback(other)
            request.assert_not_awaited()
            await ui.navigation_callback(owner)
        group.bot.assert_not_awaited()
        other.bot.assert_not_awaited()
        owner.bot.assert_awaited_once()
        self.assertFalse(request.await_args.args[1].exists())

    async def test_unsaved_original_can_be_returned_from_owners_private_telegram_upload(self):
        import media_jobs

        content = b'original fixture'
        job, _ = media_jobs.enqueue(101,submission_key='telegram:101:101:1',chat_id=101,
            file_id='fixture-id',file_size=len(content),source_name='fixture.wav',kind='meeting',
            original_filename='fixture.wav',stamp='fixture',recording_target='target.wav')
        ident = job['material_id']
        media_jobs.finish(media_jobs.claim_next({101}),'review')
        store.update_material(ident,101,raw_text='Синтетическая расшифровка')

        menu = self.query(f'm:files:{ident}')
        await ui.navigation_callback(menu)
        button = menu.message.edit_text.await_args.kwargs['reply_markup'].inline_keyboard[0][0]
        self.assertEqual(button.text,'Оригинальная запись из Telegram')
        owner = self.query(button.callback_data)
        owner.bot.get_file.return_value = SimpleNamespace(file_path='fixture.local',file_size=len(content))

        async def receive(path, *, destination, timeout):
            self.assertEqual(path,'fixture.local')
            destination.write_bytes(content)

        async def send(method, **kwargs):
            self.assertEqual(method.chat_id,101)
            self.assertEqual(method.document.filename,'fixture.wav')
            self.assertEqual(Path(method.document.path).read_bytes(),content)

        owner.bot.download_file.side_effect = receive
        owner.bot.side_effect = send
        group = self.query(button.callback_data)
        group.message.chat.type = 'group'
        other = self.query(button.callback_data,user=202)
        with patch.dict(os.environ,{'ALLOWED_TELEGRAM_USER_IDS':'101,202'}), \
             patch.object(nc,'download_recording',new=AsyncMock()) as cloud:
            await ui.navigation_callback(group)
            await ui.navigation_callback(other)
            await ui.navigation_callback(owner)
        cloud.assert_not_awaited()
        group.bot.get_file.assert_not_awaited()
        other.bot.get_file.assert_not_awaited()
        owner.bot.get_file.assert_awaited_once_with('fixture-id')
        owner.bot.assert_awaited_once()
        self.assertFalse(owner.bot.download_file.await_args.kwargs['destination'].exists())
        self.assertFalse(store.get_material(ident,101)['recording_name'])

    async def test_original_download_does_not_reuse_imported_or_incomplete_files(self):
        import media_jobs

        for key, chat, done in [('zoom:fixture',101,True),('telegram:101:-100:2',-100,True),('telegram:101:101:3',101,False)]:
            job, _ = media_jobs.enqueue(101,submission_key=key,chat_id=chat,file_id='fixture-id',file_size=10,
                source_name='fixture.wav',kind='meeting',original_filename='fixture.wav',stamp='fixture',
                recording_target='target.wav')
            if done:
                media_jobs.finish(media_jobs.claim_next({101}),'review')
            query = self.query(f'm:download:{job["material_id"]}:recording')
            await ui.navigation_callback(query)
            query.bot.get_file.assert_not_awaited()
            query.message.answer.assert_awaited_once_with('Оригинальная запись недоступна.')

    async def test_truncated_telegram_original_is_not_sent(self):
        import media_jobs

        job, _ = media_jobs.enqueue(101,submission_key='telegram:101:101:1',chat_id=101,file_id='fixture-id',file_size=50,
            source_name='fixture.wav',kind='meeting',original_filename='fixture.wav',stamp='fixture',recording_target='target.wav')
        media_jobs.finish(media_jobs.claim_next({101}),'review')
        query = self.query(f'm:download:{job["material_id"]}:recording')
        query.bot.get_file.return_value = SimpleNamespace(file_path='fixture.local',file_size=50)

        async def truncated(path, *, destination, timeout):
            destination.write_bytes(b'short')

        query.bot.download_file.side_effect = truncated
        with self.assertLogs(level='WARNING'):
            await ui.navigation_callback(query)
        query.bot.assert_not_awaited()
        query.message.answer.assert_awaited_once_with('Не удалось получить исходный файл из Telegram.')

    async def test_wiki_editor_and_create_section_are_available_without_sections(self):
        item = self.wiki()
        labels = [b.text for row in review._item_buttons(item).inline_keyboard for b in row]
        self.assertIn('Изменить заголовок или текст', labels)
        self.assertFalse(any('дату' in label for label in labels))
        query = self.query(f'r:collectives:{item["id"]}')
        with patch.object(nc, 'list_collectives', new=AsyncMock(return_value=[])):
            await review.collectives_callback(query)
        labels = [b.text for row in query.message.answer.await_args.kwargs['reply_markup'].inline_keyboard for b in row]
        self.assertIn('➕ Создать раздел Wiki', labels)

    async def test_wiki_creation_requires_latest_confirmation_and_only_runs_once(self):
        item = self.wiki()
        await review.new_collective_callback(self.query(f'r:newcollective:{item["id"]}'))
        message = SimpleNamespace(from_user=SimpleNamespace(id=101), text='Новый раздел', answer=AsyncMock())
        with patch.object(nc, 'create_collective', new=AsyncMock(return_value={'id': 9, 'name': 'Новый раздел'})) as create:
            await review.edited_text_handler(message)
            create.assert_not_awaited()
            button = message.answer.await_args.kwargs['reply_markup'].inline_keyboard[0][0]
            await review.create_collective_callback(self.query(button.callback_data, user=202))
            await review.create_collective_callback(self.query(button.callback_data))
            await review.create_collective_callback(self.query(button.callback_data))
            create.assert_awaited_once_with('Новый раздел')
        self.assertEqual(store.get_item(item['id'], 101)['payload']['collective_id'], 9)
        self.assertEqual(store.get_item(item['id'], 101)['status'], 'pending')

    async def test_new_collective_invites_configured_owner_and_checks_duplicate(self):
        with patch.dict(os.environ, {'NEXTCLOUD_USER': 'meetingbot', 'NEXTCLOUD_OWNER_USER': 'admin'}), \
             patch.object(nc, 'list_collectives', new=AsyncMock(return_value=[])), \
             patch.object(nc, '_json', new=AsyncMock(side_effect=[{'collective': {'id': 9, 'name': 'Раздел', 'circleId': 'team-id'}}, {}])) as call:
            result = await nc.create_collective('Раздел')
            self.assertTrue(result['owner_access_confirmed'])
            self.assertEqual(call.await_args_list[0].kwargs['json_data'], {'name': 'Раздел'})
            self.assertEqual(call.await_args_list[1].kwargs['json_data'], {'userId': 'admin', 'type': 1})
        with patch.object(nc, 'list_collectives', new=AsyncMock(return_value=[{'id': 9, 'name': 'Раздел'}])), \
             patch.object(nc, '_json', new=AsyncMock()) as call:
            with self.assertRaises(ValueError):
                await nc.create_collective('раздел')
            call.assert_not_awaited()

    async def test_explicit_login_is_assigned_on_board_selection_and_published(self):
        item = self.task('[ТЕСТ] Баннер; исполнитель: admin; срок: 2026-10-15')
        users = [{'uid': 'admin', 'displayname': 'Администратор'},
                 {'uid': 'other', 'displayname': 'admin'}]
        with patch.object(nc, 'list_boards', new=AsyncMock(return_value=[{'id': 1, 'title': 'Тест'}])), \
             patch.object(nc, 'list_stacks', new=AsyncMock(return_value=[{'id': 2, 'title': 'Тест'}])), \
             patch.object(nc, 'list_board_users', new=AsyncMock(return_value=users)), \
             patch.object(nc, 'create_card', new=AsyncMock(return_value='http://nextcloud.example/apps/deck/#/board/1/card/3')) as create:
            await review.board_callback(self.query(f'r:board:{item["id"]}:1'))
            chosen = store.get_item(item['id'], 101)
            self.assertEqual(chosen['payload']['assignee_uid'], 'admin')
            self.assertTrue(chosen['payload']['assignee_resolved'])
            self.assertNotIn('Выберите аккаунт исполнителя', review._item_text(chosen))
            await review.stack_callback(self.query(f'r:stack:{item["id"]}:2'))
            await review.publish_callback(self.query(f'r:publish:{item["id"]}'))
            create.assert_awaited_once()
            self.assertEqual(create.await_args.args[0]['payload']['assignee_uid'], 'admin')

    async def test_unique_name_is_resolved_but_ambiguous_or_missing_name_is_not(self):
        for users, expected in [([{'uid': 'anna', 'displayname': 'Анна'}], 'anna'),
                                ([{'uid': 'a', 'displayname': 'Анна'}, {'uid': 'b', 'displayname': 'Анна'}], None),
                                ([{'uid': 'admin', 'displayname': 'Администратор'}], None)]:
            with self.subTest(users=users):
                item = self.task('Баннер; исполнитель: Анна')
                store.change_payload(item['id'], 101, {'board_id': 1})
                item = store.get_item(item['id'], 101)
                with patch.object(nc, 'list_board_users', new=AsyncMock(return_value=users)):
                    resolved = await review._resolve_assignee(item, 101)
                self.assertEqual(resolved['payload'].get('assignee_uid'), expected)

    async def test_auto_assignment_preserves_manual_choice_and_concurrent_edit(self):
        item = self.task('Баннер; исполнитель: Анна')
        store.change_payload(item['id'], 101, {'board_id': 1, 'assignee_resolved': True, 'assignee_uid': None})
        with patch.object(nc, 'list_board_users', new=AsyncMock()) as users:
            await review._resolve_assignee(store.get_item(item['id'], 101), 101)
            users.assert_not_awaited()
        store.change_payload(item['id'], 101, {'assignee_resolved': False})
        async def changed_during_request(board_id):
            store.change_payload(item['id'], 101, {'assignee_resolved': True, 'assignee_custom': 'Другой человек'})
            return [{'uid': 'anna', 'displayname': 'Анна'}]
        with patch.object(nc, 'list_board_users', new=AsyncMock(side_effect=changed_during_request)):
            await review._resolve_assignee(store.get_item(item['id'], 101), 101)
        self.assertEqual(store.get_item(item['id'], 101)['payload']['assignee_custom'], 'Другой человек')
        self.assertIsNone(store.get_item(item['id'], 101)['payload'].get('assignee_uid'))

    async def test_removed_timecode_buttons_cannot_change_existing_evidence(self):
        item = self.task('Баннер')
        store.change_payload(item['id'], 101, {'timecode': '00:15'})
        query = self.query(f'r:field:{item["id"]}:timecode')
        await review.field_callback(query)
        self.assertIsNone(store.get_edit_request(101))
        store.set_edit_request(101, item['id'], 'timecode')
        token = store.stage_edit_value(101, item['id'], '00:30')
        await review.save_edit_callback(self.query(f'r:save:{item["id"]}:{token}'))
        self.assertEqual(store.get_item(item['id'], 101)['payload']['timecode'], '00:15')
        self.assertIsNone(store.get_edit_request(101))
        store.set_edit_request(101, item['id'], 'timecode')
        await review.edited_text_handler(SimpleNamespace(from_user=SimpleNamespace(id=101), text='00:45', answer=AsyncMock()))
        self.assertEqual(store.get_item(item['id'], 101)['payload']['timecode'], '00:15')
        self.assertIsNone(store.get_edit_request(101))

    async def test_date_and_stack_have_one_entry_point_and_dates_use_moscow(self):
        item = self.task('Баннер; срок: 2026-10-15')
        store.change_payload(item['id'], 101, {'board_id': 1})
        buttons = review._item_buttons(store.get_item(item['id'], 101)).inline_keyboard
        callbacks = {b.callback_data for row in buttons for b in row}
        self.assertNotIn(f'r:dates:{item["id"]}', callbacks)
        self.assertNotIn(f'r:newstack:{item["id"]}', callbacks)
        query = self.query(f'r:edit:{item["id"]}')
        await review.edit_callback(query)
        buttons = query.message.answer.await_args.kwargs['reply_markup'].inline_keyboard
        callbacks = {b.callback_data for row in buttons for b in row}
        self.assertIn(f'r:dates:{item["id"]}', callbacks)
        self.assertNotIn('Таймкод', str(buttons))
        self.assertEqual(review._display_date('2026-10-15T10:00:00Z'), '15.10.2026 13:00 · Москва')
        self.assertEqual(review._display_date('2026-10-15T13:00:00+03:00'), '15.10.2026 13:00 · Москва')
        self.assertEqual(review._display_date('2026-10-15T13:00:00'), '15.10.2026 13:00 · Москва')


if __name__ == '__main__':
    unittest.main()
