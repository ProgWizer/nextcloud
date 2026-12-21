"""Server-side OIDC authorization code + PKCE. Enabled explicitly after configuration."""
import asyncio
import base64
import hashlib
import hmac
import html
import json
import os
from pathlib import Path
import secrets
import ssl
import time
from urllib.parse import urlencode, urlsplit
from aiohttp import web, ClientSession, ClientTimeout, BasicAuth
import web_access as access
import site_identity
import web_commands as commands

COOKIE = '__Host-clerk-session'
FLOW_COOKIE = '__Host-clerk-login'


def secure_url(value):
    p = urlsplit(value)
    if p.scheme != 'https' or not p.hostname or p.username or p.password or p.fragment:
        raise ValueError('OIDC endpoints require HTTPS')
    return value


class Provider:
    def __init__(self):
        self.discovery = secure_url(os.environ['OIDC_DISCOVERY_URL'])
        self.logout_url = os.getenv('OIDC_LOGOUT_URL', '/')
        if self.logout_url != '/':
            secure_url(self.logout_url)
            if (urlsplit(self.logout_url).netloc != urlsplit(self.discovery).netloc
                    or urlsplit(self.logout_url).query):
                raise ValueError('Invalid OIDC logout URL')
        client_id_file = os.getenv('OIDC_CLIENT_ID_FILE')
        self.client_id = (Path(client_id_file).read_text().strip() if client_id_file
                          else os.environ['OIDC_CLIENT_ID'].strip())
        self.secret = Path(os.environ['OIDC_CLIENT_SECRET_FILE']).read_text().strip()
        self.tls = ssl.create_default_context()
        if os.getenv('OIDC_CA_FILE'):
            self.tls.load_verify_locations(cafile=os.environ['OIDC_CA_FILE'])
        self.base = secure_url(os.getenv('WEB_PUBLIC_URL', 'https://clerk.example.org')).rstrip('/')
        if urlsplit(self.base).path or urlsplit(self.base).query or not self.secret or not self.client_id:
            raise ValueError('Invalid OIDC configuration')
        self.callback = secure_url(os.getenv('OIDC_REDIRECT_URI', self.base+'/auth/callback'))
        redirect = urlsplit(self.callback)
        if (redirect.netloc != urlsplit(self.base).netloc or redirect.query
                or redirect.path not in ('', '/', '/auth/callback')):
            raise ValueError('Invalid OIDC redirect URI')
        self.metadata = None
        self.loaded = 0
        self.lock = asyncio.Lock()
        self.keys = None
        self.keys_loaded = 0
        binding=access.digest(json.dumps([self.discovery,self.client_id,self.secret,self.base,os.getenv('OIDC_ISSUER','')]))
        with commands.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            old=db.execute('SELECT binding FROM web_oidc_binding WHERE id=1').fetchone()
            if old and old[0]!=binding:
                db.execute('DELETE FROM web_sessions')
                db.execute('DELETE FROM web_oidc_pending')
            db.execute('INSERT OR REPLACE INTO web_oidc_binding VALUES(1,?)',(binding,))

    async def request(self, method, url, **kwargs):
        secure_url(url)
        async with ClientSession(timeout=ClientTimeout(total=12), trust_env=False) as client:
            async with client.request(method, url, allow_redirects=False, ssl=self.tls, **kwargs) as response:
                if response.status != 200: raise access.Denied('authentik не подтвердил вход. Войдите снова.')
                raw = await response.content.read(1024*1024+1)
                if len(raw) > 1024*1024: raise access.Denied('Некорректный ответ authentik.')
                result = json.loads(raw)
                if not isinstance(result, dict): raise access.Denied('Некорректный ответ authentik.')
                return result

    async def configuration(self):
        async with self.lock:
            if self.metadata and self.loaded > time.time()-3600: return self.metadata
            data = await self.request('GET', self.discovery)
            for key in ['issuer', 'authorization_endpoint', 'token_endpoint', 'jwks_uri', 'userinfo_endpoint']:
                secure_url(data[key])
            if os.getenv('OIDC_ISSUER') and data['issuer'] != os.environ['OIDC_ISSUER']:
                raise access.Denied('Администратору нужно проверить issuer authentik.')
            if 'S256' not in data.get('code_challenge_methods_supported', []):
                raise access.Denied('Провайдер должен поддерживать PKCE S256.')
            self.metadata, self.loaded = data, time.time()
            return data

    async def validate(self, encoded, nonce):
        import jwt
        metadata = await self.configuration()
        if not isinstance(encoded, str) or len(encoded) > 32000: raise access.Denied('Некорректный ID token.')
        header = jwt.get_unverified_header(encoded)
        if header.get('alg') != 'RS256' or not header.get('kid'):
            raise access.Denied('Некорректная подпись входа.')
        for refresh in (False, True):
            if refresh or self.keys is None or self.keys_loaded < time.time()-300:
                self.keys = await self.request('GET', metadata['jwks_uri']); self.keys_loaded = time.time()
            matches = [key for key in self.keys.get('keys', []) if key.get('kid')==header['kid'] and key.get('kty')=='RSA'
                       and key.get('use', 'sig')=='sig' and key.get('alg', 'RS256')=='RS256']
            if len(matches)==1: break
        if len(matches)!=1: raise access.Denied('Ключ подписи входа не найден.')
        claims = jwt.decode(encoded, jwt.PyJWK.from_dict(matches[0]).key, algorithms=['RS256'],
                            audience=self.client_id, issuer=metadata['issuer'], leeway=15,
                            options={'require': ['iss', 'sub', 'aud', 'exp', 'iat', 'nonce']})
        if not isinstance(claims.get('nonce'), str) or not hmac.compare_digest(claims['nonce'], nonce):
            raise access.Denied('Вход не связан с текущим запросом.')
        if isinstance(claims['aud'], list) and len(claims['aud'])>1 and claims.get('azp')!=self.client_id:
            raise access.Denied('Неверный клиент входа.')
        if claims.get('azp', self.client_id)!=self.client_id: raise access.Denied('Неверный клиент входа.')
        return claims

    async def userinfo(self, token, subject):
        metadata = await self.configuration()
        info = await self.request('GET', metadata['userinfo_endpoint'], headers={'Authorization':'Bearer '+token})
        if info.get('sub') != subject: raise access.Denied('Аккаунт authentik не совпадает с сессией.')
        return info


