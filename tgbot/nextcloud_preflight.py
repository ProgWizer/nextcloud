"""Read-only remote deployment check; never starts Telegram polling."""
import asyncio
import json

import healthcheck
import identity
import nextcloud_objects as nc
from moderation import fetch_policy


async def check_access():
    nc.validate_public_url()
    user = await nc._json('GET', '/ocs/v2.php/cloud/user?format=json')
    if not isinstance(user, dict) or not user.get('id'):
        raise RuntimeError('Technical login was not confirmed')
    policy = await fetch_policy()
    if not policy.strip():
        raise RuntimeError('Empty policy')


def main():
    try:
        healthcheck._check_nextcloud()
        with identity.service_scope():
            asyncio.run(check_access())
    except Exception as exc:
        print(json.dumps({'nextcloud_preflight': False, 'error_class': type(exc).__name__}))
        return 1
    print(json.dumps({'nextcloud_preflight': True, 'https_and_certificate': True,
                      'technical_login': True, 'policy_readable': True, 'polling_started': False}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
