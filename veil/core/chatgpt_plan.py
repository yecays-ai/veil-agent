"""ChatGPT subscription sign-in with a Windows DPAPI credential store."""
import base64
import hashlib
import json
import secrets
import sys
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

import httpx
import jwt

from veil.core.runtime_env import exclusive_file_lock
from veil.paths import atomic_write_bytes

PLAN_PROTOCOL = 'chatgpt_plan'
PLAN_URL = 'https://api.openai.com/v1'
PLAN_LOGIN = '请在本机运行 python -m veil.core.chatgpt_plan login 授权 ChatGPT 订阅。'
ISSUER = 'https://auth.openai.com'
PLAN_SCOPE = 'chatgpt.tokens.use.direct'
SCOPES = 'openid profile email offline_access resource.invoke ' + PLAN_SCOPE
TOKEN_URL = ISSUER + '/api/accounts/oauth/token'


class PlanError(RuntimeError):
    pass


def session_path(root):
    return Path(root) / 'data' / 'chatgpt-plan' / 'session.dpapi'


def _load(root):
    import win32crypt

    path = session_path(root)
    if not path.exists():
        return {}
    return json.loads(win32crypt.CryptUnprotectData(path.read_bytes(), None, None, None, 1)[1])


def _save(root, session):
    import win32crypt

    data = json.dumps(session, ensure_ascii=False).encode('utf-8')
    protected = win32crypt.CryptProtectData(data, 'VEIL ChatGPT plan', None, None, None, 1)
    atomic_write_bytes(session_path(root), protected)


def _token(form):
    try:
        response = httpx.post(TOKEN_URL, data={**form, 'resource': PLAN_URL}, timeout=30, follow_redirects=False)
    except httpx.HTTPError:
        raise PlanError('无法连接 ChatGPT 授权服务，请检查网络。') from None
    if response.status_code != 200:
        raise PlanError(f'ChatGPT OAuth request failed (HTTP {response.status_code})')
    data = response.json()
    if not data.get('access_token') or not data.get('refresh_token'):
        raise PlanError('ChatGPT OAuth returned incomplete credentials.')
    data['expires_at'] = time.time() + int(data['expires_in'])
    return data


def _verify_id(token, client_id, nonce):
    jwks = jwt.PyJWKClient(ISSUER + '/.well-known/jwks.json', timeout=10)
    key = jwks.get_signing_key_from_jwt(token)
    claims = jwt.decode(token, key.key, algorithms=['RS256'], audience=client_id, issuer=ISSUER,
                        options={'require': ['iss', 'aud', 'exp', 'sub', 'nonce']})
    if not secrets.compare_digest(str(claims['nonce']), nonce):
        raise PlanError('ChatGPT sign-in nonce did not match.')
    return claims['sub']


def sign_in(root):
    previous = _load(root)
    host_id = previous.get('host_id') or 'urn:uuid:' + str(uuid4())
    state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
    result = {}

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            # The callback URL contains the authorization code.
            pass

        def do_GET(self):
            url = urlsplit(self.path)
            values = parse_qs(url.query)
            if url.path != '/auth/callback' or values.get('state') != [state]:
                self.send_error(400, 'Invalid callback')
                return
            result.update({key: value[0] for key, value in values.items() if len(value) == 1})
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write('收到授权回调，可以返回 VEIL。'.encode('utf-8'))

    with HTTPServer(('127.0.0.1', 0), Callback) as server:
        server.timeout = 1
        redirect = f'http://127.0.0.1:{server.server_port}/auth/callback'
        client_id = previous.get('client_id')
        query = dict(client_id=client_id or 'dynamic_agent_client', ext_agent_host_id=host_id,
                     response_type='code', redirect_uri=redirect, scope=SCOPES, resource=PLAN_URL,
                     state=state, nonce=nonce, code_challenge_method='S256', code_challenge=challenge)
        if not client_id:
            query['agent_name_hint'] = 'VEIL'
            _save(root, {'host_id': host_id})
        elif previous.get('id_token'):
            query['id_token_hint'] = previous['id_token']
        print('正在打开官方 ChatGPT 登录页，请在浏览器确认 VEIL 的订阅使用授权。', flush=True)
        if not webbrowser.open(ISSUER + '/api/accounts/authorize?' + urlencode(query)):
            raise PlanError('无法打开浏览器。')
        deadline = time.monotonic() + 300
        while not result and time.monotonic() < deadline:
            server.handle_request()
    if result.get('error') or not result.get('code'):
        raise PlanError('授权取消、拒绝或超时。')
    issued = result.get('client_id') or client_id
    if not issued or issued == 'dynamic_agent_client' or (client_id and issued != client_id):
        raise PlanError('OAuth 客户端身份不一致。')
    if not client_id:
        _save(root, {'host_id': host_id, 'client_id': issued})
    token = _token(dict(grant_type='authorization_code', client_id=issued, code=result['code'],
                        code_verifier=verifier, redirect_uri=redirect))
    sub = _verify_id(token['id_token'], issued, nonce)
    if previous.get('sub') and sub != previous['sub']:
        raise PlanError('授权账号与原连接不同。')
    if PLAN_SCOPE not in token.get('scope', '').split():
        raise PlanError('未授权使用 ChatGPT 订阅额度。')
    _save(root, dict(token, host_id=host_id, client_id=issued, sub=sub))


def connected(root):
    try:
        session = _load(root)
        return bool(session.get('refresh_token') and PLAN_SCOPE in session.get('scope', '').split())
    except Exception:
        return False  # Credential availability is not a model request.


def access_token(root):
    with exclusive_file_lock(session_path(root).with_suffix('.lock')):
        try:
            session = _load(root)
        except Exception:
            raise PlanError('无法读取本地 ChatGPT 订阅授权，请重新登录。') from None
        if PLAN_SCOPE not in session.get('scope', '').split():
            raise PlanError(PLAN_LOGIN)
        if session.get('expires_at', 0) <= time.time() + 120:
            token = _token(dict(grant_type='refresh_token', client_id=session['client_id'],
                                refresh_token=session['refresh_token']))
            session.update(token)
            if PLAN_SCOPE not in session.get('scope', '').split():
                raise PlanError('ChatGPT 订阅权限已撤销。')
            _save(root, session)
        return session['access_token']


def models(root):
    try:
        response = httpx.get(PLAN_URL + '/models', headers={'Authorization': 'Bearer ' + access_token(root)},
                             timeout=30, follow_redirects=False)
    except httpx.HTTPError:
        raise PlanError('无法拉取 ChatGPT 订阅模型，请检查网络。') from None
    if response.status_code != 200:
        raise PlanError(f'模型列表请求失败 (HTTP {response.status_code})')
    return [(item['slug'], item.get('display_name', item['slug']))
            for item in response.json().get('models', []) if item.get('visibility') == 'list']


def main():
    root = Path(__file__).resolve().parents[2]
    try:
        if sys.argv[1:] == ['login']:
            sign_in(root)
        for slug, display in models(root):
            print(f'{slug} | {display}', flush=True)
    except Exception as exc:
        # Never print exceptions from OAuth libraries: some contain request URLs or tokens.
        print(str(exc) if isinstance(exc, PlanError) else f'ChatGPT plan failed: {type(exc).__name__}', flush=True)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