def page(title, text, login=False):
    link = '<a class="button primary" href="/auth/login">Войти через authentik</a>' if login else '<a class="button" href="/">Вернуться на сайт</a>'
    return web.Response(text='<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
                        '<title>'+html.escape(title)+'</title><link rel="stylesheet" href="/assets/style.css">'
                        '<link rel="stylesheet" href="/assets/auth.css"><body class="auth-page">'
                        '<aside class="intro"><span class="intro-label">ТРАНСКРИБАТОР / ВСТРЕЧИ</span><h2>Встречи и итоги<br>команды.</h2><p class="intro-lead">Откройте запись, просмотрите протокол<br>и подготовьте задачи по итогам встречи.</p><div class="sample"><div class="sample-top"><span class="sample-dot"></span> Еженедельная встреча <span class="sample-badge">Пример</span></div><div class="sample-row"><span class="sample-icon">01</span><div><b>Расшифровка</b><small>Вернуться к деталям разговора</small></div></div><div class="sample-row"><span class="sample-icon">02</span><div><b>Протокол</b><small>Сохранить решения и договорённости</small></div></div><div class="sample-row"><span class="sample-icon">03</span><div><b>Задачи</b><small>Назначить исполнителей и сроки</small></div></div></div></aside>'
                        '<main class="auth-shell"><a class="auth-brand" href="/"><span class="auth-mark" aria-hidden="true">Т</span>'
                        '<span>Транскрибатор<small>Рабочее пространство</small></span></a>'
                        '<section class="auth-card" aria-labelledby="auth-title"><span class="auth-eyebrow">РАБОЧИЙ АККАУНТ</span>'
                        '<h1 id="auth-title">'+html.escape('Вход в Транскрибатор' if title=='Транскрибатор' else title)+'</h1>'
                        '<p class="auth-description">'+html.escape(text)+'</p><div class="auth-action">'+link+'</div>'
                        '<div class="auth-note"><span aria-hidden="true">↗</span><p>Для входа откроется корпоративная страница authentik. '
                        'После входа вы вернётесь сюда.</p></div></section>'
                        '<footer class="auth-footer">Записи встреч · Протоколы · Задачи</footer></main></body></html>', content_type='text/html')


async def login(request):
    provider = request.app['oidc_provider']; metadata = await provider.configuration()
    state, browser, nonce, verifier = [secrets.token_urlsafe(32) for _ in range(4)]
    with commands.connect() as db:
        db.execute('DELETE FROM web_oidc_pending WHERE created<?', (int(time.time())-600,))
        db.execute('INSERT INTO web_oidc_pending VALUES(?,?,?,?,?)', (access.digest(state), access.digest(browser), nonce, verifier, int(time.time())))
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
    response = web.HTTPFound(metadata['authorization_endpoint']+'?'+urlencode({'client_id':provider.client_id,
        'redirect_uri':provider.callback, 'response_type':'code', 'scope':'openid profile email', 'state':state,
        'nonce':nonce, 'code_challenge':challenge, 'code_challenge_method':'S256', 'prompt':'login'}))
    response.set_cookie(FLOW_COOKIE, browser, secure=True, httponly=True, samesite='Lax', path='/', max_age=600)
    return response


