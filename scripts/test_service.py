"""Verify service maintenance with a fake Docker; no real services or credentials."""
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

FAKE = r'''#!/usr/bin/env python3
import json, os, pathlib, sys
args=sys.argv[1:]
root=pathlib.Path(os.environ['SERVICE_TEST_STATE'])
with (root/'calls').open('a') as out: out.write(json.dumps(args)+'\n')
if 'config' in args and '--format' in args:
 print(json.dumps({'services':{'backup':{'environment':{'BACKUP_ENABLED':os.environ.get('TEST_BACKUP_ENABLED','1'),'BACKUP_STARTUP_TIMEOUT_SECONDS':'60'}}}}))
if 'run' in args and '/deploy-config.py' in args:
 config=json.load(sys.stdin)
 if args[-1]=='backup-enabled':print(config['services']['backup']['environment']['BACKUP_ENABLED'])
 else:print(60)
if 'preflight' in args and os.environ.get('FAIL_PREFLIGHT'):sys.exit(17)
if 'up' in args and os.environ.get('FAIL_UP'):sys.exit(18)
'''

class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='service test ')
        self.base=Path(self.temp.name)
        self.project=self.base/'Проект с пробелом'
        source=Path(__file__).resolve().parents[1]
        for folder in ['scripts','backup','monitor','tgbot','database']:
            (self.project/folder).mkdir(parents=True)
        for name in ['service.sh','deploy-config.py']:
            shutil.copy(source/'scripts'/name,self.project/'scripts'/name)
        shutil.copy(source/'database/deploy.sh',self.project/'database/deploy.sh')
        for name in ['.env','docker-compose.yml','tgbot/.env','tgbot/compose.yml',
                     'tgbot/compose.fast.yml','backup/compose.yml','monitor/compose.yml']:
            (self.project/name).write_text('synthetic fixture\n')
        for name in ['scripts/deploy.sh','monitor/deploy.sh']:
            path=self.project/name
            path.write_text('#!/bin/bash\nprintf "%s\\n" "$*" > "$SERVICE_TEST_STATE/delegated"\n')
        bin_dir=self.base/'bin';bin_dir.mkdir()
        fake=bin_dir/'docker';fake.write_text(FAKE);fake.chmod(0o700)
        self.env=dict(os.environ,SERVICE_TEST_STATE=str(self.base),PATH=str(bin_dir)+os.pathsep+os.environ['PATH'])
    def tearDown(self):self.temp.cleanup()
    def run_service(self,service,action,**extra):
        result=subprocess.run(['bash',str(self.project/'scripts/service.sh'),service,action],
            env=dict(self.env,**extra),capture_output=True,text=True,timeout=15)
        calls=[json.loads(line) for line in (self.base/'calls').read_text().splitlines()] if (self.base/'calls').exists() else []
        return result,calls
    def test_check_is_read_only_and_uses_correct_project_path(self):
        result,calls=self.run_service('db','check')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(len(calls),1)
        self.assertIn(str(self.project),calls[0])
        self.assertIn('--quiet',calls[0])
    def test_single_up_preserves_dependencies_and_reports_failure(self):
        result,calls=self.run_service('redis','up',FAIL_UP='1')
        self.assertEqual(result.returncode,18)
        up=next(call for call in calls if 'up' in call)
        self.assertIn('--no-deps',up)
        self.assertEqual(up[-1],'redis')
        self.assertFalse(any('ps' in call for call in calls))
    def test_shared_backup_lock_blocks_mutation(self):
        lock_dir=self.project/'backups/system';lock_dir.mkdir(parents=True)
        with (lock_dir/'.lock').open('w') as stream:
            fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
            result,calls=self.run_service('db','up')
        self.assertNotEqual(result.returncode,0)
        self.assertFalse(any('up' in call for call in calls))
    def test_backup_disabled_or_failed_preflight_never_starts(self):
        for env in [dict(TEST_BACKUP_ENABLED='0'),dict(FAIL_PREFLIGHT='1')]:
            with self.subTest(env=env):
                (self.base/'calls').unlink(missing_ok=True)
                result,calls=self.run_service('backup','up',**env)
                self.assertNotEqual(result.returncode,0)
                self.assertFalse(any('up' in call for call in calls))
    def test_backup_stop_has_time_to_restore_services(self):
        result,calls=self.run_service('backup','stop')
        self.assertEqual(result.returncode,0,result.stderr)
        stop=next(call for call in calls if 'stop' in call)
        self.assertEqual(stop[stop.index('--timeout')+1],'900')
        self.assertFalse(any('down' in call or 'rm' in call for call in calls))
    def test_special_provisioning_is_delegated(self):
        for service,expected in [('tgbot','bot'),('monitor','up')]:
            result,_=self.run_service(service,'up')
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertEqual((self.base/'delegated').read_text().strip(),expected)
    def test_wrapper_passes_only_the_requested_service(self):
        result=subprocess.run(['bash',str(self.project/'database/deploy.sh'),'status'],
            env=self.env,capture_output=True,text=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stderr)
        calls=[json.loads(line) for line in (self.base/'calls').read_text().splitlines()]
        self.assertEqual(calls[-1][-3:],['ps','-a','db'])
    def test_unknown_or_destructive_action_is_rejected(self):
        for service,action in [('db','down'),('unknown','up')]:
            result,calls=self.run_service(service,action)
            self.assertEqual(result.returncode,2)
            self.assertEqual(calls,[])

if __name__=='__main__':unittest.main(verbosity=2)
