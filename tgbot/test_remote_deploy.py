"""Remote deployment preserves literal credentials and verified CA mounts."""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('remote_deploy_config', Path(__file__).resolve().parents[1]/'scripts/deploy-config.py')
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)


class RemoteDeployTests(unittest.TestCase):
    def config(self):
        return {'name': 'meeting-test', 'services': {
            'tgbot': {'environment': {'NEXTCLOUD_BASE_URL': 'https://nextcloud.test',
                                      'NEXTCLOUD_CA_FILE': '/etc/meetingbot-ca/nextcloud.pem',
                                      'NEXTCLOUD_CA_PEM': '/srv/private/nextcloud.pem',
                                      'NEXTCLOUD_PASSWORD': 'synthetic$$literal$$#value',
                                      'OLLAMA_MODEL': 'qwen3.5:4b-q4_K_M'},
                       'networks': {'default': None, 'nextcloud': None, 'moderation': None},
                       'volumes': [{'type': 'volume', 'source': 'gigaam_models', 'target': '/asr-models'},
                                   {'type': 'volume', 'source': 'review_state', 'target': '/state'},
                                   {'type': 'volume', 'source': 'identity_secrets', 'target': '/identity-secrets'}]},
            'moderator': {'image': 'ollama/ollama:0.34.2'},
            'telegram-bot-api': {'environment': {'TELEGRAM_API_ID': '123', 'TELEGRAM_API_HASH': 'synthetic-hash',
                                                 'TELEGRAM_LOCAL': '1', 'BOT_TOKEN': 'synthetic-token',
                                                 'OPENAI_API_KEY': 'synthetic-key', 'NEXTCLOUD_PASSWORD': 'synthetic-pass'}}},
                'networks': {'default': {}, 'nextcloud': {'external': True}, 'moderation': {'internal': True}},
                'volumes': {'moderation_models': {'name': 'existing_model_volume'}}}

    def render(self, value):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder)/'remote-compose.json'
            original_open = os.open
            def redirected_open(path, flags, mode=0o777):
                self.assertEqual(Path(path), Path('/output/remote-compose.json'))
                return original_open(target, flags, mode)
            with patch.object(deploy.os, 'open', side_effect=redirected_open):
                metadata = deploy.remote_compose(value, '/output/remote-compose.json')
            return metadata, json.loads(target.read_text())

    def test_verified_ca_is_readonly_and_no_local_nextcloud_is_required(self):
        metadata, result = self.render(self.config())
        self.assertEqual(metadata, ['existing_model_volume', 'ollama/ollama:0.34.2', 'qwen3.5:4b-q4_K_M'])
        self.assertNotIn('nextcloud', result['networks'])
        self.assertNotIn('nextcloud', result['services']['tgbot']['networks'])
        mount = next(v for v in result['services']['tgbot']['volumes'] if v['type'] == 'bind')
        self.assertEqual(mount['source'], '/srv/private/nextcloud.pem')
        self.assertEqual(mount['target'], '/etc/meetingbot-ca/nextcloud.pem')
        self.assertTrue(mount['read_only'])
        self.assertFalse(mount['bind']['create_host_path'])

    def test_serialized_dollars_are_preserved_until_compose_loads_the_file(self):
        _, result = self.render(self.config())
        self.assertEqual(result['services']['tgbot']['environment']['NEXTCLOUD_PASSWORD'], 'synthetic$$literal$$#value')
        self.assertNotIn('NEXTCLOUD_CA_PEM', result['services']['tgbot']['environment'])

    def test_local_api_does_not_receive_bot_nextcloud_or_openai_credentials(self):
        _, result = self.render(self.config())
        self.assertEqual(result['services']['telegram-bot-api']['environment'],
                         {'TELEGRAM_API_ID': '123', 'TELEGRAM_API_HASH': 'synthetic-hash', 'TELEGRAM_LOCAL': '1'})

    def test_missing_or_relative_private_ca_host_path_is_rejected(self):
        for host_path in ('', 'private/nextcloud.pem', '/srv/../private/nextcloud.pem'):
            value = self.config()
            value['services']['tgbot']['environment']['NEXTCLOUD_CA_PEM'] = host_path
            with self.subTest(host_path=host_path), self.assertRaises(ValueError):
                self.render(value)

    def test_model_provisioning_does_not_receive_secrets_state_or_identity_key(self):
        value = self.config()
        value['services']['tgbot']['environment'].update(BOT_TOKEN='synthetic-token',
            OPENAI_API_KEY='synthetic-key', ASR_MODEL_DIR='/asr-models', HF_HOME='/asr-models/cache')
        _, result = self.render(value)
        preload = result['services']['asr-preload']
        self.assertEqual(preload['image'], 'meeting-test-tgbot')
        self.assertEqual(preload['entrypoint'], ['python', '/app/preload_asr.py'])
        self.assertEqual(preload['volumes'], [{'type': 'volume', 'source': 'gigaam_models', 'target': '/asr-models'}])
        self.assertEqual(preload['environment'], {'ASR_MODEL_DIR': '/asr-models', 'HF_HOME': '/asr-models/cache', 'HF_HUB_OFFLINE': '0'})
        self.assertNotIn('env_file', preload)
        self.assertNotIn('depends_on', preload)

    def test_missing_model_volume_or_project_name_stops_before_provisioning(self):
        for field in ('project', 'models'):
            value = self.config()
            if field == 'project':value.pop('name')
            else:value['services']['tgbot']['volumes'] = []
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.render(value)


if __name__ == '__main__':
    unittest.main()
