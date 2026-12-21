import unittest
from unittest.mock import patch,AsyncMock
from presentation import describe
import web_workflow

def item(**kwargs):
    return dict(status='failed',generation_state='ready',has_protocol=False,has_checked=False,
                has_raw=False,failure_stage='no_speech',**kwargs)

class StatusTests(unittest.TestCase):
    def test_no_speech_is_specific(self):
        result=describe(item(),{}, {},{})
        self.assertEqual(result['state_label'],'Речь не распознана')
        self.assertIn('разборчивую речь',result['error_detail'])
    def test_unknown_failure_is_not_guessed(self):
        source=item();source['failure_stage']='unknown'
        result=describe(source,{}, {},{})
        self.assertIn('не сохранена',result['error_detail'])
    def test_active_processing_does_not_show_previous_error(self):
        result=describe(item(),{}, {},{'state':'running','phase':'transcription'})
        self.assertEqual(result['state'],'processing')
        self.assertEqual(result['stage'],'Распознаю речь')
        self.assertEqual(result['error_detail'],'')
    def test_web_and_calendar_sources_are_distinguished(self):
        result=describe(item(),{'event_id':'web:one','creator_id':'103'},{'state':'done'}, {})
        self.assertEqual(result['source'],'Сайт — ссылка на Телемост')
        result=describe(item(),{'event_id':'123','creator_id':'103'},{'state':'done'}, {})
        self.assertEqual(result['source'],'Битрикс24 — календарь')
        self.assertEqual(result['organizer'],'Транскрибатор')

class PickerTests(unittest.IsolatedAsyncioTestCase):
    async def test_empty_picker_collects_all_departments_and_deduplicates(self):
        async def response(method,payload):
            if method=='im.search.department.list': return [{'id':1},{'id':2}]
            return {'1':[{'id':103,'name':'Service','active':True}],
                    '2':[{'id':103,'name':'Service'},{'id':5,'name':'Other'},{'id':9,'name':'Inactive','active':False}]}
        with patch.object(web_workflow,'bitrix',side_effect=response) as api:
            result=await web_workflow.people('')
            self.assertEqual({p['id'] for p in result},{'103','5'})
            self.assertEqual(api.call_args_list[0].args[0],'im.search.department.list')
    async def test_search_uses_name_and_offset(self):
        with patch.object(web_workflow,'bitrix',new_callable=AsyncMock,return_value=[]) as api:
            await web_workflow.people('Александр',30)
            self.assertEqual(api.call_args.args[0],'im.search.user.list')
            self.assertEqual(api.call_args.args[1]['OFFSET'],30)
