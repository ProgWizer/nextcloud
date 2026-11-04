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
            'tgbot': {'build': {'context': '/srv/meetingbot/tgbot'},
                      'environment': {'NEXTCLOUD_BASE_URL': 'https://nextcloud.test',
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
        self.assertEqual(metadata, ['existing_model_volume', 'ollama/ollama:0.34.2', 'qwen3.5:4b-q4_K_M','0'])
        self.assertNotIn('nextcloud', result['networks'])
        self.assertNotIn('nextcloud', result['services']['tgbot']['networks'])
        mount = next(v for v in result['services']['tgbot']['volumes'] if v['type'] == 'bind')
        self.assertEqual(mount['source'], '/srv/private/nextcloud.pem')
        self.assertEqual(mount['target'], '/etc/meetingbot-ca/nextcloud.pem')
        self.assertTrue(mount['read_only'])
        self.assertFalse(mount['bind']['create_host_path'])

    def test_openai_proxy_mount_is_private_to_the_bot(self):
        config = self.config()
        source = '/srv/private/openai-proxy.json'
        setting = 'OPENAI_EGRESS_PROXY_FILE'
        config['services']['tgbot']['environment'][setting] = source
        _, result = self.render(config)
        services = result['services']
        target = services['tgbot']['environment'][setting]
        self.assertEqual(target, '/run/secrets/openai-egress.json')
        self.assertIn({'type': 'bind', 'source': source, 'target': target, 'read_only': True,
                       'bind': {'create_host_path': False}}, services['tgbot']['volumes'])
        for name, service in services.items():
            if name != 'tgbot':
                self.assertNotIn(setting, service.get('environment', {}))
                self.assertNotIn(source, json.dumps(service.get('volumes', [])))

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

    def test_explicit_proxy_is_api_only_with_private_mount_and_no_state_in_probe(self):
        value = self.config()
        value['services']['tgbot']['environment']['TELEGRAM_EGRESS_PROXY_FILE'] = '/srv/private/proxy.json'
        value['services']['telegram-bot-api']['volumes'] = [
            {'type':'volume','source':'telegram_bot_api_data','target':'/var/lib/telegram-bot-api'}]
        metadata, result = self.render(value)
        self.assertEqual(metadata[-1],'1')
        bot = result['services']['tgbot']
        api = result['services']['telegram-bot-api']
        self.assertNotIn('TELEGRAM_EGRESS_PROXY_FILE',bot['environment'])
        self.assertNotIn('cap_add',bot)
        self.assertNotIn('sysctls',bot)
        self.assertEqual(api['build']['context'],'/srv/meetingbot/telegram-api/egress')
        self.assertEqual(api['cap_add'],['NET_ADMIN'])
        self.assertEqual(api['sysctls']['net.ipv6.conf.all.disable_ipv6'],'1')
        self.assertEqual(api['volumes'][0]['source'],'telegram_bot_api_data')
        secret = api['volumes'][-1]
        self.assertEqual(secret['target'],'/run/secrets/telegram-egress.json')
        self.assertTrue(secret['read_only'])
        self.assertFalse(secret['bind']['create_host_path'])
        self.assertEqual(set(api['environment']),{'TELEGRAM_API_ID','TELEGRAM_API_HASH','TELEGRAM_LOCAL','TELEGRAM_EGRESS_REQUIRED'})
        probe = result['services']['telegram-egress-check']
        self.assertEqual(probe['volumes'],[secret])
        self.assertEqual(probe['cap_drop'],['ALL'])
        self.assertNotIn('environment',probe)
        self.assertEqual(probe['cap_add'],['DAC_OVERRIDE'])
        self.assertNotIn('TELEGRAM_EGRESS_PROXY_FILE',result['services']['asr-preload']['environment'])

    def test_direct_api_keeps_image_and_does_not_gain_proxy_privileges(self):
        value = self.config()
        value['services']['telegram-bot-api']['image'] = 'aiogram/telegram-bot-api:10.3'
        _, result = self.render(value)
        api = result['services']['telegram-bot-api']
        self.assertEqual(api['image'],'aiogram/telegram-bot-api:10.3')
        self.assertNotIn('cap_add',api)
        self.assertNotIn('telegram-egress-check',result['services'])

    def test_proxy_rejects_host_shared_or_external_networks_and_unsafe_paths(self):
        for change in ({'network_mode':'host'},{'network_mode':'service:other'},
                       {'privileged':True},{'networks':{'external':None}}):
            value = self.config()
            value['services']['tgbot']['environment']['TELEGRAM_EGRESS_PROXY_FILE'] = '/srv/private/proxy.json'
            value['services']['telegram-bot-api'].update(change)
            value['networks']['external'] = {'external':True}
            with self.subTest(change=change),self.assertRaises(ValueError):self.render(value)
        for path in ('proxy.json','/srv/../proxy.json','/srv/proxy\n.json'):
            value = self.config()
            value['services']['tgbot']['environment']['TELEGRAM_EGRESS_PROXY_FILE'] = path
            with self.subTest(path=path),self.assertRaises(ValueError):self.render(value)


if __name__ == '__main__':
    unittest.main()
