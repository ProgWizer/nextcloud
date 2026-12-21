import tempfile,os,unittest,json
from unittest.mock import patch,AsyncMock
import web_commands as c,web_tasks as t,web_workflow as w

class Tasks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.patches=[patch.dict(os.environ,{'WEB_STATE_PATH':self.tmp.name}),patch.object(w,'material',return_value={'id':'m'}),patch.object(w,'names',AsyncMock(return_value={'91':'Иван'})),patch.object(w,'bitrix',AsyncMock(return_value={'task':{'id':123}})),patch('bitrix_schedule._profile',return_value={'url':'https://example.com/rest/1/secret/'})]
        for p in self.patches:p.start();self.addCleanup(p.stop)
        c.initialize();t.init()
    async def draft(self):
        await t.execute('task_save',{'material_id':'m','title':'Проверить','assignee':'91'})
        return t.rows()[0]
    async def test_draft_never_creates_remote(self):
        r=await self.draft();w.bitrix.assert_not_awaited();self.assertEqual(r['state'],'draft')
    async def test_preview_is_read_only(self):
        r=await self.draft();await t.execute('task_preview',{'ids':[r['id']]});self.assertEqual([call.args[0] for call in w.bitrix.await_args_list],['tasks.task.getFields'])
    async def test_confirm_once(self):
        r=await self.draft();p=await t.execute('task_preview',{'ids':[r['id']]});await t.execute('task_confirm',{'token':p['token']})
        with self.assertRaises(ValueError):await t.execute('task_confirm',{'token':p['token']})
        self.assertEqual(sum(x.args[0]=='tasks.task.add' for x in w.bitrix.await_args_list),1);self.assertEqual(t.rows()[0]['state'],'created')
    async def test_timeout_blocks_retry(self):
        r=await self.draft();p=await t.execute('task_preview',{'ids':[r['id']]});w.bitrix.side_effect=TimeoutError();await t.execute('task_confirm',{'token':p['token']});self.assertEqual(t.rows()[0]['state'],'attention')
        w.bitrix.side_effect=None
        with self.assertRaises(ValueError):await t.execute('task_preview',{'ids':[r['id']]})
    async def test_changed_draft_blocks_old_confirmation(self):
        r=await self.draft();p=await t.execute('task_preview',{'ids':[r['id']]});await t.execute('task_save',{'id':r['id'],'version':1,'material_id':'m','title':'Другое','assignee':'91'})
        with self.assertRaises(ValueError):await t.execute('task_confirm',{'token':p['token']})
        self.assertFalse(any(x.args[0]=='tasks.task.add' for x in w.bitrix.await_args_list))
    async def test_missing_scope_blocks_preview(self):
        r=await self.draft();w.bitrix.side_effect=ValueError('insufficient_scope')
        with self.assertRaisesRegex(ValueError,'Задачи'):await t.execute('task_preview',{'ids':[r['id']]})
    async def test_remove_and_restore(self):
        r=await self.draft();await t.execute('task_remove',{'id':r['id']});self.assertEqual(t.rows()[0]['state'],'discarded');await t.execute('task_restore',{'id':r['id']});self.assertEqual(t.rows()[0]['state'],'draft')

    def test_explicit_deadline_parsed(self):
        self.assertEqual(t.source_deadline('- Срок: 2026-11-21'),'2026-11-21')
        self.assertEqual(t.source_deadline('- **Срок:** 21.11.2026'),'2026-11-21')
        self.assertEqual(t.source_deadline('- Срок: 2026-02-31'),'')
        self.assertEqual(t.source_deadline('- Срок: к пятнице'),'')
    async def test_import_keeps_and_repairs_deadline_without_duplicates(self):
        with patch.object(w,'snapshot',AsyncMock(return_value={'text':'## Задачи встречи\n### Проверить\nТекст\n- Срок: 2026-11-21\n'})):
            await t.execute('task_import',{'material_id':'m'});r=t.rows()[0];self.assertEqual(r['value']['deadline'],'2026-11-21')
            await t.execute('task_import',{'material_id':'m'});self.assertEqual(len(t.rows()),1)

    async def test_all_imported_tasks_keep_own_dates(self):
        text='## Задачи встречи\n### Первая\nОписание\n- Срок: 2026-11-26\n### Вторая\nОписание\n- Срок: 27.11.2026\n### Третья\nБез даты\n'
        with patch.object(w,'snapshot',AsyncMock(return_value={'text':text})):
            await t.execute('task_import',{'material_id':'m'})
        self.assertEqual({r['value']['title']:r['value']['deadline'] for r in t.rows()},{'Первая':'2026-11-26','Вторая':'2026-11-27','Третья':''})

    async def test_legacy_missing_dates_repaired_even_after_other_edits(self):
        r=await self.draft()
        with c.connect() as db:
            db.execute('DELETE FROM web_task_meta')
            db.execute('UPDATE web_task_drafts SET version=3')
        with patch.object(w,'snapshot',AsyncMock(return_value={'text':'## Задачи встречи\n### Проверить\nТекст\n- Срок: 2026-11-26\n'})):
            await t.repair_legacy_deadlines()
        value=t.rows()[0]['value'];self.assertEqual(value['deadline'],'2026-11-26');self.assertEqual(value['assignee'],'91')

    async def test_manual_clear_survives_import_and_legacy_repair(self):
        text='## Задачи встречи\n### Проверить\nТекст\n- Срок: 2026-11-26\n'
        with patch.object(w,'snapshot',AsyncMock(return_value={'text':text})):
            await t.execute('task_import',{'material_id':'m'});r=t.rows()[0]
            await t.execute('task_save',{'id':r['id'],'version':r['version'],'material_id':'m','title':'Проверить','deadline':''})
            await t.execute('task_import',{'material_id':'m'});await t.repair_legacy_deadlines()
        self.assertEqual(t.rows()[0]['value']['deadline'],'')

    async def test_sync_reads_status_without_remote_mutation(self):
        r=await self.draft();p=await t.execute('task_preview',{'ids':[r['id']]});await t.execute('task_confirm',{'token':p['token']})
        w.bitrix.reset_mock();w.bitrix.return_value={'task':{'id':'123','status':'5','deadline':'2026-11-26T18:00:00+03:00','responsibleId':'91'}}
        result=await t.execute('task_sync',{})
        self.assertEqual(result['updated'],1);self.assertEqual(t.rows()[0]['remote']['status'],'5')
        self.assertEqual([call.args[0] for call in w.bitrix.await_args_list],['tasks.task.getFields','tasks.task.get'])
        w.bitrix.side_effect=TimeoutError()
        with self.assertRaises(ValueError):await t.execute('task_sync',{})
        self.assertEqual(t.rows()[0]['remote']['status'],'5')

    async def test_empty_sync_does_not_call_bitrix(self):
        await self.draft();await t.execute('task_sync',{});w.bitrix.assert_not_awaited()

    async def remote_fixture(self):
        r=await self.draft()
        with c.connect() as db:db.execute("UPDATE web_task_drafts SET state='created',remote_id=123 WHERE id=?",(r['id'],))
        self.remote={'id':'123','title':'Проверить','description':'Текст','responsibleId':'91','deadline':'2026-11-28T15:00:00+03:00','status':'2','groupId':'0'}
        async def api(method,payload):
            if method=='tasks.task.get':return {'task':dict(self.remote)}
            if method=='tasks.task.update':
                for field,key in [('TITLE','title'),('DESCRIPTION','description'),('RESPONSIBLE_ID','responsibleId'),('DEADLINE','deadline')]:
                    if field in payload['fields']:self.remote[key]=str(payload['fields'][field])
                return {'task':dict(self.remote)}
            return {}
        w.bitrix.side_effect=api
        fresh=await t.execute('task_remote_read',{'id':r['id']})
        val={**fresh['value'],'description':'Новый текст','id':r['id'],'fingerprint':fresh['fingerprint']}
        return r,val

    async def test_remote_edit_confirm_once_preserves_deadline_time(self):
        r,val=await self.remote_fixture();p=await t.execute('task_remote_preview',val)
        self.assertFalse(any(call.args[0]=='tasks.task.update' for call in w.bitrix.await_args_list))
        await t.execute('task_remote_confirm',{'token':p['token']})
        writes=[call for call in w.bitrix.await_args_list if call.args[0]=='tasks.task.update']
        self.assertEqual(len(writes),1);self.assertEqual(writes[0].args[1]['fields'],{'DESCRIPTION':'Новый текст'})
        with self.assertRaises(ValueError):await t.execute('task_remote_confirm',{'token':p['token']})
        self.assertEqual(t.rows()[0]['value']['description'],'Новый текст')

    async def test_remote_changed_since_preview_blocks_write(self):
        r,val=await self.remote_fixture();p=await t.execute('task_remote_preview',val)
        self.remote['title']='Правка коллеги'
        with self.assertRaisesRegex(ValueError,'изменилась'):await t.execute('task_remote_confirm',{'token':p['token']})
        self.assertFalse(any(call.args[0]=='tasks.task.update' for call in w.bitrix.await_args_list))

    async def test_unknown_remote_edit_blocks_retry_and_reconciles_read(self):
        r,val=await self.remote_fixture();p=await t.execute('task_remote_preview',val)
        original=w.bitrix.side_effect
        async def uncertain(method,payload):
            result=await original(method,payload)
            if method=='tasks.task.update':raise TimeoutError()
            return result
        w.bitrix.side_effect=uncertain
        with self.assertRaisesRegex(ValueError,'не подтверждено'):await t.execute('task_remote_confirm',{'token':p['token']})
        with self.assertRaises(ValueError):await t.execute('task_remote_confirm',{'token':p['token']})
        w.bitrix.side_effect=original
        fresh=await t.execute('task_remote_read',{'id':r['id']})
        self.assertEqual(fresh['value']['description'],'Новый текст')
        with c.connect() as db:self.assertEqual(db.execute('SELECT state FROM web_task_edits').fetchone()[0],'done')

    async def test_remote_edit_rejects_local_draft(self):
        r=await self.draft()
        with self.assertRaises(ValueError):await t.execute('task_remote_read',{'id':r['id']})
        w.bitrix.assert_not_awaited()
