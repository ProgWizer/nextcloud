"""Select non-secret deployment metadata from Compose's JSON over stdin."""
import json
import os
from pathlib import Path
import re
import sys


def metadata(config):
    names = [config['networks']['nextcloud']['name'],
             config['volumes']['moderation_models']['name'],
             config['services']['moderator']['image'],
             config['services']['tgbot']['environment']['OLLAMA_MODEL']]
    if any(not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_.:/@-]+', value) for value in names):
        raise ValueError('Invalid deployment identifier')
    return names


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
        if len(sys.argv)==3 and sys.argv[1]=='bootstrap-env':
            bootstrap_environment(config,sys.argv[2])
            sys.exit(0)
        result = metadata(config)
    except (KeyError, ValueError, TypeError):
        print('Не удалось проверить параметры развёртывания.', file=sys.stderr)
        sys.exit(1)
    print('\n'.join(result))
