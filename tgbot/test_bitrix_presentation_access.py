import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock,patch

import bitrix_self
import bitrix_review
import bookstack_access
import bookstack_publish
from bitrix_format import markdown


class PresentationAccessTests(IsolatedAsyncioTestCase):
    async def test_delivery_records_exact_success_and_does_not_repeat_uncertain_request(self):
        with TemporaryDirectory() as temp, \
             patch.dict(os.environ,{'REVIEW_DB_PATH':str(Path(temp)/'state.sqlite3')}), \
             patch.object(bitrix_review.schedule,'_profile',return_value={'url':'https://example.bitrix24.ru/rest/103/fixture/'}), \
             patch.object(bitrix_review.notices,'api',new=AsyncMock(side_effect=[{'ID':'103'},567,TimeoutError()])) as api:
            result=await bitrix_review.deliver('fixture','summary',{'91':'protocol','92':'protocol'})
            self.assertEqual(result['recipients'],{'sent':['91'],'skipped':[],'uncertain':['92']})
            api.side_effect=[{'ID':'103'}]
            again=await bitrix_review.deliver('fixture','summary',{'91':'protocol','92':'protocol'})
            self.assertEqual(again['recipients'],{'sent':[],'skipped':['91'],'uncertain':['92']})
            self.assertEqual(api.await_count,4)
    def test_named_receipts_separate_success_previous_and_unconfirmed_delivery(self):
        counts={'sent':1,'skipped':0,'uncertain':1,'recipients':{'sent':['91'],'skipped':[],'uncertain':['92']}}
        text=bitrix_review.delivery_result(counts,{'91':'Александр Шелягин','92':'Иван Петров'})
        self.assertIn('Протокол отправлен:\n• Александр Шелягин',text)
        self.assertIn('Не удалось подтвердить доставку:\n• Иван Петров',text)
        self.assertNotIn('отправлен:\n• Иван Петров',text)

    def test_participant_prompt_includes_single_and_multiple_name_examples(self):
        self.assertIn('Александр Шелягин; Иван Петров',bitrix_self.PARTICIPANT_PROMPT)
        self.assertIn('Если участник один',bitrix_self.PARTICIPANT_PROMPT)
    def test_delivery_result_is_readable_and_does_not_claim_uncertain_delivery(self):
        self.assertEqual(bitrix_review.delivery_result({'sent':1,'skipped':0,'uncertain':0}),'Протокол отправлен.')
        self.assertIn('уже отправлен',bitrix_review.delivery_result({'sent':0,'skipped':1,'uncertain':0}))
        self.assertIn('Не удалось подтвердить',bitrix_review.delivery_result({'sent':0,'skipped':0,'uncertain':1}))
    def test_markdown_is_rendered_and_user_bbcode_is_not_executable(self):
        text=markdown('## Задачи встречи\n\n### Сделать орбиты\n- Исполнитель: Саша\n[b]чужой код[/b]')
        self.assertIn('[b]Сделать орбиты[/b]',text)
        self.assertIn('• Исполнитель: Саша',text)
        self.assertNotIn('###',text)
        self.assertIn('［b］чужой код［/b］',text)

    def test_admin_dictionary_is_explicit_and_keyboard_has_no_task_dispatch(self):
        self.assertEqual(bookstack_access.parse('# АдминБитрикса\n- 103 — Транскрибатор'),{'103'})
        with self.assertRaises(ValueError):bookstack_access.parse('- Александр Шелягин')
        for flag in (False,True):
            buttons=bitrix_review.keyboard('abcdefghijkl','https://example.test',allow_kb=flag)['BUTTONS']
            labels=[b.get('TEXT') for b in buttons]
            self.assertNotIn('Разослать задачи',labels)
            self.assertEqual('Выгрузить в базу знаний' in labels,flag)

    async def test_non_admin_cannot_use_old_bookstack_command_or_transport(self):
        with patch.object(bookstack_access,'admins',new=AsyncMock(return_value={'103'})), \
             patch.object(bitrix_review,'review_data',new=AsyncMock()) as read, \
             patch.object(bitrix_review.notices,'api',new=AsyncMock()) as api, \
             patch.object(bookstack_publish,'request',new=AsyncMock()) as request:
            await bitrix_review.handle(None,'','91','kb','abcdefghijkl')
            read.assert_not_awaited()
            self.assertIn('АдминБитрикса',api.await_args.args[3]['MESSAGE'])
            with self.assertRaises(ValueError):
                await bookstack_publish.publish('abcdefghijkl','','',{},'',author='91')
            request.assert_not_awaited()

    async def test_disabled_task_command_does_not_dispatch(self):
        with patch.object(bitrix_review,'deliver',new=AsyncMock()) as deliver, \
             patch.object(bitrix_review.notices,'api',new=AsyncMock()):
            await bitrix_review.handle(None,'','103','tasks','abcdefghijkl')
        deliver.assert_not_awaited()

    async def test_participants_use_im_scope_and_accept_service_account_without_surname(self):
        with TemporaryDirectory() as temp, \
             patch.dict(os.environ,{'REVIEW_DB_PATH':str(Path(temp)/'state.sqlite3')}), \
             patch.object(bitrix_self,'post',new=AsyncMock()), \
             patch.object(bitrix_self,'api',new=AsyncMock(return_value={
                 '91':{'id':91,'name':'Александр Шелягин','active':True}})) as api:
            bitrix_self.store.initialize();bitrix_self.schedule.initialize();bitrix_self.initialize()
            ident=bitrix_self.store.create_material(101,'Встреча','meeting')
            with bitrix_self.store._connect() as db:
                db.execute("INSERT INTO bitrix_recording_events(material_id,event_id,occurrence,project_hint,attendees_json) VALUES(?,'1','','','[\"103\"]')",(ident,))
                db.execute("INSERT INTO bitrix_meeting_edits VALUES('103','token','участники')")
            with patch.object(bitrix_self,'draft',return_value={'dialog_id':'103','token':'token'}), \
                 patch.object(bitrix_self,'run_for',return_value={'material_id':ident}):
                await bitrix_self.save_edit(None,'',101,'103',{'token':'token','field':'участники'},
                                           'Транскрибатор; Александр Шелягин')
            self.assertEqual(api.await_args.args[2],'im.search.user.list')
            with bitrix_self.store._connect() as db:
                self.assertEqual(set(json.loads(db.execute('SELECT attendees_json FROM bitrix_recording_events').fetchone()[0])),{'91','103'})
                self.assertEqual(db.execute('SELECT count(*) FROM bitrix_meeting_edits').fetchone()[0],0)

    async def test_permission_is_read_again_after_admin_removed(self):
        with patch.object(bookstack_access,'admins',new=AsyncMock(side_effect=[{'103'},set()])):
            await bookstack_access.require_admin('103')
            with self.assertRaises(ValueError):await bookstack_access.require_admin('103')
