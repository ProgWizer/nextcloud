"""Regression for literal dollar signs in Compose's serialized environment."""
import importlib.util
from pathlib import Path
import unittest

path=Path(__file__).parent/'deploy-config.py'
spec=importlib.util.spec_from_file_location('deploy_config',path)
module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module)


class ComposeEnvironmentTests(unittest.TestCase):
    def test_backup_wait_is_bounded_and_can_cover_initial_image_export(self):
        self.assertEqual(module.backup_startup_timeout({'services':{'backup':{'environment':{}}}}),7200)
        for value in ['60','7200','86400']:
            self.assertEqual(module.backup_startup_timeout({'services':{'backup':{'environment':{'BACKUP_STARTUP_TIMEOUT_SECONDS':value}}}}),int(value))
        for value in ['0','59','86401','$(anything)','1.5','７２００']:
            with self.assertRaises(ValueError):
                module.backup_startup_timeout({'services':{'backup':{'environment':{'BACKUP_STARTUP_TIMEOUT_SECONDS':value}}}})
    def test_preserves_special_characters_and_multiple_literal_dollars(self):
        for value in ['synthetic-only',"x$ ' # synthetic",'a$$b$$$c',r'backslash\quote"$x']:
            serialized=value.replace('$','$$')
            self.assertEqual(module.compose_environment_value(serialized),value)

    def test_rejects_an_unescaped_serialization_layer(self):
        with self.assertRaises(ValueError): module.compose_environment_value('a$$b$c')


if __name__=='__main__': unittest.main(verbosity=2)
