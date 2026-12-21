import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch,AsyncMock
import workflow_store as store
import web_commands as commands
import web_workflow as workflow
import telemost_jobs
import bitrix_schedule
import miniapp_uploads

class IntakeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        root=Path(self.temp.name)
        self.env=patch.dict(os.environ,{'REVIEW_DB_PATH':str(root/'bot.sqlite3'),'WEB_STATE_PATH':str(root/'web'),
                                      'WEB_BITRIX_AUTHOR':'103','WEB_ADMIN_UID':'admin'})
        self.env.start();self.addCleanup(self.env.stop)
        store.initialize();telemost_jobs.initialize();bitrix_schedule.initialize();commands.initialize()
    async def test_link_enters_existing_recorder_queue_once_and_is_silent_in_telegram(self):
        account=SimpleNamespace(base='https://nextcloud.po.example.ru',uid='person')
        command={'id':'1'*32,'action':'url','payload':json.dumps({'url':'https://telemost.yandex.ru/j/12345678901234','title':'Проверка'})}
        with patch.object(workflow,'operator',return_value=103),patch('identity.validate_current',new_callable=AsyncMock,return_value=account), \
             patch.object(telemost_jobs,'project_from_title',new_callable=AsyncMock,return_value=(None,'Проверка')), \
             patch.object(telemost_jobs,'spool',return_value=Path(self.temp.name)/'recorder'), \
             patch.object(telemost_jobs,'worker_capacity',return_value=10),patch.object(telemost_jobs,'publish_request') as publish:
            first=await workflow.execute(command);second=await workflow.execute(command)
            self.assertEqual(first['material_id'],second['material_id'])
            self.assertEqual(publish.call_count,1)
        with store._connect() as db:
            row=db.execute(f'SELECT board_id,project,{telemost_jobs.SILENT_ORIGIN} AS silent FROM telemost_jobs t').fetchone()
        self.assertEqual(row['board_id'],0);self.assertEqual(row['project'],'Встречи');self.assertTrue(row['silent'])
    async def test_file_enters_existing_media_queue_and_keeps_durable_local_source(self):
        ident='a'*32;source=commands.root()/'uploads'/ident;source.write_bytes(b'new media')
        command={'id':'2'*32,'action':'upload','payload':json.dumps({'stored':ident,'filename':'meeting.mp3','size':9,'title':'Моя встреча'})}
        account=SimpleNamespace(base='https://nextcloud.po.example.ru',uid='person')
        with patch.object(workflow,'operator',return_value=103),patch('identity.validate_current',new_callable=AsyncMock,return_value=account):
            result=await workflow.execute(command)
        item=store.get_material(result['material_id'],103)
        self.assertEqual(item['source_name'],'Моя встреча')
        with store._connect() as db:
            job=dict(db.execute('SELECT * FROM media_jobs WHERE material_id=?',(item['id'],)).fetchone())
        self.assertEqual(job['chat_id'],0)
        self.assertEqual(job['state'],'queued')
        self.assertEqual(miniapp_uploads.source(job).read_bytes(),b'new media')
        self.assertFalse(source.exists())
