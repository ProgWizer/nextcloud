"""Select non-secret deployment metadata from Compose's JSON over stdin."""
import json
import os
from pathlib import Path, PurePosixPath
import re
import sys
from urllib.parse import urlparse


def metadata(config):
    names = [config['networks']['nextcloud']['name'],
             config['volumes']['moderation_models']['name'],
             config['services']['moderator']['image'],
             config['services']['tgbot']['environment']['OLLAMA_MODEL']]
    if any(not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_.:/@-]+', value) for value in names):
        raise ValueError('Invalid deployment identifier')
    return names


def remote_compose(config, target):
    """Write a private Compose config without the same-host Nextcloud network."""
    services = config.get('services', {})
    bot = services.get('tgbot', {})
    environment = bot.get('environment', {})
    base_url = str(environment.get('NEXTCLOUD_BASE_URL', '')).strip()
    parsed = urlparse(base_url)
    if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password \
            or parsed.query or parsed.fragment or parsed.hostname.lower() in {'nextcloud', 'localhost'}:
        raise ValueError('NEXTCLOUD_BASE_URL must be a reachable remote Nextcloud URL')
    try:
        parsed.port
    except ValueError as exc:
        raise ValueError('Invalid Nextcloud URL port') from exc

    networks = bot.get('networks', {})
    if isinstance(networks, dict):
        networks.pop('nextcloud', None)
    elif isinstance(networks, list):
        bot['networks'] = [name for name in networks if name != 'nextcloud']
    config.get('networks', {}).pop('nextcloud', None)

    # Host-side path is explicit; a missing certificate must never become a
    # directory or disable certificate/hostname verification.
    ca_file = str(environment.get('NEXTCLOUD_CA_FILE', '')).strip()
    if ca_file:
        ca_source = str(environment.get('NEXTCLOUD_CA_PEM', '')).strip()
        if any(not value.startswith('/') or '..' in PurePosixPath(value).parts or any(c in value for c in '\n\r\x00')
               for value in (ca_file, ca_source)):
            raise ValueError('Private CA requires absolute container and host PEM paths')
        bot.setdefault('volumes', []).append({'type': 'bind', 'source': ca_source,
                                              'target': ca_file, 'read_only': True,
                                              'bind': {'create_host_path': False}})
    environment.pop('NEXTCLOUD_CA_PEM', None)

    openai_proxy = str(environment.pop('OPENAI_EGRESS_PROXY_FILE', '')).strip()
    if openai_proxy:
        if not openai_proxy.startswith('/') or '..' in PurePosixPath(openai_proxy).parts \
                or any(c in openai_proxy for c in '\n\r\x00'):
            raise ValueError('OpenAI proxy requires an absolute private host file')
        destination = '/run/secrets/openai-egress.json'
        environment['OPENAI_EGRESS_PROXY_FILE'] = destination
        bot.setdefault('volumes', []).append({'type': 'bind', 'source': openai_proxy,
            'target': destination, 'read_only': True, 'bind': {'create_host_path': False}})

    # The local Telegram API server needs its own API credentials only.
    api = services.get('telegram-bot-api', {})
    allowed_api = {'TELEGRAM_API_ID', 'TELEGRAM_API_HASH', 'TELEGRAM_LOCAL',
                   'TELEGRAM_HTTP_PORT', 'TELEGRAM_VERBOSITY', 'TELEGRAM_MAX_WEBHOOK_CONNECTIONS'}
    api['environment'] = {key: value for key, value in api.get('environment', {}).items()
                          if key in allowed_api}
    api.pop('env_file', None)

    # Model provisioning has a separate environment and only the public-weight
    # volume. It must not inherit bot/API keys, state or the identity vault.
    project = config.get('name', '')
    if not isinstance(project, str) or not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', project):
        raise ValueError('A valid Compose project name is required')

    # An optional private file enables a derived API image. The relay and NAT
    # live in this container's own namespace; bot -> Nextcloud stays direct.
    # Never substitute TELEGRAM_PROXY: that flag affects outgoing webhooks only.
    proxy_file = str(environment.pop('TELEGRAM_EGRESS_PROXY_FILE', '')).strip()
    api_build = '0'
    if proxy_file:
        if not proxy_file.startswith('/') or '..' in PurePosixPath(proxy_file).parts \
                or any(c in proxy_file for c in '\n\r\x00'):
            raise ValueError('Proxy configuration requires an absolute private host file')
        if api.get('network_mode') or api.get('privileged'):
            raise ValueError('Proxy transport requires its own unprivileged network namespace')
        for name in api.get('networks', {}) or {'default': None}:
            network = config.get('networks', {}).get(name, {}) or {}
            if network.get('external') or network.get('driver') in {'host', 'macvlan', 'ipvlan'}:
                raise ValueError('Proxy transport requires a managed bridge network')
        build = bot.get('build', {})
        context = build.get('context', '') if isinstance(build, dict) else build
        if not isinstance(context, str) or not context.startswith('/') \
                or '..' in PurePosixPath(context).parts or any(c in context for c in '\n\r\x00'):
            raise ValueError('Proxy build requires an absolute local bot build context')
        api['build'] = {'context': str(PurePosixPath(context).parent / 'telegram-api' / 'egress')}
        api['image'] = project + '-telegram-bot-api-proxy'
        api['pull_policy'] = 'never'
        api['entrypoint'] = ['python3', '/opt/telegram-egress/egress_runtime.py']
        api['command'] = ['/docker-entrypoint.sh']
        api.setdefault('volumes', []).append({'type': 'bind', 'source': proxy_file,
            'target': '/run/secrets/telegram-egress.json', 'read_only': True,
            'bind': {'create_host_path': False}})
        api.setdefault('tmpfs', []).append('/run/telegram-egress:rw,nosuid,nodev,noexec,mode=0700,size=1m')
        capabilities = api.setdefault('cap_add', [])
        if 'NET_ADMIN' not in capabilities:capabilities.append('NET_ADMIN')
        api.setdefault('sysctls', {}).update({'net.ipv6.conf.all.disable_ipv6': '1',
                                             'net.ipv6.conf.default.disable_ipv6': '1'})
        api['environment']['TELEGRAM_EGRESS_REQUIRED'] = '1'
        api['stop_grace_period'] = '60s'
        services['telegram-egress-check'] = {
            'image': api['image'], 'pull_policy': 'never', 'profiles': ['prepare'],
            'entrypoint': ['python3', '/opt/telegram-egress/egress_runtime.py', '--probe'],
            'volumes': [api['volumes'][-1]], 'read_only': True, 'cap_drop': ['ALL'],
            # A private bind may belong to the SSH user rather than UID 0.
            # Only read access to this one read-only file is required.
            'cap_add': ['DAC_OVERRIDE'],
            'security_opt': ['no-new-privileges:true'], 'init': True,
        }
        api_build = '1'
    model_mounts = [entry for entry in bot.get('volumes', [])
                    if isinstance(entry, dict) and entry.get('target') == '/asr-models']
    if len(model_mounts) != 1 or model_mounts[0].get('type') != 'volume':
        raise ValueError('Exactly one ASR model volume is required')
    allowed_model = {'ASR_MODEL', 'ASR_MODEL_DIR', 'ASR_CPU_THREADS', 'ASR_MAX_SPEECH_SECONDS',
                     'ASR_VAD_MIN_SILENCE_MS', 'OMP_NUM_THREADS', 'HF_HOME', 'XDG_CACHE_HOME'}
    model_env = {key: value for key, value in environment.items() if key in allowed_model}
    model_env['HF_HUB_OFFLINE'] = '0'
    services['asr-preload'] = {
        'image': bot.get('image') or project+'-tgbot',
        'entrypoint': ['python', '/app/preload_asr.py'], 'profiles': ['prepare'],
        'environment': model_env, 'volumes': model_mounts,
        'init': True, 'read_only': True, 'tmpfs': ['/tmp:size=256m'],
        'security_opt': ['no-new-privileges:true'], 'cap_drop': ['ALL'],
    }

    target = Path(target)
    if target.name != 'remote-compose.json' or target.parent != Path('/output'):
        raise ValueError('Invalid remote Compose destination')
    with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as stream:
        json.dump(config, stream, separators=(',', ':'))
    values = [config['volumes']['moderation_models']['name'],
              config['services']['moderator']['image'],
              config['services']['tgbot']['environment']['OLLAMA_MODEL'], api_build]
    if any(not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_.:/@-]+', value) for value in values):
        raise ValueError('Invalid deployment identifier')
    return values


