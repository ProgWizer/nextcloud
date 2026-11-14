"""Owner-isolated action confirmations and source access, using synthetic data."""
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import material_ui as ui
import nextcloud_objects as nc
import object_actions as actions
import review_ui as review
import workflow_store as store


class NavigationActionsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.env = patch.dict(os.environ, {'REVIEW_DB_PATH': str(Path(self.temp.name)/'state.sqlite3'),
            'ALLOWED_TELEGRAM_USER_IDS': '101,202', 'NEXTCLOUD_BASE_URL': 'http://synthetic.invalid',
            'NEXTCLOUD_PUBLIC_URL': 'http://synthetic.invalid', 'NEXTCLOUD_USER': 'testbot',
            'NEXTCLOUD_PASSWORD': 'synthetic-only', 'NEXTCLOUD_OWNER_USER': 'testowner'}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        import identity
        self.enterContext(identity.service_scope())
        store.initialize()

    def query(self, data, user=101):
        return SimpleNamespace(data=data, from_user=SimpleNamespace(id=user), answer=AsyncMock(),
                               message=SimpleNamespace(answer=AsyncMock(), edit_text=AsyncMock()))

    def confirm(self, query):
        return query.message.answer.await_args.kwargs['reply_markup'].inline_keyboard[0][0].callback_data

    async def test_simple_menu_and_help_keep_advanced_routes_available(self):
        self.assertEqual([[button.text for button in row] for row in ui.menu_keyboard().keyboard],
                         [['Главное меню'], ['Мои материалы', 'Задачи']])
        self.assertNotIn('Кабинет', ui.home_text())
        self.assertNotIn('/task', ui.help_text())
        for command in ['start','help','task','tasks','materials','drafts','reprocess','status','cancel']:
            self.assertIn('/'+command, ui.reference_text())
        callbacks = {b.callback_data for name in ('more', 'tasks', 'calendar', 'projects', 'connections')
                     for row in ui.section(name)[1].inline_keyboard for b in row}
        self.assertTrue({'m:input:card', 'm:input:event', 'd:back', 'm:legacy', 'm:repair',
                         'tm:list:0', 'm:history:0'} <= callbacks)
        self.assertFalse({'m:diagnostics', 'm:cancel', 'm:home'} & callbacks)
        query = self.query('m:diagnostics')
        query.message.model_copy = lambda update: SimpleNamespace(**update)
        with patch.object(ui,'diagnostics_handler',new=AsyncMock(),create=True) as diagnostics:
            await ui.navigation_callback(query)
            self.assertEqual(diagnostics.await_args.args[0].from_user.id,101)

    async def test_left_menu_exposes_active_commands_independently_of_the_keyboard(self):
        import bot

        def commands(*, telemost=False, zoom=False, cabinet=False):
            return [entry.command for entry in bot.chat_commands(
                telemost_enabled=telemost, zoom_enabled=zoom, cabinet_enabled=cabinet)]

        base = commands()
        self.assertEqual(len(base), len(set(base)))
        self.assertEqual(set(base), {
            'start', 'transcripts', 'materials', 'reprocess', 'task', 'tasks', 'mytasks',
            'control', 'drafts', 'event', 'agenda', 'free', 'wiki', 'project', 'history',
            'report', 'employee', 'direction', 'conference', 'account', 'help', 'status', 'cancel',
            'login', 'context', 'projectagenda', 'projectcheck',
        })
        self.assertEqual(set(commands(telemost=True, zoom=True, cabinet=True)) - set(base),
                         {'meetings', 'telemost', 'zoom', 'cabinet'})

    async def test_transcripts_show_only_owned_meetings_in_date_order(self):
        older = store.create_material(101, 'Первая встреча', 'meeting')
        latest = store.create_material(101, 'Новая встреча', 'meeting')
        store.create_material(101, 'Черновик поручения', 'text_card')
        store.create_material(202, 'Чужая встреча', 'meeting')
        with store._connect() as connection:
            connection.execute('UPDATE materials SET created_at=0 WHERE id=?', (older,))
        message = SimpleNamespace(answer=AsyncMock())
        await ui.history(message, 101, transcripts=True)
        text = message.answer.await_args.args[0]
        self.assertLess(text.index('Новая встреча'), text.index('Первая встреча'))
        self.assertNotIn('Черновик поручения', text)
        self.assertNotIn('Чужая встреча', text)
        rows = message.answer.await_args.kwargs['reply_markup'].inline_keyboard
        self.assertEqual([row[0].callback_data for row in rows], [f'm:open:{latest}', f'm:open:{older}', 'm:home'])
        self.assertRegex(rows[1][0].text, r'01\.01\.1970 \d\d:\d\d')

    async def test_durable_action_latest_owner_expiry_and_restart(self):
        resource=actions.deck_resource(1,2,3)
        old=store.stage_object_action(101,'delete',resource,{'version':'v1'})
        new=store.stage_object_action(101,'delete',resource,{'version':'v2'})
        self.assertIsNone(store.claim_object_action(old,101))
        self.assertIsNone(store.claim_object_action(new,202))
        store.initialize()
        claimed=store.claim_object_action(new,101)
        self.assertEqual(claimed['value']['version'],'v2')
        self.assertIsNone(store.claim_object_action(new,101))
        store.recover_interrupted_materials()
        self.assertIsNone(store.stage_object_action(101,'delete',resource,{'version':'v2'}))
        other=store.stage_object_action(101,'delete',actions.deck_resource(1,2,4),{'version':'v1'})
        with patch('workflow_store.time.time',return_value=10**12):
            self.assertIsNone(store.claim_object_action(other,101))

    async def test_delete_requires_two_clicks_and_rechecks_changed_card(self):
        boards=AsyncMock(return_value=[{'id':1}])
        card=AsyncMock(return_value={'id':3,'title':'[ТЕСТ] Карточка','lastModified':1})
        request=AsyncMock(return_value=(200,b'{}'))
        with patch.object(nc,'list_boards',new=boards),patch.object(nc,'get_card',new=card),patch.object(nc,'_request',new=request):
            query=self.query('o:deck:1:2:3')
            await actions.action_callback(query)
            request.assert_not_awaited()
            confirm=self.confirm(query)
            await actions.action_callback(self.query(confirm,user=202))
            request.assert_not_awaited()
            card.return_value={'id':3,'title':'Изменённая карточка','lastModified':2}
            await actions.action_callback(self.query(confirm))
            request.assert_not_awaited()
            await actions.action_callback(query)
            confirm=self.confirm(query)
            await actions.action_callback(self.query(confirm))
            await actions.action_callback(self.query(confirm))
            request.assert_awaited_once()
            self.assertEqual(request.await_args.args[0],'DELETE')

    async def test_delete_cancel_and_lost_rights_do_not_write(self):
        with patch.object(nc,'list_boards',new=AsyncMock(return_value=[{'id':1}])) as boards, \
             patch.object(nc,'get_card',new=AsyncMock(return_value={'id':3,'title':'[ТЕСТ]'})), \
             patch.object(nc,'_request',new=AsyncMock()) as request:
            query=self.query('o:deck:1:2:3')
            await actions.action_callback(query)
            confirm=self.confirm(query)
            await actions.action_callback(self.query(confirm.replace(':confirm:',':cancel:')))
            await actions.action_callback(self.query(confirm))
            request.assert_not_awaited()
            await actions.action_callback(query)
            confirm=self.confirm(query)
            boards.return_value=[]
            await actions.action_callback(self.query(confirm))
            request.assert_not_awaited()

    async def test_unknown_outcome_blocks_repeated_operation(self):
        with patch.object(actions,'snapshot',new=AsyncMock(return_value={'title':'[ТЕСТ]','version':'v1'})), \
             patch.object(nc,'_request',new=AsyncMock(side_effect=TimeoutError)) as request:
            query=self.query('o:deck:1:2:3')
            await actions.action_callback(query)
            await actions.action_callback(self.query(self.confirm(query)))
            await actions.action_callback(query)
            request.assert_awaited_once()
            self.assertIn('проверки',query.message.answer.await_args.args[0])

    async def test_wiki_delete_preserves_history_and_hides_dead_link(self):
        draft=store.save_draft(101,'synthetic.md','Синтетическая встреча',{'tasks':[],
            'wiki_draft':{'title':'[ТЕСТ] Статья','body':'Текст','collective_id':1,'collective_name':'Тест'},'calendar_events':[]})
        item=store.list_items(draft,101)[0]
        store.change_payload(item['id'],101,{'collective_id':1,'collective_name':'Тест'})
        store.claim_publish(item['id'],101)
        store.complete_publish(item['id'],'http://synthetic.invalid/apps/collectives/test/article?fileId=3')
        with patch.object(nc,'list_collectives',new=AsyncMock(return_value=[{'id':1}])), \
             patch.object(nc,'_json',new=AsyncMock(side_effect=[{'pages':[{'id':3,'title':'[ТЕСТ]','parentId':2}]},
                                                             {'pages':[{'id':3,'title':'[ТЕСТ]','parentId':2}]},{}])) as request:
            query=self.query('o:item:'+item['id'])
            await actions.action_callback(query)
            await actions.action_callback(self.query(self.confirm(query)))
            self.assertEqual(request.await_args.args[0],'DELETE')
        deleted=store.get_item(item['id'],101)
        self.assertTrue(deleted['deleted_at'])
        self.assertIn('Удалено',review._item_text(deleted))
        self.assertNotIn('Открыть результат',str(review._item_buttons(deleted)))

    async def test_wiki_root_or_children_are_not_deleted(self):
        with patch.object(nc,'list_collectives',new=AsyncMock(return_value=[{'id':1}])), \
             patch.object(nc,'_json',new=AsyncMock(return_value={'pages':[{'id':3,'parentId':0}]})):
            with self.assertRaises(ValueError):
                await actions.snapshot({'type':'wiki','collective_id':1,'page_id':3})

    async def test_event_delete_uses_calendar_permissions_and_etag(self):
        resource={'type':'event','calendar_url':'/remote.php/dav/calendars/testbot/test/','item_id':'abc'}
        etag=b'<d:multistatus xmlns:d="DAV:"><d:response><d:propstat><d:prop><d:getetag>"v1"</d:getetag></d:prop></d:propstat></d:response></d:multistatus>'
        with patch.object(nc,'list_calendars',new=AsyncMock(return_value=[{'url_path':resource['calendar_url']}])), \
             patch.object(nc,'_request',new=AsyncMock(side_effect=[(207,etag),(207,etag),(204,b'')])) as request:
            current=await actions.snapshot(resource)
            token=store.stage_object_action(101,'delete',resource,{'version':current['version']})
            await actions.action_callback(self.query('o:confirm:'+token))
            self.assertEqual(request.await_args.kwargs['extra_headers'],{'If-Match':'"v1"'})

    async def test_private_folder_share_created_once_and_links_require_access(self):
        shares=[]
        async def api(method,path,**kwargs):
            if method=='GET':
                return shares
            value=kwargs['json_data']
            shares.append({'id':1,'path':value['path'],'share_type':value['shareType'],
                           'share_with':value['shareWith'],'permissions':value['permissions']})
            return shares[-1]
        with patch.object(nc,'_json',new=AsyncMock(side_effect=api)) as api_mock:
            await nc.ensure_source_access('Записи встреч')
            await nc.ensure_source_access('Записи встреч')
            posts=[c for c in api_mock.await_args_list if c.args[0]=='POST']
            self.assertEqual(len(posts),1)
            self.assertEqual(posts[0].kwargs['json_data']['permissions'],1)
            self.assertEqual(posts[0].kwargs['json_data']['shareType'],0)
        path = '/remote.php/dav/files/testbot/'+nc._safe_path('Записи встреч','synthetic.ogg')
        props=(f'<d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns"><d:response><d:href>{path}</d:href>'
               '<d:propstat><d:prop><oc:fileid>123</oc:fileid><d:resourcetype/></d:prop>'
               '<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response></d:multistatus>').encode()
        with patch.object(nc,'_request',new=AsyncMock(return_value=(207,props))), \
             patch.object(nc,'source_folder_access',new=AsyncMock(return_value=False)) as access:
            with self.assertRaisesRegex(nc.NextcloudError,'доступ владельцу'):
                await nc._file_browser_link('Записи встреч','synthetic.ogg')
            access.assert_awaited_once_with('Записи встреч')
        with patch.object(nc, '_request', new=AsyncMock(return_value=(207, props))), \
             patch.object(nc, 'source_folder_access', new=AsyncMock(return_value=True)), \
             patch.dict(os.environ, {'NEXTCLOUD_PUBLIC_URL': 'https://cloud.example'}):
            self.assertEqual(await nc._file_browser_link('Записи встреч', 'synthetic.ogg'), 'https://cloud.example/f/123')

    async def test_sources_show_each_result_without_inventing_missing_file(self):
        with patch.object(nc,'_file_browser_link',new=AsyncMock(side_effect=[None,'http://synthetic.invalid/file/2',nc.NextcloudError('Нет доступа')])):
            results=await nc.material_sources({'recording_name':'synthetic.ogg','transcript_name':'synthetic.md','cloud_saved':1})
        self.assertIsNone(results[0]['url'])
        self.assertTrue(results[1]['url'])
        self.assertEqual(results[2]['message'],'Нет доступа')

    async def test_failed_new_checked_copy_does_not_link_an_old_version(self):
        with patch.object(nc,'_file_browser_link',new=AsyncMock(return_value='http://synthetic.invalid/file/1')) as lookup:
            results = await nc.material_sources({'transcript_name':'synthetic.md','checked_name':'','cloud_saved':0,
                                                'failure_stage':'review_save'})
        lookup.assert_awaited_once()
        self.assertEqual(lookup.await_args.args[1], 'synthetic.md')
        self.assertIsNone(results[2]['url'])
        self.assertEqual(results[2]['message'],'Сохранение пока не подтверждено.')

    async def test_disabled_browser_route_blocks_meeting_source_links_only(self):
        source = {'source_kind':'meeting','source_name':'recording.md','source_recording_name':'recording.wav'}
        with patch.dict(os.environ,{'NEXTCLOUD_BROWSER_FILE_LINKS':'0'}), \
             patch.object(nc,'_file_browser_link',new=AsyncMock()) as lookup:
            with self.assertRaisesRegex(nc.SourceLinksUnavailable,'Браузерные ссылки'):
                await nc.resolve_source_links(source)
            self.assertEqual(await nc.resolve_source_links({**source,'source_kind':'text'}),[])
            lookup.assert_not_awaited()

    async def test_linked_material_requires_its_confirmed_transcript_filename(self):
        material = store.create_material(101,'display.md','meeting')
        draft = store.save_draft(101,'display.md','Синтетическая копия',
            {'wiki_draft':{'title':'Протокол','body':'Итог'}},source_recording_name='fixture.wav',material_id=material)
        item = store.list_items(draft,101)[0]
        with patch.object(nc,'_file_browser_link',new=AsyncMock(return_value='https://example.test/file')) as lookup:
            with self.assertRaisesRegex(nc.SourceLinksUnavailable,'Сохранение исходной расшифровки'):
                await nc.resolve_source_links(item)
            lookup.assert_not_awaited()
            store.update_material(material,101,transcript_name='confirmed.md')
            await nc.resolve_source_links(store.get_item(item['id'],101))
        self.assertEqual([call.args[1] for call in lookup.await_args_list],['fixture.wav','confirmed.md'])

    async def test_source_lost_after_preflight_leaves_wiki_pending_without_a_write(self):
        draft = store.save_draft(101,'fixture.md','Синтетическая копия',
            {'wiki_draft':{'title':'Протокол','body':'Итог'}},source_recording_name='fixture.wav')
        item = store.list_items(draft,101)[0]
        store.change_payload(item['id'],101,{'collective_id':5,'collective_name':'Синтетика'})
        query = self.query(f'r:publish:{item["id"]}')
        with patch.object(nc,'list_collectives',new=AsyncMock(return_value=[{'id':5}])), \
             patch.object(nc,'_file_browser_link',new=AsyncMock(side_effect=[
                 'https://example.test/recording','https://example.test/transcript',None])), \
             patch.object(nc,'_json',new=AsyncMock()) as request:
            await review.publish_callback(query)
        request.assert_not_awaited()
        self.assertEqual(store.get_item(item['id'],101)['status'],'pending')
        self.assertIn('Оригинальная запись',query.message.answer.await_args.args[0])

    async def test_all_destination_pages_and_empty_stack_have_navigation(self):
        from card_draft import draft_from_text
        draft=store.save_draft(101,'Синтетическое поручение','Подготовить баннер',draft_from_text('Подготовить баннер'),source_kind='text')
        item=store.list_items(draft,101)[0]
        boards=[{'id':i,'title':'Доска '+str(i)} for i in range(1,52)]
        with patch.object(nc,'list_boards',new=AsyncMock(return_value=boards)), \
             patch.object(nc,'list_stacks',new=AsyncMock(return_value=[])):
            query=self.query('r:choices:'+item['id']+':boards:2')
            await review.choices_page_callback(query)
            keyboard=query.message.answer.await_args.kwargs['reply_markup']
            self.assertIn('Доска 51',str(keyboard))
            self.assertIn('m:home',str(keyboard))
            await review.board_callback(self.query('r:board:'+item['id']+':1'))
            self.assertEqual(store.get_item(item['id'],101)['payload']['board_id'],1)
            query=self.query('r:choices:'+item['id']+':stacks:0')
            await review.choices_page_callback(query)
            self.assertIn('Создать новую колонку',str(query.message.answer.await_args.kwargs['reply_markup']))

    async def test_media_does_not_start_while_editing_existing_card(self):
        import bot
        review._deck_edit_requests[101]={'board_id':1,'stack_id':2,'card_id':3,'field':'title'}
        self.addCleanup(review._deck_edit_requests.clear)
        message=SimpleNamespace(from_user=SimpleNamespace(id=101),answer=AsyncMock())
        with patch('bot.get_attachment',return_value=('synthetic','test.wav',10)), \
             patch('bot.get_model',new=AsyncMock()) as model:
            await bot.media_handler(message,SimpleNamespace(),selected_mode='meeting')
            model.assert_not_awaited()
        self.assertIn('/cancel', message.answer.await_args.args[0])

    async def test_destination_creation_is_owner_confirmed_and_single_use(self):
        from card_draft import draft_from_text
        draft=store.save_draft(101,'Поручение','Баннер',draft_from_text('Баннер'),source_kind='text')
        item=store.list_items(draft,101)[0]
        store.set_edit_request(101,item['id'],'_create_board')
        message=SimpleNamespace(from_user=SimpleNamespace(id=101),text='[ТЕСТ] Новая доска',answer=AsyncMock())
        with patch.object(nc,'create_board',new=AsyncMock(return_value={'id':1,'title':'[ТЕСТ]','owner_access_confirmed':True})) as board, \
             patch.object(nc,'create_stack',new=AsyncMock(return_value={'id':2,'title':'Входящие'})) as stack:
            await review.edited_text_handler(message)
            board.assert_not_awaited()
            confirm=message.answer.await_args.kwargs['reply_markup'].inline_keyboard[0][0].callback_data
            await review.create_destination_callback(self.query(confirm,user=202))
            board.assert_not_awaited()
            await review.create_destination_callback(self.query(confirm))
            await review.create_destination_callback(self.query(confirm))
            board.assert_awaited_once()
            stack.assert_awaited_once()
        self.assertEqual(store.get_item(item['id'],101)['payload']['stack_id'],2)

    async def test_new_board_grants_only_configured_owner_edit_access(self):
        with patch.object(nc,'list_boards',new=AsyncMock(return_value=[])), \
             patch.object(nc,'_json',new=AsyncMock(side_effect=[{'id':1,'title':'[ТЕСТ]'},{}])) as request:
            board=await nc.create_board('[ТЕСТ]')
            self.assertTrue(board['owner_access_confirmed'])
            self.assertEqual(request.await_args.kwargs['json_data'],{'type':0,'participant':'testowner',
                'permissionEdit':True,'permissionShare':False,'permissionManage':False})

    async def test_deck_edit_preserves_owner_uid_from_real_api_object(self):
        card={'id':3,'title':'[ТЕСТ]','description':'Описание','owner':{'uid':'testbot','primaryKey':'testbot'},
              'type':'plain','order':1,'duedate':'2026-10-15T00:00:00+03:00','done':None}
        with patch.object(nc,'_json',new=AsyncMock(return_value=card)) as request:
            await nc.update_card(1,2,card,{'title':'Новое название'})
        self.assertEqual(request.await_args.kwargs['json_data']['owner'],'testbot')
        self.assertEqual(request.await_args.kwargs['json_data']['duedate'], '2026-10-14T21:00:00+00:00')

    async def test_legacy_foreign_host_cannot_target_current_server_by_same_id(self):
        item={'status':'done','kind':'task','payload':{'board_id':1,'stack_id':2},
              'resource_url':'http://old.invalid/apps/deck/#/board/1/card/3'}
        with self.assertRaises(ValueError):
            actions.published_resource(item)
        item['resource_url']='http://synthetic.invalid/apps/deck/#/board/1/card/3'
        self.assertEqual(actions.published_resource(item),actions.deck_resource(1,2,3))


if __name__ == '__main__':
    unittest.main()
