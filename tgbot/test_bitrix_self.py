import unittest
from types import SimpleNamespace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

import bitrix_self as pilot


class BitrixSelfTests(unittest.IsolatedAsyncioTestCase):
    def test_ordinary_private_message_is_accepted_but_outgoing_and_group_are_not(self):
        event={'type':'ONIMV2MESSAGEADD','data':{'message':{'authorId':91,'text':'url'},
                                               'chat':{'type':'private','dialogId':'91'}}}
        self.assertEqual(pilot.private_input(event),('91','url'))
        event['data']['message']['authorId']=103
        self.assertIsNone(pilot.private_input(event))
        event['data']['chat']['type']='chat'
        self.assertIsNone(pilot.private_input(event))

    async def test_normal_creator_is_preserved_for_final_actions(self):
        with patch.object(pilot.jobs,'auto_start',new=AsyncMock()) as start:
            await pilot.start_recording(None,'',101,'a'*24,
                {'url':'https://telemost.yandex.ru/j/12345678','title':'Планёрка','event_id':12,
                 'backup':'','dialog_id':'91'})
        self.assertEqual(start.await_args.kwargs['bitrix_meeting']['creator_id'],'91')
        self.assertEqual(start.await_args.kwargs['bitrix_meeting']['attendees'],['91'])

    async def test_other_person_cannot_stop_recording(self):
        with patch.object(pilot,'draft',return_value={'dialog_id':'91'}), \
             patch.object(pilot,'run_for') as run:
            await pilot.handle(None,'',101,1,'/остановить '+'a'*24,author='92')
        run.assert_not_called()

    async def test_private_video_uses_durable_queue_without_telegram_or_disk_scope(self):
        async def chunks(_):
            yield b'fixture'
        response=SimpleNamespace(status=200,content=SimpleNamespace(iter_chunked=chunks))
        context=AsyncMock()
        context.__aenter__.return_value=response
        session=SimpleNamespace(get=lambda *a,**k:context)
        event={'eventId':99,'data':{'message':{'id':12,'text':'Обсуждение','params':{'FILE_ID':[7]}}}}
        history={'messages':[{'id':12,'author_id':91,'params':{'FILE_ID':[7]}}],
                 'files':[{'id':7,'authorId':91,'name':'Встреча.mp4','size':7}]}
        with TemporaryDirectory() as temp, \
             patch.dict('os.environ',{'REVIEW_DB_PATH':str(Path(temp)/'state.sqlite3')}), \
             patch.object(pilot,'api',new=AsyncMock(side_effect=[history,
                  {'downloadUrl':'https://example.bitrix24.ru/rest/download.json?token=fixture'},123])) as api:
            pilot.store.initialize(); pilot.schedule.initialize(); pilot.initialize()
            self.assertTrue(await pilot.receive_files(session,'',101,event,'91'))
            with pilot.store._connect() as db:
                row=db.execute('SELECT * FROM bitrix_recording_events').fetchone()
                self.assertEqual(row['creator_id'],'91')
                self.assertEqual(row['notify_state'],'pending')
                self.assertEqual(db.execute('SELECT state FROM media_jobs').fetchone()[0],'queued')
                self.assertEqual(db.execute('SELECT dialog_id FROM bitrix_self_drafts').fetchone()[0],'91')
            self.assertNotIn('disk.file.get',[c.args[2] for c in api.await_args_list])

    async def test_attachment_is_queued_without_blocking_stop_command_polling(self):
        event={'type':'ONIMV2MESSAGEADD','eventId':9,'data':{
            'message':{'id':12,'authorId':91,'text':'','params':{'FILE_ID':[7]}},
            'chat':{'type':'private','dialogId':'91'}}}
        with TemporaryDirectory() as temp, \
             patch.dict('os.environ',{'REVIEW_DB_PATH':str(Path(temp)/'state.sqlite3')}), \
             patch.object(pilot,'api',new=AsyncMock(return_value={'events':[event]})), \
             patch.object(pilot,'refresh_statuses',new=AsyncMock()), \
             patch.object(pilot,'receive_files',new=AsyncMock()) as download:
            pilot.initialize()
            with pilot.store._connect() as db: db.execute('INSERT INTO bitrix_self_cursor VALUES(1,9)')
            await pilot.poll(None,'',101)
            download.assert_not_awaited()
            with pilot.store._connect() as db:
                self.assertEqual(db.execute('SELECT state FROM bitrix_file_inbox').fetchone()[0],'pending')

    async def test_interrupted_attachment_download_remains_resumable(self):
        import asyncio
        with TemporaryDirectory() as temp, \
             patch.dict('os.environ',{'REVIEW_DB_PATH':str(Path(temp)/'state.sqlite3')}), \
             patch.object(pilot.schedule,'_profile',return_value={'user':'101','url':'https://example.bitrix24.ru/rest/103/fixture/'}), \
             patch.object(pilot,'receive_files',new=AsyncMock(side_effect=asyncio.CancelledError)):
            pilot.initialize()
            with pilot.store._connect() as db:
                db.execute("INSERT INTO bitrix_file_inbox VALUES(9,'91','{}','pending')")
            with self.assertRaises(asyncio.CancelledError):
                await pilot.serve_files(lambda:{101})
            with pilot.store._connect() as db:
                row=db.execute('SELECT state,event_json FROM bitrix_file_inbox').fetchone()
                self.assertEqual(tuple(row),('pending','{}'))

    async def test_direct_link_starts_once_for_duplicate_events(self):
        url = "https://telemost.yandex.ru/j/12345678"
        message = {"id": 124733, "authorId": 103, "text": url}
        event = {"type": "ONIMV2MESSAGEADD",
                 "data": {"message": message, "chat": {"type": "private", "dialogId": "103"}}}
        with TemporaryDirectory() as temp, \
             patch.dict("os.environ", {"REVIEW_DB_PATH": str(Path(temp) / "state.sqlite3")}), \
             patch.object(pilot, "api", new=AsyncMock(return_value={
                 "events": [event | {"eventId": 11}, event | {"eventId": 12}]})), \
             patch.object(pilot, "refresh_statuses", new=AsyncMock()), \
             patch.object(pilot.jobs, "auto_start", new=AsyncMock()) as start:
            pilot.initialize()
            with pilot.store._connect() as db:
                db.execute("INSERT INTO bitrix_self_cursor VALUES(1,11)")
            await pilot.poll(None, "", 1)
        start.assert_awaited_once()
        self.assertEqual(start.await_args.args[1], url)

    def test_only_own_message_in_self_dialog_is_accepted(self):
        msg = {"authorId": 103, "text": "/запись"}
        chat = {"type": "private", "dialogId": "103"}
        event = {"type": "ONIMV2MESSAGEADD", "data": {"message": msg, "chat": chat}}
        self.assertEqual(pilot.self_text(event), "/запись")
        for change in ({"message": msg | {"authorId": 91}}, {"chat": chat | {"dialogId": "91"}},
                       {"chat": chat | {"type": "chat"}}):
            self.assertEqual(pilot.self_text(event | {"data": event["data"] | change}), "")

    async def test_start_requires_existing_fresh_button(self):
        token = "a" * 24
        saved = {"created": 100, "url": "https://telemost.yandex.ru/j/12345678",
                 "title": "Тест", "event_id": 14, "backup": ""}
        with patch.object(pilot, "draft", return_value=saved), \
             patch.object(pilot, "run_for", side_effect=[None, {"id": "existing"}]), \
             patch.object(pilot.time, "time", return_value=110), \
             patch.object(pilot.jobs, "auto_start", new=AsyncMock()) as start:
            await pilot.handle(None, "", 1, 15, "/начать " + token)
            await pilot.handle(None, "", 1, 16, "/начать " + token)
        start.assert_awaited_once()
        self.assertEqual(start.await_args.args[2], pilot.RECEIPT + token)

    async def test_status_changes_edit_one_message_after_reinitialization(self):
        with TemporaryDirectory() as temp, \
             patch.dict("os.environ", {"REVIEW_DB_PATH": str(Path(temp) / "state.sqlite3")}), \
             patch.object(pilot, "api", new=AsyncMock(return_value=987)) as api:
            pilot.initialize()
            with pilot.store._connect() as db:
                db.execute("""INSERT INTO bitrix_self_drafts
                    (token,event_id,title,url,backup,created) VALUES('test',1,'Встреча','','',0)""")
            await pilot.update_card(None, "", "test", "Подключаюсь", status="joining")
            pilot.initialize()
            await pilot.update_card(None, "", "test", "Запись идёт", status="recording")
            await pilot.update_card(None, "", "test", "Итоги готовы", status="review_ready")
            self.assertEqual([call.args[2] for call in api.await_args_list],
                             ["im.message.add", "im.message.update", "im.message.update"])
            self.assertEqual(api.await_args.args[3]["MESSAGE_ID"], 987)
            self.assertEqual(api.await_args.args[3]["KEYBOARD"], "N")

    async def test_uncertain_status_send_is_not_duplicated(self):
        with TemporaryDirectory() as temp, \
             patch.dict("os.environ", {"REVIEW_DB_PATH": str(Path(temp) / "state.sqlite3")}), \
             patch.object(pilot, "api", new=AsyncMock(side_effect=TimeoutError)) as api:
            pilot.initialize()
            with pilot.store._connect() as db:
                db.execute("""INSERT INTO bitrix_self_drafts
                    (token,event_id,title,url,backup,created) VALUES('test',1,'Встреча','','',0)""")
            with self.assertRaises(TimeoutError):
                await pilot.update_card(None, "", "test", "Подключаюсь")
            self.assertFalse(await pilot.update_card(None, "", "test", "Запись идёт"))
            api.assert_awaited_once()

    async def test_stop_remains_visible_until_recorder_finishes(self):
        with TemporaryDirectory() as temp, \
             patch.dict("os.environ", {"REVIEW_DB_PATH": str(Path(temp) / "state.sqlite3")}), \
             patch.object(pilot.jobs, "directory", return_value=Path(temp)), \
             patch.object(pilot.jobs, "spool", return_value=Path(temp)), \
             patch.object(pilot.jobs, "read_status", return_value={"phase": "recording"}), \
             patch.object(pilot.jobs, "is_backup", return_value=False), \
             patch.object(pilot, "run_for", return_value={"id": "run", "state": "submitted", "protocol_text": ""}), \
             patch.object(pilot, "update_card", new=AsyncMock()) as update:
            pilot.initialize()
            with pilot.store._connect() as db:
                db.execute("CREATE TABLE telemost_inputs(receipt_key TEXT)")
                db.execute("INSERT INTO telemost_inputs VALUES('bitrix:self:test')")
                db.execute("""INSERT INTO bitrix_self_drafts
                    (token,event_id,title,url,backup,created) VALUES('test',1,'Встреча','','',?)""",
                    (int(pilot.time.time()),))
            (Path(temp) / "stop.json").write_text("{}")
            await pilot.refresh_statuses(None, "")
            self.assertIn("Останавливаю запись", update.await_args.args[3])
            self.assertFalse(any(b.get('TEXT')=='Остановить запись' for b in update.await_args.kwargs['keyboard']['BUTTONS']))
