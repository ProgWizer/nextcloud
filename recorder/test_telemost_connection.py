import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from telemost_connection import RTC_OBSERVER,rtc_health,has_connection,post_call
import telemost_browser as capture


class ConnectionTests(unittest.TestCase):
    def test_connected_media_overrides_missing_controls(self):
        self.assertTrue(has_connection(False,{'connected':1,'failed':2}))

    def test_failed_connection_overrides_visible_controls(self):
        self.assertFalse(has_connection(True,{'connected':0,'failed':1}))

    def test_unknown_does_not_invent_disconnection(self):
        self.assertTrue(has_connection(True,{}))
        self.assertFalse(has_connection(False,{}))

    def test_rating_needs_trusted_home_route(self):
        page=SimpleNamespace(url='https://evil.example/@/chats',get_by_text=lambda *a,**k:SimpleNamespace(is_visible=lambda:True))
        self.assertFalse(post_call(page))
        page.url='https://telemost.yandex.ru/j/12345678901234'
        self.assertFalse(post_call(page))
        page.url='https://telemost.yandex.ru/@/chats'
        self.assertTrue(post_call(page))

    def test_360_redirect_and_untrusted_origins(self):
        page=SimpleNamespace(get_by_text=lambda *a,**k:SimpleNamespace(is_visible=lambda:True))
        for origin, trusted in [('https://telemost.360.yandex.ru', True),
                                ('https://telemost.360.yandex.ru.example.org', False),
                                ('http://telemost.360.yandex.ru', False)]:
            page.url=origin+'/@/chats'
            page.frames=[SimpleNamespace(url=page.url)]
            self.assertEqual(bool(capture.frames(page)),trusted)
            self.assertEqual(post_call(page),trusted)

    def test_rtc_probe_does_not_return_identifiers(self):
        frame=SimpleNamespace(url='https://telemost.yandex.ru/j/12345678901234',
            locator=lambda selector:SimpleNamespace(get_attribute=lambda *a,**k:
                json.dumps({'known':True,'connected':1,'failed':0,'disconnected':0,'sdp':'private'})))
        self.assertEqual(rtc_health(SimpleNamespace(frames=[frame])),
            {'known':True,'connected':1,'failed':0,'disconnected':0})


class BrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        cls.pw=sync_playwright().start()
        # Test container has no external network; these are synthetic pages.
        cls.browser=cls.pw.chromium.launch(channel='chrome',headless=True,chromium_sandbox=True,
            args=['--autoplay-policy=no-user-gesture-required'])

    @classmethod
    def tearDownClass(cls):
        cls.browser.close();cls.pw.stop()

    def test_sidebar_microphone_is_not_a_meeting_control(self):
        from telemost_browser import mute_devices, CaptureError
        page=self.browser.new_page()
        self.addCleanup(page.close)
        page.set_content("""<div class="yamb-call-widget-placement">
          <button onclick="this.remove()">Выключить микрофон</button></div>
          <button onclick="this.innerText='Включить микрофон'">Выключить микрофон</button>
          <button onclick="this.innerText='Включить камеру'">Выключить камеру</button>""")
        def check(condition, seconds, error):
            if condition() is None:
                raise CaptureError(error)
        mute_devices(page.main_frame, check)
        mute_devices(page.main_frame, check)
        self.assertEqual(page.locator("div button").count(), 1)
        page.evaluate("document.body.insertAdjacentHTML('beforeend','<button>Выключить микрофон</button>')")
        with self.assertRaisesRegex(CaptureError, "device_state"):
            mute_devices(page.main_frame, check)

    def scenario(self,kind):
        counts={'joins':0,'pages':0}
        with tempfile.TemporaryDirectory() as temp:
            run=Path(temp)/uuid.uuid4().hex;run.mkdir()
            context=self.browser.new_context()
            context.add_init_script(RTC_OBSERVER)
            timers=[]
            def joined(source):
                counts['joins']+=1
                if kind=='hidden' or (kind=='reconnect' and counts['joins']==2):
                    timer=threading.Timer(2,lambda:(run/'stop.json').write_text('{}'))
                    timers.append(timer);timer.start()
            context.expose_binding('joined',joined)
            def route(request):
                counts['pages']+=1
                action={
                    'empty':'',
                    'hidden':"document.querySelector('#end').remove()",
                    'removed':"document.body.innerHTML='<h1>Вас удалили из встречи</h1>'",
                    'post_call':"history.replaceState(null,'','/@/chats');document.body.innerHTML='<h1>Оцените качество связи</h1>'",
                    'reconnect':"window.connection='failed'" if counts['pages']==1 else '',
                }[kind]
                body='''<meta charset="utf-8"><input aria-label="Имя">
                <button>Включить микрофон</button><button>Включить камеру</button>
                <button onclick="join()">Подключиться</button><script>
                function join(){document.body.innerHTML='<button id="end">Выйти из встречи</button><button aria-label="Участники">2</button><button>Включить микрофон</button><button>Включить камеру</button>';
                window.connection='connected';window.pc=new RTCPeerConnection({iceServers:[]});
                Object.defineProperty(pc,'connectionState',{get:()=>window.connection});
                joined();setTimeout(()=>{ACTION},600);}
                </script>'''.replace('ACTION',action)
                if kind=='empty':body=body.replace('aria-label="Участники">2','aria-label="Участники">1')
                request.fulfill(status=200,content_type='text/html',body=body)
            context.route('https://telemost.yandex.ru/**',route)
            audio=SimpleNamespace(mode='local_screen',display='test',start=lambda:None,checkpoint=lambda:None,stop=lambda:None)
            def recovered(run,max_bytes,reason,partial=True):
                return {'reason':reason,'partial':partial,'phase':'ready'}
            original=capture.CallMonitor
            class FastMonitor(original):
                def __init__(self,**settings):
                    super().__init__(initial_wait=.1 if kind=='empty' else settings.get('initial_wait',600),empty_after_join=settings.get('empty_after_join',60))
                def observe(self,has_call,count,now,**kw):
                    if not has_call:self.disconnected_since=now-46
                    return super().observe(has_call,count,now,**kw)
            try:
                with patch('telemost_audio.recover',side_effect=recovered),patch.object(capture,'CallMonitor',FastMonitor):
                    result=capture.record_in_context(context,'https://telemost.yandex.ru/j/12345678901234',run,15,1024,audio)
                health=json.loads((run/'connection-health.json').read_text())
                return result,health,counts
            finally:
                for timer in timers:timer.cancel();timer.join()
                context.close()

    def test_hidden_controls_do_not_end_connected_call(self):
        result,health,counts=self.scenario('hidden')
        self.assertEqual(result['reason'],'user_stop');self.assertFalse(result['partial'])
        self.assertEqual(counts['joins'],1);self.assertEqual(health['reconnect_attempts'],0)

    def test_initially_empty_call_finishes_failed_not_ready_for_asr(self):
        result,health,counts=self.scenario('empty')
        self.assertEqual(result['reason'],'empty_meeting')
        self.assertEqual(result['phase'],'failed')
        self.assertFalse(health['seen_others'])
        self.assertEqual(counts['joins'],1)

    def test_removed_bot_does_not_rejoin(self):
        result,health,counts=self.scenario('removed')
        self.assertEqual(result['reason'],'removed');self.assertTrue(result['partial'])
        self.assertEqual(counts['joins'],1)

    def test_rating_is_not_mislabelled_network_failure_or_full_recording(self):
        result,health,counts=self.scenario('post_call')
        self.assertEqual(result['reason'],'call_closed');self.assertTrue(result['partial'])
        self.assertEqual(counts['joins'],1)

    def test_failed_rtc_rejoins_once_and_retains_gap(self):
        result,health,counts=self.scenario('reconnect')
        self.assertEqual(counts['joins'],2);self.assertEqual(health['reconnect_attempts'],1)
        self.assertEqual(result['reason'],'connection_gap');self.assertTrue(result['partial'])

    def test_observer_preserves_native_constructor_and_configuration(self):
        context=self.browser.new_context();context.add_init_script(RTC_OBSERVER)
        try:
            page=context.new_page();page.goto('about:blank')
            result=page.evaluate('''() => {const pc=new RTCPeerConnection({iceServers:[]});
                const valid=pc instanceof RTCPeerConnection && pc.getConfiguration().iceServers.length===0;
                pc.close();return valid;}''')
            self.assertTrue(result)
        finally:context.close()


if __name__=='__main__':unittest.main()