def backup_startup_timeout(config):
    value=str(config['services']['backup']['environment'].get('BACKUP_STARTUP_TIMEOUT_SECONDS','7200'))
    if not value.isascii() or not value.isdecimal() or not 60<=int(value)<=86400:
        raise ValueError('Invalid backup startup timeout')
    return int(value)


def compose_environment_value(value):
    # Interpolated `compose config` escapes every $ as $$, including JSON output.
    # Decode exactly one serialization layer, never evaluate shell expressions.
    value=str(value)
    if any(len(match.group())%2 for match in re.finditer(r'\$+',value)):
        raise ValueError('Unexpected Compose environment serialization')
    return value.replace('$$','$')


def bootstrap_environment(config, target):
    environment=config['services']['tgbot']['environment']
    fields=['NEXTCLOUD_USER','NEXTCLOUD_PASSWORD','NEXTCLOUD_OWNER_USER','NEXTCLOUD_REQUIRED_APPS']
    values={name:compose_environment_value(environment.get(name,'')) for name in fields}
    if any(not values[name] for name in fields[:3]):
        raise ValueError('Nextcloud service and owner configuration is required')
    if any('\n' in value or '\r' in value or '\x00' in value for value in values.values()):
        raise ValueError('Multiline bootstrap values are unsupported')
    target=Path(target)
    if target.name!='bootstrap.env' or target.parent!=Path('/output'):
        raise ValueError('Invalid bootstrap environment destination')
    with os.fdopen(os.open(target,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'w') as stream:
        stream.write(''.join(name+'='+value+'\n' for name,value in values.items()))


if __name__ == '__main__':
    try:
        config=json.load(sys.stdin)
        if len(sys.argv)==2 and sys.argv[1]=='backup-startup-timeout':
            print(backup_startup_timeout(config))
            sys.exit(0)
        if len(sys.argv)==2 and sys.argv[1]=='backup-enabled':
            enabled=str(config['services']['backup']['environment'].get('BACKUP_ENABLED','1'))
            if enabled not in {'0','1'}: raise ValueError('BACKUP_ENABLED must be 0 or 1')
            print(enabled)
            sys.exit(0)
        if len(sys.argv)==3 and sys.argv[1]=='remote-compose':
            print('\n'.join(remote_compose(config,sys.argv[2])))
            sys.exit(0)
        if len(sys.argv)==3 and sys.argv[1]=='bootstrap-env':
            bootstrap_environment(config,sys.argv[2])
            sys.exit(0)
        result = metadata(config)
    except (KeyError, ValueError, TypeError):
        print('Не удалось проверить параметры развёртывания.', file=sys.stderr)
        sys.exit(1)
    print('\n'.join(result))
