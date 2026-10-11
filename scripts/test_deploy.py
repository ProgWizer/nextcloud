"""Exercise deployment control flow without touching real Docker state."""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest


FAKE_DOCKER = r'''#!/usr/bin/env python3
import json, os, pathlib, subprocess, sys
args=sys.argv[1:]
root=pathlib.Path(os.environ['DEPLOY_TEST_STATE'])
with (root/'calls.jsonl').open('a') as out: out.write(json.dumps(args)+'\n')
if args[0]=='info': sys.exit(0)
if args[0]=='compose':
    if 'config' in args:
        if '--format' in args:
            if 'monitor/compose.yml' in ' '.join(args):
                print(json.dumps({'services':{'monitor':{'environment':{'MONITOR_ENABLED':os.environ.get('TEST_MONITOR_ENABLED','1')},
                    'network_mode':'none','read_only':True,'volumes':[{'target':target,'read_only':True} for target in ['/var/run/docker.sock','/backups','/review']]}}}))
                sys.exit(0)
            if 'backup/compose.yml' in ' '.join(args):
                print(json.dumps({'services':{'backup':{'environment':{'BACKUP_ENABLED':os.environ.get('TEST_BACKUP_ENABLED','1'),'BACKUP_STARTUP_TIMEOUT_SECONDS':os.environ.get('TEST_BACKUP_STARTUP_TIMEOUT','7200')}}}}))
                sys.exit(0)
            print(json.dumps({'networks':{'nextcloud':{'name':'test-nextcloud'}},'volumes':{'moderation_models':{'name':'test-models'}},'services':{'moderator':{'image':'ollama/ollama:0.34.2'},'tgbot':{'environment':{'OLLAMA_MODEL':'qwen3.5:4b-q4_K_M','NEXTCLOUD_USER':'fixture-bot','NEXTCLOUD_PASSWORD':'fixture-password-not-a-secret','NEXTCLOUD_OWNER_USER':'fixture-owner'}}}}))
        sys.exit(0)
    if 'ps' in args and '-q' in args:
        print('fixture-nextcloud-id'); sys.exit(0)
    is_main='docker-compose.yml' in ' '.join(args)
    if 'up' in args and is_main:
        (root/'network').touch()
    if 'run' in args and 'preload_asr.py' in args and os.environ.get('FAIL_PRELOAD'):
        sys.exit(17)
    if 'build' in args and 'tgbot' in args and os.environ.get('PAUSE_BUILD'):
        (root/'build-paused').touch()
        import time
        time.sleep(60)
    if 'up' in args and 'backup/compose.yml' in ' '.join(args) and os.environ.get('FAIL_BACKUP_HEALTH'):
        sys.exit(20)
    if 'up' in args and 'monitor/compose.yml' in ' '.join(args) and os.environ.get('FAIL_MONITOR_HEALTH'):
        sys.exit(21)
    if 'up' in args and not is_main and os.environ.get('FAIL_HEALTH'):
        sys.exit(18)
    sys.exit(0)
if args[:2]==['network','inspect']:
    sys.exit(0 if (root/'network').exists() else 1)
if args[:2]==['volume','inspect']:
    sys.exit(0 if (root/'volume').exists() else 1)
if args[:2]==['volume','create']:
    (root/'volume').touch(); sys.exit(0)
if args[0]=='inspect':
    print('nextcloud:34.0.4-apache'); sys.exit(0)
if args[0]=='run':
    if '/tool/validate_config.py' in args:
        spec=next(v for v in args if v.endswith(',dst=/tool,readonly'))
        directory=spec[len('type=bind,src='):-len(',dst=/tool,readonly')]
        result=subprocess.run([sys.executable,str(pathlib.Path(directory)/'validate_config.py')],input=sys.stdin.read(),text=True,capture_output=True)
        sys.stdout.write(result.stdout);sys.stderr.write(result.stderr);sys.exit(result.returncode)
    if '/deploy-config.py' in args:
        spec=next(v for v in args if v.endswith(':/deploy-config.py:ro'))
        if 'bootstrap-env' in args:
            output=next(v for v in args if v.endswith(':/output'))[:-len(':/output')]
            (pathlib.Path(output)/'bootstrap.env').write_text('synthetic\n')
            sys.stdin.read(); sys.exit(0)
        result=subprocess.run([sys.executable,spec[:-len(':/deploy-config.py:ro')],*args[args.index('/deploy-config.py')+1:]],input=sys.stdin.read(),text=True,capture_output=True)
        sys.stdout.write(result.stdout); sys.stderr.write(result.stderr); sys.exit(result.returncode)
    if '--entrypoint' in args and args[args.index('--entrypoint')+1]=='php' and '--user' in args:
        assert args[args.index('--user')+1]=='www-data' and '-i' in args
        source=sys.stdin.read()
        assert source.startswith('<?php')
        (root/'bootstrap-input.json').write_text(json.dumps({'source_bytes':len(source),'user':'www-data'}))
        if os.environ.get('FAIL_BOOTSTRAP'):sys.exit(19)
    sys.exit(0)
sys.exit(22)
'''