async def callback(request):
    provider = request.app['oidc_provider']
    try:
        state = request.query.get('state', ''); browser = request.cookies.get(FLOW_COOKIE, '')
        if not state or not browser or not request.query.get('code'): raise access.Denied('Вход не завершён.')
        with commands.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM web_oidc_pending WHERE state_hash=? AND browser_hash=? AND created>?',
                (access.digest(state), access.digest(browser), int(time.time())-600)).fetchone()
            if not row: raise access.Denied('Запрос входа устарел или уже использован.')
            db.execute('DELETE FROM web_oidc_pending WHERE state_hash=?', (access.digest(state),))
        metadata = await provider.configuration()
        tokens = await provider.request('POST', metadata['token_endpoint'], auth=BasicAuth(provider.client_id, provider.secret),
                data={'grant_type':'authorization_code', 'code':request.query['code'], 'redirect_uri':provider.callback, 'code_verifier':row['verifier']})
        claims = await provider.validate(tokens.get('id_token'), row['nonce'])
        token = tokens.get('access_token')
        if not isinstance(token, str) or not token or len(token)>32000: raise access.Denied('Не получен токен доступа.')
        info = await provider.userinfo(token, claims['sub'])
        info = site_identity.merged(info, claims)
        user = access.upsert_user(metadata['issuer'], info)
        if user['disabled']: raise access.Denied('Доступ аккаунта отключён.')
        # A browser stores only an opaque session identifier, never provider tokens.
        session_id = secrets.token_urlsafe(32)
        lifetime = min(max(int(tokens.get('expires_in', 300)), 1), 28800)
        with commands.connect() as db:
            old = request.cookies.get(COOKIE)
            if old: db.execute('DELETE FROM web_sessions WHERE token_hash=?', (access.digest(old),))
            db.execute('INSERT INTO web_sessions VALUES(?,?,?,?,?)',
                (access.digest(session_id), user['id'], int(time.time())+lifetime, int(time.time()), token))
            site_identity.remember(db, access.digest(session_id), info, claims, int(time.time())+lifetime)
        response = web.HTTPFound('/')
        response.set_cookie(COOKIE, session_id, secure=True, httponly=True, samesite='Lax', path='/', max_age=lifetime)
    except Exception:
        # No authorization codes, tokens or library error text in user output/logs.
        response = page('Не удалось войти', 'Повторите вход. Если ошибка сохраняется, обратитесь к администратору.', True)
        response.set_status(400)
    response.del_cookie(FLOW_COOKIE, path='/', secure=True, httponly=True, samesite='Lax')
    return response


async def logout(request):
    from actions import csrf
    csrf(request)
    token = request.cookies.get(COOKIE, '')
    with commands.connect() as db:
        db.execute('DELETE FROM web_sessions WHERE token_hash=?', (access.digest(token),))
    response = web.json_response({'ok':True, 'logout_url':request.app['oidc_provider'].logout_url})
    response.del_cookie(COOKIE, path='/', secure=True, httponly=True, samesite='Lax')
    response.del_cookie(FLOW_COOKIE, path='/', secure=True, httponly=True, samesite='Lax')
    return response


@web.middleware
async def middleware(request, handler):
    if not access.enabled(): return await handler(request)
    # The supplied provider returns to the site root. Consume OIDC responses
    # before the normal page/session handler, preserving state and PKCE checks.
    provider = request.app['oidc_provider']
    if (request.path == '/' and urlsplit(provider.callback).path in ('', '/')
            and any(key in request.query for key in ('code', 'state', 'error'))):
        return await callback(request)
    public = request.path in {'/health', '/auth/login', '/auth/callback', '/auth/logout'} or request.path.startswith('/assets/')
    if public: return await handler(request)
    try:
        user = access.session(request.cookies.get(COOKIE))
        if user['session_checked'] < time.time()-240:
            info = await request.app['oidc_provider'].userinfo(user['access_token'], user['subject'])
            info, proof = site_identity.refreshed(user, info)
            access.upsert_user(user['issuer'], info, session_mail_hash=proof)
            with commands.connect() as db: db.execute('UPDATE web_sessions SET checked=? WHERE token_hash=?', (int(time.time()), user['token_hash']))
            user = access.session(request.cookies.get(COOKIE))
        request['principal'] = user
    except Exception:
        if request.path.startswith('/api/') or request.path=='/auth/logout':
            return web.json_response({'error':'Сессия завершена. Войдите через authentik.', 'login_url':'/auth/login'}, status=401)
        return page('Транскрибатор', 'Войдите под своей рабочей учётной записью, чтобы открыть доступные встречи.', True)
    return await handler(request)


def install(app):
    if not access.enabled(): return
    commands.initialize()
    app['oidc_provider'] = Provider()
    app.router.add_get('/auth/login', login)
    app.router.add_get('/auth/callback', callback)
    app.router.add_post('/auth/logout', logout)
