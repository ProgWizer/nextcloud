import json,os,tempfile,time,unittest
from unittest.mock import patch
import web_commands as c
import activity as a

class Activity(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        p=patch.dict(os.environ,{'WEB_STATE_PATH':self.tmp.name});p.start();self.addCleanup(p.stop);c.initialize()
        self.meetings=[{'id':'m','title':'Планёрка','state':'ready'}]
    def command(self,key,action,state='done',result=None,created=1):
        c.enqueue(key,action,{'material_id':'m','text':'SECRET TEXT','token':'SECRET TOKEN'})
        c.finish(key,state,result or {})
        with c.connect() as db:db.execute('UPDATE commands SET created=? WHERE id=?',(created,key))
    def preview(self,key,used=0,created=1):
        with c.connect() as db:db.execute('INSERT INTO previews VALUES(?,?,?,?,?,?)',(key,'m','hash',json.dumps({'plan':{'91':'SECRET TEXT'},'token':'SECRET TOKEN'}),created,used))
    def test_reads_not_in_history_and_secrets_not_returned(self):
        self.command('a','people');self.command('b','save')
        r=a.data(self.meetings,{});self.assertEqual(r['total'],1);self.assertNotIn('SECRET',json.dumps(r));self.assertEqual(r['items'][0]['title'],'Планёрка')
    def test_running_action_survives_new_read(self):
        self.command('a','regenerate','running');self.assertEqual(a.data(self.meetings,{})['pending'][0]['state'],'running')
        self.assertEqual(a.data(self.meetings,{})['pending_total'],1)
    def test_latest_used_preview_suppresses_abandoned_earlier(self):
        self.preview('old',created=1);self.preview('latest',used=1,created=2)
        self.assertEqual(a.data(self.meetings,{})['pending_total'],0)
    def test_expired_preview_is_not_sent(self):
        self.preview('a');r=a.data(self.meetings,{})
        self.assertEqual(r['pending_total'],0);self.assertIn('не отправлялись',r['items'][0]['detail']);self.assertNotIn('SECRET',json.dumps(r))
        with c.connect() as db:self.assertEqual(db.execute('SELECT used FROM previews').fetchone()[0],0)
    def test_successful_retry_clears_old_error_from_pending_only(self):
        self.command('a','regenerate','error',{'error':'Failed'},1);self.command('b','regenerate','done',created=2)
        r=a.data(self.meetings,{});self.assertEqual(r['total'],2);self.assertEqual(r['pending_total'],0)
    def test_uncertain_delivery_needs_attention_and_filter(self):
        self.command('a','confirm','done',{'delivery':{'uncertain':1}})
        self.assertEqual(a.data(self.meetings,{'state':'error','q':'Планёрка'})['total'],1)