class DeploymentTests(unittest.TestCase):
    def test_first_backup_timeout_is_configurable_and_invalid_value_prevents_changes(self):
        result,calls=self.execute('--all',TEST_BACKUP_STARTUP_TIMEOUT='3600')
        self.assertEqual(result.returncode,0,result.stderr)
        backup=next(c for c in calls if 'up' in c and 'backup/compose.yml' in ' '.join(c))
        self.assertEqual(backup[backup.index('--wait-timeout')+1],'3600')
        result,calls=self.execute('--all',TEST_BACKUP_STARTUP_TIMEOUT='0')
        self.assertNotEqual(result.returncode,0)
        # Inspect only this second attempt; calls.jsonl is appended by the fixture.
        second=(self.base/'calls.jsonl').read_text().splitlines()
        last_info=max(i for i,row in enumerate(second) if json.loads(row)==['info'])
        self.assertFalse(any('up' in json.loads(row) for row in second[last_info:]))
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='deploy test ')
        self.base = Path(self.temp.name)
        self.project = self.base / 'Проект с пробелом'
        (self.project / 'scripts').mkdir(parents=True)
        (self.project / 'tgbot').mkdir()
        (self.project / 'backup').mkdir()
        (self.project / 'backup/compose.yml').write_text('dummy\n')
        source = Path(os.environ['DEPLOY_TEST_RELEASE'])
        shutil.copytree(source/'monitor',self.project/'monitor')
        for name in ('deploy.sh', 'deploy-config.py','bootstrap-nextcloud.php'):
            shutil.copy(source / 'scripts' / name, self.project / 'scripts' / name)
        for name in ('docker-compose.yml', '.env'):
            (self.project / name).write_text('dummy\n')
        for name in ('compose.yml', 'compose.fast.yml', '.env'):
            (self.project / 'tgbot' / name).write_text('dummy\n')
        self.bin = self.base / 'bin'
        self.bin.mkdir()
        executable = self.bin / 'docker'
        executable.write_text(FAKE_DOCKER)
        executable.chmod(0o700)
        self.env = dict(os.environ, DEPLOY_TEST_STATE=str(self.base), PATH=str(self.bin)+os.pathsep+os.environ['PATH'])

    def tearDown(self):
        self.temp.cleanup()

    def execute(self, mode, existing=False, **flags):
        if existing:
            (self.base / 'network').touch()
            (self.base / 'volume').touch()
        result = subprocess.run(['bash', str(self.project / 'scripts/deploy.sh'), mode],
                                env=dict(self.env, **flags), text=True, capture_output=True, timeout=15)
        calls = [json.loads(line) for line in (self.base / 'calls.jsonl').read_text().splitlines()]
        self.assertFalse((self.project / '.deploy-lock').exists())
        return result, calls

    def test_check_does_not_start_services_or_create_volume(self):
        result, calls = self.execute('--check')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any('up' in c or 'build' in c or c[:2]==['volume','create'] for c in calls))

    def test_clean_install_creates_network_before_inspection(self):
        result, calls = self.execute('--all')
        self.assertEqual(result.returncode, 0, result.stderr)
        main_start = next(i for i,c in enumerate(calls) if 'up' in c and 'docker-compose.yml' in ' '.join(c))
        inspect_network = next(i for i,c in enumerate(calls) if c[:2]==['network','inspect'])
        self.assertLess(main_start, inspect_network)
        self.assertTrue(any(c[:2]==['volume','create'] for c in calls))
        self.assertTrue(any('up' in c and '--wait' in c and 'tgbot' in c for c in calls))

    def test_bot_update_preserves_dependencies(self):
        result, calls = self.execute('bot', existing=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        starts = [c for c in calls if 'up' in c]
        self.assertEqual(len(starts), 1)
        self.assertIn('--no-deps', starts[0])
        self.assertFalse(any(c[:2]==['volume','create'] for c in calls))

    def test_monitor_starts_after_backup_and_failure_propagates(self):
        result,calls=self.execute('--all')
        self.assertEqual(result.returncode,0,result.stderr)
        backup=next(i for i,c in enumerate(calls) if 'up' in c and 'backup/compose.yml' in ' '.join(c))
        monitor=next(i for i,c in enumerate(calls) if 'up' in c and 'monitor/compose.yml' in ' '.join(c))
        self.assertLess(backup,monitor)
        result,calls=self.execute('--all',FAIL_MONITOR_HEALTH='1')
        self.assertNotEqual(result.returncode,0)

    def test_disabled_monitor_stops_only_monitor_and_invalid_flag_prevents_changes(self):
        result,calls=self.execute('--all',TEST_MONITOR_ENABLED='0')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertTrue(any('stop' in c and 'monitor/compose.yml' in ' '.join(c) for c in calls))
        self.assertFalse(any('up' in c and 'monitor/compose.yml' in ' '.join(c) for c in calls))
        result,calls=self.execute('--all',TEST_MONITOR_ENABLED='invalid')
        self.assertNotEqual(result.returncode,0)
        rows=(self.base/'calls.jsonl').read_text().splitlines()
        # A second docker info is performed by the monitor validator; use this
        # attempt's last main configuration check as the boundary.
        boundary=max(i for i,row in enumerate(rows) if 'docker-compose.yml' in ' '.join(json.loads(row)) and 'config' in json.loads(row))
        self.assertFalse(any('up' in json.loads(row) for row in rows[boundary:]))

    def test_failed_preload_does_not_restart_bot(self):
        result, calls = self.execute('bot', existing=True, FAIL_PRELOAD='1')
        self.assertEqual(result.returncode, 17)
        self.assertFalse(any('up' in c for c in calls))

    def test_missing_network_does_not_build_or_restart(self):
        result, calls = self.execute('bot')
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any('up' in c or 'build' in c for c in calls))

    def test_failed_health_is_not_reported_as_success(self):
        result, calls = self.execute('bot', existing=True, FAIL_HEALTH='1')
        self.assertEqual(result.returncode, 18)
        self.assertNotIn('Сервисы запущены.', result.stdout)

    def test_bootstrap_precedes_bot_start_and_cleans_temporary_env(self):
        (self.project/'scripts/bootstrap-nextcloud.php').chmod(0o600)
        result,calls=self.execute('--all')
        self.assertEqual(result.returncode,0,result.stderr)
        bootstrap=next(i for i,c in enumerate(calls) if '--entrypoint' in c and c[c.index('--entrypoint')+1]=='php' and '--user' in c)
        first_bot=next(i for i,c in enumerate(calls) if 'up' in c and 'tgbot' in c)
        self.assertLess(bootstrap,first_bot)
        self.assertFalse((self.project/'.deploy-lock/bootstrap.env').exists())
        self.assertTrue(any('bootstrap_sources.py' in c for c in calls))
        received=json.loads((self.base/'bootstrap-input.json').read_text())
        self.assertEqual(received['source_bytes'],len((self.project/'scripts/bootstrap-nextcloud.php').read_text()))

    def test_bootstrap_failure_prevents_polling(self):
        result,calls=self.execute('--all',FAIL_BOOTSTRAP='1')
        self.assertEqual(result.returncode,19)
        self.assertFalse(any('up' in c and 'tgbot' in c for c in calls))

    def test_backup_is_started_after_core_readiness(self):
        result,calls=self.execute('--all')
        self.assertEqual(result.returncode,0,result.stderr)
        core=next(i for i,c in enumerate(calls) if 'up' in c and 'tgbot' in c)
        backup=next(i for i,c in enumerate(calls) if 'up' in c and 'backup/compose.yml' in ' '.join(c))
        self.assertLess(core,backup)
        self.assertIn('--wait',calls[backup])
        self.assertTrue(any('preflight' in c for c in calls))

    def test_explicit_backup_disable_skips_scheduler(self):
        result,calls=self.execute('--all',TEST_BACKUP_ENABLED='0')
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertFalse(any('up' in c and 'backup/compose.yml' in ' '.join(c) for c in calls))
        self.assertTrue(any('stop' in c and 'backup/compose.yml' in ' '.join(c) and '--timeout' in c for c in calls))

    def test_invalid_backup_flag_prevents_any_service_start(self):
        result,calls=self.execute('--all',TEST_BACKUP_ENABLED='invalid')
        self.assertNotEqual(result.returncode,0)
        self.assertFalse(any('up' in c or 'build' in c for c in calls))

    def test_failed_backup_health_is_not_reported_as_complete(self):
        result,calls=self.execute('--all',FAIL_BACKUP_HEALTH='1')
        self.assertEqual(result.returncode,20)
        self.assertNotIn('Сервисы запущены.',result.stdout)

    def test_sigkill_releases_lock_and_legacy_directory_does_not_block_retry(self):
        (self.base/'network').touch(); (self.base/'volume').touch()
        # A directory left by an older script is deliberately never reused.
        (self.project/'.deploy-lock').mkdir()
        process=subprocess.Popen(['bash',str(self.project/'scripts/deploy.sh'),'bot'],
            env=dict(self.env,PAUSE_BUILD='1'),stdout=subprocess.PIPE,stderr=subprocess.PIPE,start_new_session=True)
        try:
            until=time.monotonic()+10
            while not (self.base/'build-paused').exists() and time.monotonic()<until:
                if process.poll() is not None: self.fail('First deployment exited before test checkpoint')
                time.sleep(0.05)
            self.assertTrue((self.base/'build-paused').exists())
            contender=subprocess.run(['bash',str(self.project/'scripts/deploy.sh'),'bot'],
                env=self.env,capture_output=True,text=True,timeout=15)
            self.assertNotEqual(contender.returncode,0)
            self.assertIn('Другая установка',contender.stderr)
        finally:
            if process.poll() is None: os.killpg(process.pid,signal.SIGKILL)
            process.communicate(timeout=10)
        restarted=subprocess.run(['bash',str(self.project/'scripts/deploy.sh'),'bot'],
            env=self.env,capture_output=True,text=True,timeout=15)
        self.assertEqual(restarted.returncode,0,restarted.stderr)


if __name__ == '__main__':
    unittest.main(verbosity=2)
