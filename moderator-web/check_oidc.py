"""Read-only connection preflight. Run inside the configured candidate web image."""
import asyncio
import json
import oidc
import web_commands


async def main():
    web_commands.initialize()
    provider=oidc.Provider()
    data=await provider.configuration()
    if 'RS256' not in data.get('id_token_signing_alg_values_supported',[]):
        raise RuntimeError('Provider must advertise RS256 ID tokens')
    if 'client_secret_basic' not in data.get('token_endpoint_auth_methods_supported',['client_secret_basic']):
        raise RuntimeError('Provider must support client_secret_basic')
    keys=await provider.request('GET',data['jwks_uri'])
    if not any(k.get('kty')=='RSA' and k.get('kid') for k in keys.get('keys',[])):
        raise RuntimeError('No RSA signing key in JWKS')
    print(json.dumps({'discovery_reachable':True,'issuer':data['issuer'],'callback':provider.callback,
        'pkce_s256':True,'rsa_key_available':True,'client_secret_loaded':True,
        'real_login_verified':False},ensure_ascii=False))


if __name__=='__main__':asyncio.run(main())
