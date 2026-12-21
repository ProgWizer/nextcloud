import os,unittest
from unittest.mock import patch,AsyncMock
import openai_pipeline as pipeline,web_templates as styles
class Payload(unittest.IsolatedAsyncioTestCase):
    async def test_selected_style_is_in_actual_request_with_mandatory_rules(self):
        import aiohttp,prompt_settings
        captured={}
        class Stop(Exception):pass
        class Session:
            async def __aenter__(self):return self
            async def __aexit__(self,*args):pass
            def post(self,*args,**kwargs):captured.update(kwargs['json']);raise Stop()
        token=styles.active_prompt.set('CUSTOM_LOGISTICS_STYLE')
        try:
            with patch.dict(os.environ,{'OPENAI_API_KEY':'test-only'}),patch.object(prompt_settings,'editable_prompt',AsyncMock(return_value='BASE_PROMPT')),patch.object(aiohttp,'ClientSession',return_value=Session()),patch.object(pipeline,'proxy_options',return_value={}):
                with self.assertRaises(Stop):await pipeline.create_meeting_draft('CHECKED_TEXT')
        finally:styles.active_prompt.reset(token)
        self.assertIn('BASE_PROMPT',captured['instructions']);self.assertIn('CUSTOM_LOGISTICS_STYLE',captured['instructions'])
        self.assertIn('Обязательные правила',captured['instructions']);self.assertEqual(captured['input'],'CHECKED_TEXT');self.assertFalse(captured['store'])
