import os,tempfile,unittest
from unittest.mock import patch,AsyncMock
from types import SimpleNamespace
import web_templates as styles,web_commands as commands,web_workflow as w

class Templates(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.env=patch.dict(os.environ,{'WEB_STATE_PATH':self.temp.name});self.env.start();self.addCleanup(self.env.stop)
        commands.initialize()
    async def test_selected_prompt_reaches_model_and_context_is_reset(self):
        item={'id':'one','checked_text':'checked','created_at':1}
        async def create(*args,**kwargs):
            self.assertEqual(styles.active_prompt.get(),'custom prompt');return {},{}
        with patch.object(styles,'read',AsyncMock(return_value={'text':'custom prompt'})):
            await styles.generate(SimpleNamespace(create_meeting_draft=create),item)
        self.assertEqual(styles.active_prompt.get(),'')
    async def test_selection_does_not_modify_completed_protocol(self):
        item={'id':'one','generation_state':'done'}
        with patch.object(styles,'catalog',AsyncMock(return_value=['Default','Logistics'])):
            await styles.choose(item,'Logistics')
        self.assertEqual(styles.selected(item),'Logistics')
    async def test_running_generation_cannot_change_selection(self):
        with patch.object(styles,'catalog',AsyncMock(return_value=['Default'])):
            with self.assertRaises(ValueError):await styles.choose({'id':'one','generation_state':'generating'},'Default')
    def test_template_name_cannot_escape_settings_folder(self):
        with self.assertRaises(ValueError):styles.valid('../outside')

    async def test_model_failure_keeps_previous_protocol(self):
        import workflow_store as store
        from pathlib import Path
        with patch.dict(os.environ,{'REVIEW_DB_PATH':str(Path(self.temp.name)/'bot.sqlite3')}):
            store.initialize();ident=store.create_material(103,'Meeting','meeting')
            store.update_material(ident,103,status='passed',checked_text='Checked')
            store.update_material(ident,103,protocol_text='Previous')
            with store._connect() as db:db.execute("UPDATE materials SET generation_state='done' WHERE id=?",(ident,))
            item=store.get_material(ident,103)
            with patch.object(w,'snapshot',AsyncMock(return_value={'version':'v'})),patch.object(styles,'generate',AsyncMock(side_effect=RuntimeError('model timeout'))),patch.object(w,'save',AsyncMock()) as save:
                with self.assertRaises(RuntimeError):await w.regenerate(item,{'version':'v'})
                save.assert_not_awaited()
            saved=store.get_material(ident,103)
            self.assertEqual(saved['protocol_text'],'Previous');self.assertEqual(saved['generation_state'],'done')
    async def test_preview_uses_display_title_and_project_folder(self):
        item={'id':'meeting','source_name':'Телемост · Входящие','created_at':1795534920,'protocol_text':'Old','generation_state':'done','storage_folder':w.projects.ROOT+'/Project/24-11-2026/Meeting'}
        with patch.object(w,'snapshot',AsyncMock(return_value={'version':'v','text':'# Протокол встречи\nText'})),patch.object(w,'participant_ids',return_value=['103']),patch.object(w,'names',AsyncMock(return_value={'103':'Service'})),patch.object(w.projects,'catalogue',AsyncMock(return_value=[{'id':123,'title':'Project'}])),patch.object(w.identity,'server_url',return_value='https://nextcloud.po.example.ru'):
            preview=await w.preview(item)
        self.assertNotIn('«Входящие»',preview['text']);self.assertIn('Встреча —',preview['text']);self.assertIn('/f/123',preview['text'])
        with commands.connect() as db:
            import json
            plan=json.loads(db.execute('SELECT payload FROM previews').fetchone()[0])['plan']
        self.assertIn('[url=https://nextcloud.po.example.ru/f/123]',plan['103'])

    def test_last_delivery_is_scoped_and_persistent(self):
        import json,time
        for ident,material,message in [('a','one','Delivered'),('b','other','Other')]:
            commands.enqueue(ident,'confirm',{'material_id':material,'token':'x'})
            commands.finish(ident,'done',{'message':message,'delivery':{'sent':1,'uncertain':0}})
        self.assertEqual(w.last_delivery('one')['message'],'Delivered')
        self.assertIsNone(w.last_delivery('missing'))
