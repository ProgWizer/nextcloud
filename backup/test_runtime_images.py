"""Image cache recovery, corruption, and authenticated import boundaries."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import runtime_images as images

IMAGE='sha256:'+'a'*64
RECIPIENT='age1synthetic-owner-public-key'

class RuntimeImagesTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.info=patch.object(images,'command',return_value=json.dumps([{'Id':IMAGE,'Size':100,'Architecture':'amd64'}]).encode())
        self.info.start()
        def encrypted(image,recipient,destination):destination.write_bytes(b'synthetic encrypted image '+recipient.encode())
        self.export=patch.object(images,'encrypt_image',side_effect=encrypted);self.write=self.export.start()
    def tearDown(self):self.export.stop();self.info.stop();self.temp.cleanup()
    def cache(self,recipient=RECIPIENT):return images.ensure_images({'app':IMAGE,'cron':IMAGE},recipient,self.root,0)
    def test_shared_image_is_exported_once_and_reused_after_restart(self):
        first=self.cache();self.cache()
        self.assertEqual(self.write.call_count,1);self.assertEqual(first['app'],first['cron'])
    def test_corrupted_completed_archive_is_not_silently_replaced(self):
        refs=self.cache();path=self.root/refs['app']['archive'];path.write_bytes(b'corrupt')
        with self.assertRaises(RuntimeError):self.cache()
        self.assertEqual(self.write.call_count,1);self.assertEqual(path.read_bytes(),b'corrupt')
    def test_recipient_rotation_does_not_reuse_inaccessible_ciphertext(self):
        old=self.cache();new=self.cache(RECIPIENT+'-rotated')
        self.assertNotEqual(old['app']['archive'],new['app']['archive']);self.assertEqual(self.write.call_count,2)
    def test_interrupted_metadata_commit_recovers_without_reexport(self):
        refs=self.cache();archive=self.root/refs['app']['archive'];metadata=archive.with_suffix('.json')
        pending=metadata.with_suffix('.json.new');metadata.rename(pending)
        self.cache();self.assertTrue(metadata.exists());self.assertEqual(self.write.call_count,1)
    def test_unfinished_partial_is_discarded_under_lock_and_exported_again(self):
        self.root.joinpath('runtime-images').mkdir()
        name=images.cache_name(IMAGE,hashlib.sha256(RECIPIENT.encode()).hexdigest())+'.partial'
        partial=self.root/'runtime-images'/name;partial.write_bytes(b'interrupted')
        self.cache();self.assertFalse(partial.exists());self.assertEqual(self.write.call_count,1)
    def test_platform_filtered_old_export_is_kept_and_not_reused(self):
        old=self.root/'runtime-images'/(IMAGE.split(':')[1]+'.'+hashlib.sha256(RECIPIENT.encode()).hexdigest()[:16]+'.tar.gz.age')
        old.parent.mkdir();old.write_bytes(b'old platform-filtered artifact')
        refs=self.cache()
        self.assertNotEqual(self.root/refs['app']['archive'],old)
        self.assertEqual(old.read_bytes(),b'old platform-filtered artifact')
        self.assertEqual(refs['app']['export_version'],2)
    def test_wrong_export_version_is_rejected_without_overwriting_archive(self):
        refs=self.cache();path=self.root/refs['app']['archive'];metadata=path.with_suffix('.json')
        wrong=dict(refs['app']);wrong['export_version']=1;metadata.write_text(json.dumps(wrong))
        with self.assertRaises(RuntimeError):self.cache()
        self.assertEqual(self.write.call_count,1)
    def test_all_checksums_are_validated_before_any_import(self):
        refs=self.cache();ref=dict(refs['app']);ref['sha256']='0'*64
        with patch.object(images.subprocess,'run') as run:
            with self.assertRaises(RuntimeError):images.load_images({'app':ref},self.root/'runtime-images',self.root/'identity',self.root)
            run.assert_not_called()
    def test_running_installation_prevents_tag_import(self):
        refs=self.cache()
        with patch.dict(os.environ,{'HOSTNAME':'own-helper-id'}), \
             patch.object(images.subprocess,'run',return_value=subprocess.CompletedProcess([],1)), \
             patch.object(images,'command',return_value=b'other-running-container\n'):
            with self.assertRaises(RuntimeError):images.load_images(refs,self.root/'runtime-images',self.root/'identity',self.root)
    def test_failed_authentication_never_reaches_docker_load_and_removes_plaintext(self):
        refs=self.cache()
        def run(args,**kwargs):
            if args[0]=='age':kwargs['stdout'].write(b'unauthenticated prefix')
            return subprocess.CompletedProcess(args,1)
        with patch.dict(os.environ,{'HOSTNAME':'own-helper-id'}),patch.object(images.subprocess,'run',side_effect=run), \
             patch.object(images,'command',return_value=b'own-helper-id\n') as command:
            with self.assertRaises(RuntimeError):images.load_images(refs,self.root/'runtime-images',self.root/'identity',self.root)
            self.assertFalse(any('load' in call.args[0] for call in command.call_args_list))
            self.assertFalse(list(self.root.glob('runtime-*.tar.gz')))

if __name__=='__main__':unittest.main()
