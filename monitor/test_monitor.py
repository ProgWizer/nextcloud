from datetime import datetime,timezone
from contextlib import closing
from http.server import BaseHTTPRequestHandler
import json
from pathlib import Path
import os
import socketserver
import sqlite3
import tempfile
import threading
import types
import unittest
from unittest.mock import patch
import monitor

NOW=1791692400
SECRET='PRIVATE_TEXT_OR_TOKEN_MUST_NOT_ESCAPE'
def stamp(now):return datetime.fromtimestamp(now,timezone.utc).strftime('%Y%m%dT%H%M%SZ')

class Reader:
    def __init__(self):self.states={}
    def inspect(self,name):
        if name in self.states:return dict(self.states[name])
        return {'running':True,'health':'healthy','oom_killed':False,'restart_count':0}

class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.directory=tempfile.TemporaryDirectory()
        self.root=Path(self.directory.name)
        self.settings=monitor.Settings({'MONITOR_BACKUP_PATH':str(self.root/'backups'),
            'MONITOR_DB_PATH':str(self.root/'queue.sqlite3'),'MONITOR_STATE_PATH':str(self.root/'state')})
        self.settings.backups.mkdir()
        self.reader=Reader()
        self.latest={'created_utc':stamp(NOW-3600),'encrypted':True,'services_restored':True,'ignored_private':SECRET}
        self.write_latest()
        with closing(sqlite3.connect(self.settings.database)) as db,db:
            db.executescript('CREATE TABLE media_jobs(state TEXT,created_at INTEGER,updated_at INTEGER,private_text TEXT);'
                             'CREATE TABLE telegram_receipts(phase TEXT,payload_json TEXT);')
            db.execute('INSERT INTO media_jobs VALUES(?,?,?,?)',('done',NOW-20,NOW-10,SECRET))
            db.execute('INSERT INTO telegram_receipts VALUES(?,?)',('done',SECRET))
        self.disk=patch('monitor.shutil.disk_usage',return_value=types.SimpleNamespace(free=9*1024**3,total=100*1024**3))
        self.disk.start()
    def tearDown(self):self.disk.stop();self.directory.cleanup()
    def write_latest(self):
        (self.settings.backups/'latest.json').write_text(json.dumps(self.latest))
    def collect(self):return monitor.collect(self.settings,self.reader,NOW)
    def codes(self):return {a['code'] for a in self.collect()['alerts']}
    def journal(self):
        value={'created_utc':stamp(NOW-30),'names':{role:self.settings.containers[role] for role in ['app','db','cron','bot','telegram']}}
        (self.settings.backups/'active.json').write_text(json.dumps(value))
        return value

    def test_healthy_status_has_no_private_payload_and_does_not_write_database(self):
        original=self.settings.database.read_bytes()
        result=self.collect()
        self.assertTrue(result['ok']);self.assertNotIn(SECRET,json.dumps(result))
        self.assertEqual(original,self.settings.database.read_bytes())
        self.assertFalse(result['tls_checked']);self.assertFalse(result['notification_recipient_configured'])

    def test_stale_unencrypted_and_incomplete_backup_alert(self):
        self.latest.update(created_utc=stamp(NOW-27*3600),encrypted=False,services_restored=False)
        self.write_latest()
        self.assertTrue({'backup_stale','backup_incomplete'}<=self.codes())

    def test_missing_or_corrupt_backup_does_not_leak_exception(self):
        (self.settings.backups/'latest.json').write_text(SECRET)
        self.assertIn('backup_metadata_unavailable',self.codes())
        self.assertNotIn(SECRET,json.dumps(self.collect()))

    def test_low_disk_alert(self):
        with patch('monitor.shutil.disk_usage',return_value=types.SimpleNamespace(free=1,total=100)):
            self.assertIn('disk_low',self.codes())

    def test_stopped_unhealthy_and_oom_are_distinct(self):
        self.reader.states[self.settings.containers['app']]={'running':False,'health':'unhealthy','oom_killed':True,'restart_count':1}
        self.reader.states[self.settings.containers['bot']]={'running':True,'health':'unhealthy','oom_killed':False,'restart_count':0}
        self.assertTrue({'service_stopped','service_unhealthy','service_oom'}<=self.codes())

    def test_expected_backup_downtime_does_not_alarm(self):
        self.journal()
        for role in ['app','bot','cron','telegram']:
            self.reader.states[self.settings.containers[role]]={'running':False,'health':'unhealthy','oom_killed':False,'restart_count':0}
        result=self.collect();self.assertTrue(result['ok']);self.assertTrue(result['maintenance_expected'])

    def test_dead_backup_does_not_hide_service_failure(self):
        self.journal()
        for role in ['app','backup']:
            self.reader.states[self.settings.containers[role]]={'running':False,'health':'healthy','oom_killed':False,'restart_count':0}
        self.assertTrue({'maintenance_requires_attention','service_stopped'}<=self.codes())

    def test_stale_or_wrong_maintenance_journal_does_not_hide_failure(self):
        value=self.journal();value['created_utc']=stamp(NOW-8000)
        (self.settings.backups/'active.json').write_text(json.dumps(value))
        self.assertIn('maintenance_requires_attention',self.codes())
        value['created_utc']=stamp(NOW-10);value['names']['app']='another-instance'
        (self.settings.backups/'active.json').write_text(json.dumps(value))
        self.assertIn('maintenance_requires_attention',self.codes())

    def test_old_waiting_and_running_jobs_alert(self):
        with closing(sqlite3.connect(self.settings.database)) as db,db:
            db.execute('INSERT INTO media_jobs VALUES(?,?,?,?)',('queued',NOW-22000,NOW-22000,SECRET))
            db.execute('INSERT INTO media_jobs VALUES(?,?,?,?)',('running',NOW-16000,NOW-16000,SECRET))
        self.assertTrue({'queue_waiting_too_long','queue_running_too_long'}<=self.codes())

    def test_invalid_uploads_and_owner_attention_are_counts_without_alarm(self):
        with closing(sqlite3.connect(self.settings.database)) as db,db:
            db.execute('INSERT INTO media_jobs VALUES(?,?,?,?)',('failed',NOW-100000,NOW-100000,SECRET))
            db.execute('INSERT INTO telegram_receipts VALUES(?,?)',('attention',SECRET))
        result=self.collect();self.assertTrue(result['ok'])
        self.assertEqual(result['queue']['states']['failed'],1)
        self.assertEqual(result['queue']['receipt_states']['attention'],1)

    def test_missing_database_is_not_created(self):
        self.settings.database.unlink()
        self.assertIn('queue_metrics_unavailable',self.codes())
        self.assertFalse(self.settings.database.exists())

    @unittest.skipUnless(os.name=='posix','Descriptor accounting requires Linux')
    def test_polling_releases_database_file_descriptors(self):
        before=len(list(Path('/proc/self/fd').iterdir()))
        for _ in range(30):monitor.queue_metrics(self.settings.database,NOW)
        self.assertEqual(before,len(list(Path('/proc/self/fd').iterdir())))

    def test_health_rejects_stale_status(self):
        monitor.save(self.settings,self.collect())
        self.assertTrue(monitor.health(self.settings,NOW+30))
        self.assertFalse(monitor.health(self.settings,NOW+300))

    def test_health_rejects_current_alert(self):
        self.latest['encrypted']=False;self.write_latest()
        monitor.save(self.settings,self.collect())
        self.assertFalse(monitor.health(self.settings,NOW+1))

    @unittest.skipUnless(os.name=='posix','O_NOFOLLOW requires Linux')
    def test_metadata_symlink_is_rejected(self):
        target=self.root/'private.json';target.write_text(json.dumps(self.latest))
        (self.settings.backups/'latest.json').unlink();(self.settings.backups/'latest.json').symlink_to(target)
        self.assertIn('backup_metadata_unavailable',self.codes())

    def test_configuration_rejects_identifier_injection_and_invalid_limits(self):
        for values in [{'BOT_CONTAINER':'nc/exec'},{'BOT_CONTAINER':'nc\nsecret'},
                       {'MONITOR_INTERVAL_SECONDS':'0'},{'MONITOR_INTERVAL_SECONDS':'99999'},
                       {'MONITOR_MIN_FREE_GIB':'-1'},{'MONITOR_RUNNING_MAX_SECONDS':'nan'},
                       {'BOT_CONTAINER':'nextcloud-app'}]:
            with self.subTest(values=values),self.assertRaises(ValueError):monitor.Settings(values)

    @unittest.skipUnless(os.name=='posix','Unix socket fixture requires Linux')
    def test_native_docker_reader_uses_only_get_and_discards_sensitive_fields(self):
        calls=[]
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                calls.append((self.command,self.path))
                body=json.dumps({'Config':{'Env':[SECRET]},'State':{'Running':True,'OOMKilled':False,
                    'Health':{'Status':'healthy','Log':[SECRET]}},'RestartCount':0}).encode()
                self.send_response(200);self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
            def log_message(self,*args):pass
        server=socketserver.UnixStreamServer(str(self.root/'docker.sock'),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            reader=monitor.DockerReader(str(self.root/'docker.sock'))
            result=reader.inspect('fixture-bot')
            self.assertTrue(result['running']);self.assertNotIn(SECRET,json.dumps(result))
            self.assertEqual(calls,[('GET','/containers/fixture-bot/json')])
            with self.assertRaises(ValueError):reader.inspect('../containers/private')
            self.assertEqual(len(calls),1)
        finally:server.shutdown();server.server_close();thread.join(timeout=2)

if __name__=='__main__':unittest.main()
