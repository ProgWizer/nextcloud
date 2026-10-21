"""Synthetic regression tests: consistency and recovery after failed maintenance."""
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import backup

class BackupTests(unittest.TestCase):
    def test_sigterm_interrupts_subprocess_wait_instead_of_being_swallowed(self):
        code='''import os,signal,subprocess,sys,threading
import backup
signal.signal(signal.SIGTERM,backup.request_shutdown)
threading.Timer(.1,lambda:os.kill(os.getpid(),signal.SIGTERM)).start()
try:
    backup.command([sys.executable,'-c','import time;time.sleep(30)'],timeout=40)
except backup.BackupShutdown:
    sys.exit(0)
sys.exit(2)
'''
        result=subprocess.run([sys.executable,'-c',code],cwd=Path(backup.__file__).parent,
            capture_output=True,timeout=5)
        self.assertEqual(result.returncode,0,result.stderr.decode())
    def test_sigterm_during_recovery_waits_for_all_services(self):
        calls=[]; fired=False
        def command(args,**kwargs):
            nonlocal fired
            calls.append(args)
            if not fired:
                fired=True
                os.kill(os.getpid(),signal.SIGTERM)
            return b''
        with patch.object(backup,'SHUTDOWN_REQUESTED',False), \
             patch.object(backup,'command',side_effect=command),patch.object(backup,'wait_health'):
            backup.restore_services(['app','cron','telegram','bot'],True)
            self.assertTrue(backup.SHUTDOWN_REQUESTED)
        starts={a[-1] for a in calls if a[:2]==['docker','start']}
        self.assertEqual(starts,{backup.NAMES[k] for k in ['app','cron','telegram','bot']})
        self.assertTrue(any('--off' in a for a in calls))
    def test_shutdown_is_not_swallowed_by_scheduler_retry(self):
        with tempfile.TemporaryDirectory() as temp,patch.object(backup,'OUT',Path(temp)), \
             patch.object(backup,'run_backup',side_effect=backup.BackupShutdown('synthetic shutdown')), \
             patch.object(backup.time,'sleep') as sleep:
            with self.assertRaises(backup.BackupShutdown): backup.schedule()
            sleep.assert_not_called()
    def test_recipient_env_takes_priority_without_reading_legacy_file(self):
        recipient='age1'+'a'*58
        with patch.dict(os.environ,{'BACKUP_AGE_RECIPIENT':recipient}), \
             patch.object(backup,'PROJECT',Path('/nonexistent-fixture')), \
             patch.object(backup,'command',return_value=b'encrypted empty probe') as command:
            self.assertEqual(backup.configured_recipient(),recipient)
            command.assert_called_once_with(['age','--recipient',recipient],input=b'',timeout=10)

    def test_invalid_recipient_is_rejected_without_maintenance(self):
        with patch.dict(os.environ,{'BACKUP_AGE_RECIPIENT':'invalid'}),patch.object(backup,'command') as command:
            with self.assertRaises(RuntimeError): backup.configured_recipient()
            command.assert_not_called()

    def test_recipient_checksum_failure_is_detected_before_maintenance(self):
        with patch.dict(os.environ,{'BACKUP_AGE_RECIPIENT':'age1'+'a'*58}), \
             patch.object(backup,'command',side_effect=RuntimeError('invalid checksum')):
            with self.assertRaises(RuntimeError): backup.configured_recipient()
    def recovery_failure(self,trigger):
        calls=[]
        current={key:{'Image':'sha256:'+key} for key in backup.NAMES}
        def command(args,**kwargs):
            calls.append(args)
            if trigger(args): raise RuntimeError('synthetic failure')
            return b''
        with tempfile.TemporaryDirectory() as temp, \
            patch.object(backup,'OUT',Path(temp)), \
            patch.object(backup,'preflight',return_value=(current,{'app':'a','bot':'b','telegram':'t'},{'versionstring':'synthetic'},'age1synthetic')), \
            patch.object(backup,'portable_images',return_value={}), \
            patch.object(backup,'command',side_effect=command), \
            patch.object(backup,'wait_health'), \
            patch.object(backup,'sql_counts',return_value={}):
            with self.assertRaises(RuntimeError): backup.run_backup()
        return calls

    def test_failed_stop_still_resumes_attempted_services(self):
        calls=self.recovery_failure(lambda a:a[:3]==['docker','stop','--time'] and a[-1]==backup.NAMES['cron'])
        starts={a[-1] for a in calls if a[:2]==['docker','start']}
        self.assertEqual(starts,{backup.NAMES['bot'],backup.NAMES['cron']})

    def test_failed_maintenance_command_still_turns_maintenance_off(self):
        calls=self.recovery_failure(lambda a:a[-2:]==['maintenance:mode','--on'])
        self.assertTrue(any(a[-2:]==['maintenance:mode','--off'] for a in calls))
        starts={a[-1] for a in calls if a[:2]==['docker','start']}
        self.assertEqual(starts,{backup.NAMES[k] for k in ['bot','cron','telegram']})

    def test_one_recovery_failure_does_not_prevent_other_services_starting(self):
        calls=self.recovery_failure(lambda a:a[-2:]==['maintenance:mode','--on'] or a==['docker','start',backup.NAMES['cron']])
        self.assertTrue(['docker','start',backup.NAMES['bot']] in calls)
        self.assertTrue(['docker','start',backup.NAMES['telegram']] in calls)

    def test_snapshot_hashes_files_and_sqlite_and_excludes_old_backups(self):
        with tempfile.TemporaryDirectory() as temp:
            base=Path(temp); payload=base/'payload'; metadata=base/'metadata'; metadata.mkdir()
            for folder in ['nextcloud','review_state','telegram_api','project']:
                (payload/folder).mkdir(parents=True)
                (payload/folder/'synthetic.txt').write_text('synthetic')
            (payload/'project/backups').mkdir()
            (payload/'project/backups/old.sql').write_text('excluded synthetic')
            db=sqlite3.connect(payload/'review_state/reviews.sqlite3')
            db.execute('CREATE TABLE synthetic(id INTEGER)'); db.execute('INSERT INTO synthetic VALUES(1)'); db.commit(); db.close()
            (metadata/'manifest.json').write_text('{}')
            with patch.object(backup,'PAYLOAD',payload),patch.object(backup,'METADATA',metadata): backup.snapshot_files()
            manifest=json.loads((metadata/'manifest.json').read_text())
            self.assertEqual(manifest['sqlite_rows'],{'synthetic':1})
            self.assertTrue(manifest['sqlite_integrity'])
            self.assertEqual(len(manifest['files']),5)
            self.assertFalse(any('backups' in name for name in manifest['files']))

    def test_vault_volume_and_custom_key_name_are_checked_before_backup(self):
        old={'Mounts':[]}
        self.assertIsNone(backup.identity_key_relative(old))
        current={'Mounts':[{'Destination':'/identity-secrets','Type':'volume','Name':'synthetic-vault'}],
                 'Config':{'Env':['IDENTITY_KEY_FILE=/identity-secrets/custom.key']}}
        self.assertEqual(backup.identity_key_relative(current),'identity_secrets/custom.key')
        current['Config']['Env']=['IDENTITY_KEY_FILE=/identity-secrets/../unbacked.key']
        with self.assertRaises(RuntimeError): backup.identity_key_relative(current)

    def test_encrypted_identity_snapshot_requires_its_key_in_the_manifest(self):
        with tempfile.TemporaryDirectory() as temp:
            base=Path(temp); payload=base/'payload'; metadata=base/'metadata'; metadata.mkdir()
            (payload/'review_state').mkdir(parents=True)
            db=sqlite3.connect(payload/'review_state/reviews.sqlite3')
            db.execute('CREATE TABLE identities(secret TEXT)')
            db.execute('INSERT INTO identities VALUES("synthetic-ciphertext")')
            db.commit();db.close()
            manifest=metadata/'manifest.json'
            manifest.write_text('{}')
            with patch.object(backup,'PAYLOAD',payload),patch.object(backup,'METADATA',metadata):
                with self.assertRaises(RuntimeError): backup.snapshot_files()
                manifest.write_text(json.dumps({'identity_key_relative':'identity_secrets/vault.key'}))
                with self.assertRaises(RuntimeError): backup.snapshot_files()
                (payload/'identity_secrets').mkdir()
                (payload/'identity_secrets/vault.key').write_text('synthetic-key')
                backup.snapshot_files()
            result=json.loads(manifest.read_text())
            self.assertIn('identity_secrets/vault.key',result['files'])
            self.assertEqual(result['sqlite_rows']['identities'],1)

    def test_saved_maintenance_recovers_before_new_backup(self):
        with tempfile.TemporaryDirectory() as temp,patch.object(backup,'OUT',Path(temp)):
            current={key:{'Image':'sha256:'+key} for key in backup.NAMES}
            journal=Path(temp)/'active.json'
            journal.write_text(json.dumps({'names':backup.NAMES,'images':{k:v['Image'] for k,v in current.items()},
                'stopped':['app','bot'],'maintenance_attempted':True}))
            with patch.object(backup,'inspect',return_value=current),patch.object(backup,'restore_services') as restore, \
                patch.object(backup,'status',return_value={'maintenance':False}):
                backup.recover_active()
                restore.assert_called_once_with(['app','bot'],True)
            self.assertFalse(journal.exists())

    def test_recovery_does_not_touch_replaced_container_image(self):
        with tempfile.TemporaryDirectory() as temp,patch.object(backup,'OUT',Path(temp)):
            current={key:{'Image':'sha256:'+key} for key in backup.NAMES}
            journal=Path(temp)/'active.json'
            journal.write_text(json.dumps({'names':backup.NAMES,'images':{},'stopped':['app'],'maintenance_attempted':True}))
            with patch.object(backup,'inspect',return_value=current),patch.object(backup,'restore_services') as restore:
                with self.assertRaises(RuntimeError): backup.recover_active()
                restore.assert_not_called()
            self.assertTrue(journal.exists())

if __name__=='__main__': unittest.main()
