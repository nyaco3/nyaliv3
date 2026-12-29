"""Personal Sign in with ChatGPT. Run python -m chatgpt_oauth login on the server host."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import os
import re
import secrets
import tempfile
import time
import uuid
import webbrowser
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import jwt
import requests
from filelock import FileLock
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProxyError as PoolProxyError

import chatgpt_plan as plan
from model_proxy import proxy_kwargs
from model_sources import get_bound_model_source_store, get_default_model_source_store, validate_proxy
from observability import emit, network_call

ISSUER = 'https://auth.openai.com'
RESOURCE = 'https://api.openai.com/v1'
BOOTSTRAP = 'dynamic_agent_client'
PLAN = 'chatgpt.tokens.use.direct'
SCOPES = 'openid profile email offline_access resource.invoke ' + PLAN
CALLBACK = '/auth/callback'
ROOT = Path.home() / '.config' / 'nyaliv3' / 'chatgpt'
PROFILE = re.compile('[a-z][a-z0-9_-]{0,31}')
USAGE = plan.USAGE


class OAuthError(RuntimeError):
    pass


class RemoteError(OAuthError):
    def __init__(self, info, status):
        self.code = info.get('code')
        self.status = status
        super().__init__(f'{plan.explain(info, status)} (HTTP {status}) ' +
                         ' '.join(f'{k}={v}' for k, v in info.items()))


class ReauthRequired(OAuthError):
    pass


class ConnectionNotSent(OAuthError):
    """Connection establishment failed before the grant could be sent."""


class InvalidIdentity(ReauthRequired):
    pass


class VerificationUnavailable(OAuthError):
    pass


class InvalidGrant(ReauthRequired):
    pass


@contextmanager
def _observe_oauth(operation):
    """仅收集本地枚举，离开凭据锁后再记录业务结果；常规凭据命中不打点。"""
    event = {'operation': operation}
    try:
        yield event
    except Exception as exc:
        reason = {InvalidGrant: 'invalid_grant', InvalidIdentity: 'invalid_identity',
                  ConnectionNotSent: 'connect_failed', ReauthRequired: 'reauth_required',
                  VerificationUnavailable: 'verification_unavailable', RemoteError: 'remote_error'}
        event.setdefault('reason', reason.get(type(exc), 'error'))
        if isinstance(exc, RemoteError) and exc.code in plan.MESSAGES:
            event['error_code'] = exc.code
        emit(f"oauth.{event['operation']}.failed", level='WARNING', exc=exc, **event)
        raise
    else:
        if event['operation'] != 'access':
            emit(f"oauth.{event['operation']}.completed", **event)


def _atomic(path, value):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf8') as f:
            json.dump(value, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _load(path):
    return json.loads(path.read_text('utf8')) if path.exists() else {}


def _lock(name):
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == 'posix':
        if ROOT.is_symlink() or ROOT.stat().st_uid != os.getuid():
            raise OAuthError('凭据目录所有者异常')
        ROOT.chmod(0o700)
    return FileLock(str(ROOT / (name + '.lock')), timeout=45)


def host_id():
    with _lock('.host'):
        path = ROOT / 'host.json'
        if not path.exists():
            _atomic(path, {'id': uuid.uuid4().urn})
        return _load(path)['id']


# OIDC 发现、JWKS、换票及刷新共用同一个操作快照，不在 profile JSON 复制代理凭据。
_oauth_network = ContextVar('oauth_network', default=None)


@contextmanager
def _network(cfg):
    token = _oauth_network.set(cfg)
    try:
        yield
    finally:
        _oauth_network.reset(token)


def _request(url, *, form=None, bearer=None, revoke=False):
    headers = {'Authorization': 'Bearer ' + bearer} if bearer else {}
    if revoke:
        operation = 'oauth.revoke'
    elif form:
        operation = 'oauth.refresh' if form.get('grant_type') == 'refresh_token' else 'oauth.exchange'
    elif bearer:
        operation = 'oauth.models'
    else:
        operation = 'oauth.discovery' if url == ISSUER + '/.well-known/openid-configuration' else 'oauth.jwks'
    timeout = (15, 30) if operation == 'oauth.refresh' else (8, 20)
    try:
        with network_call(operation, requests.request, 'POST' if form else 'GET', url,
                          headers=headers, data=form, timeout=timeout, allow_redirects=False,
                          **proxy_kwargs(_oauth_network.get())) as r:
            if r.status_code == 407:
                raise RemoteError({}, 407)
            if r.status_code == 200 and revoke:
                return
            if r.status_code != 200:
                info = plan.diagnostics(r.text[:8192], r.headers)
                grant = (form or {}).get('grant_type')
                if ((grant == 'refresh_token' and info.get('code') in plan.TERMINAL_REFRESH)
                        or (grant == 'authorization_code' and info.get('code') == 'invalid_grant')):
                    raise InvalidGrant('授权已失效，请重新登录 (' + info['code'] + ')')
                raise RemoteError(info, r.status_code)
            body = r.json()
            if not isinstance(body, dict):
                raise ValueError()
            return body
    except requests.exceptions.JSONDecodeError:
        raise OAuthError('ChatGPT 响应格式异常') from None
    except requests.RequestException as exc:
        # Only explicit connection-establishment failures prove a rotating grant was not sent.
        reason = exc.args[0] if exc.args else None
        if isinstance(reason, MaxRetryError):
            reason = reason.reason
        if isinstance(reason, PoolProxyError):
            reason = reason.original_error
        if isinstance(exc, requests.ConnectTimeout) or isinstance(reason, NewConnectionError):
            raise ConnectionNotSent('ChatGPT 连接未建立，请检查网络或代理后重试') from None
        if isinstance(exc, requests.Timeout):
            raise OAuthError('ChatGPT 响应超时') from None
        if isinstance(exc, requests.exceptions.ProxyError):
            raise OAuthError('ChatGPT 代理连接异常') from None
        raise OAuthError('ChatGPT 网络异常') from None
    except ValueError:
        raise OAuthError('ChatGPT 响应格式异常') from None


def _endpoint(field):
    meta = _request(ISSUER + '/.well-known/openid-configuration')
    url = meta.get(field)
    if meta.get('issuer') != ISSUER or not isinstance(url, str) or not url.startswith(ISSUER + '/'):
        raise OAuthError('不可信的 OIDC 端点')
    return url


def _signing_key(kid, alg):
    try:
        keys = _request(_endpoint('jwks_uri'))['keys']
        key, = [k for k in keys if k.get('kid') == kid and k.get('use', 'sig') == 'sig']
        if key.get('alg', alg) != alg:
            raise ValueError()
        return jwt.PyJWK.from_dict(key, algorithm=alg).key
    except (OAuthError, jwt.PyJWTError, KeyError, ValueError, TypeError, AttributeError):
        raise VerificationUnavailable('暂时无法获取身份签名公钥，请稍后重试') from None


def verify_identity(raw, client, nonce, expected=None, *, received=None):
    try:
        header = jwt.get_unverified_header(raw)
        alg = header['alg']
        if alg not in ('RS256', 'PS256', 'ES256', 'EdDSA') or not header.get('kid'):
            raise ValueError()
        key = _signing_key(header['kid'], alg)
        options = {'require': ['iss', 'aud', 'exp', 'iat', 'sub']}
        if received is not None:
            # PyJWT has no clock override. Validate all three time claims below at
            # receipt, after standard signature, issuer and audience verification.
            if (type(received) not in (float, int) or not math.isfinite(received)
                    or not 0 < received <= time.time()):
                raise ValueError()
            options.update(verify_exp=False, verify_iat=False, verify_nbf=False)
        claims = jwt.decode(raw, key, algorithms=[alg], issuer=ISSUER, audience=client,
                            options=options, leeway=5)
        if received is not None:
            for field in ('iat', 'exp', 'nbf'):
                value = claims.get(field, 0)
                if type(value) not in (int, float) or not math.isfinite(value):
                    raise ValueError()
            if (claims['exp'] <= received - 5 or claims['iat'] > received + 5
                    or claims.get('nbf', 0) > received + 5 or claims['exp'] <= claims['iat']):
                raise ValueError()
        if nonce is not None and claims.get('nonce') != nonce:
            raise ValueError()
        if not claims['sub'] or (expected is not None and claims['sub'] != expected):
            raise ValueError()
        multiple = isinstance(claims['aud'], list) and len(claims['aud']) > 1
        if (multiple or 'azp' in claims) and claims.get('azp') != client:
            raise ValueError()
        return claims
    except (jwt.PyJWTError, KeyError, ValueError, TypeError, AttributeError, OverflowError):
        raise InvalidIdentity('身份验签失败或账号不匹配，请重新登录') from None


def auth_url(redirect, saved=None, consent=False):
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=')
    params = dict(client_id=saved or BOOTSTRAP, ext_agent_host_id=host_id(),
                  response_type='code', redirect_uri=redirect, resource=RESOURCE,
                  scope=SCOPES, state=secrets.token_urlsafe(32), nonce=secrets.token_urlsafe(32),
                  code_challenge=challenge.decode(), code_challenge_method='S256')
    if not saved:
        params['agent_name_hint'] = 'nyaliv3'
    if consent:
        params['prompt'] = 'consent'
    return ISSUER + '/api/accounts/authorize?' + urlencode(params), params, verifier


def parse_callback(path, state, saved):
    parts = urlsplit(path)
    if parts.path != CALLBACK or parts.netloc:
        return None
    query = parse_qs(parts.query, keep_blank_values=True)
    if query.get('state') != [state]:
        return None
    if 'error' in query:
        raise OAuthError('授权已被拒绝或取消')
    ids = query.get('client_id', [saved])
    codes = query.get('code', [])
    if (len(ids) != 1 or not ids[0] or ids[0] == BOOTSTRAP or (saved and ids[0] != saved)
            or len(codes) != 1 or not codes[0]):
        raise OAuthError('回调参数无效或注册不匹配')
    return ids[0], codes[0]


def authorize(saved, consent, cancel=None):
    result = None

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # Query contains single-use secrets.

        def setup(self):
            self.request.settimeout(3)
            super().setup()

        def do_GET(self):
            nonlocal result
            try:
                if self.headers.get('Host') == host:
                    result = parse_callback(self.path, params['state'], saved)
            except (OAuthError, ValueError) as exc:
                result = exc
            self.send_response(200 if isinstance(result, tuple) else 400)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.end_headers()
            self.wfile.write(b'Return to the nyaliv3 terminal to check sign-in.')

    with HTTPServer(('127.0.0.1', 0), Callback) as server:
        host = '127.0.0.1:' + str(server.server_port)
        redirect = 'http://' + host + CALLBACK
        url, params, verifier = auth_url(redirect, saved, consent)
        print('请在本机浏览器完成授权。Ctrl+C 取消，5 分钟后超时。')
        if not webbrowser.open(url):
            if cancel is not None:
                raise OAuthError('无法打开本机浏览器，请使用命令行登录')
            print('请仅在本机打开此临时地址，不要分享：', url)
        deadline = time.monotonic() + 300
        server.timeout = 1
        while result is None and time.monotonic() < deadline:
            if cancel is not None and cancel.is_set():
                raise OAuthError('已取消登录')
            server.handle_request()
        if result is None or time.monotonic() >= deadline:
            raise OAuthError('登录超时')
        if isinstance(result, Exception):
            raise result
        client, code = result
    return client, params['nonce'], dict(grant_type='authorization_code', code=code,
                                         code_verifier=verifier, redirect_uri=redirect)


def _grant(client, **fields):
    if not client or client == BOOTSTRAP:
        raise OAuthError('缺少正式 Client ID')
    return _request(ISSUER + '/api/accounts/oauth/token',
                    form=dict(client_id=client, resource=RESOURCE, **fields))


def _tokens(body, previous=None):
    try:
        if 'id_token' in body and (not isinstance(body['id_token'], str) or not body['id_token']):
            raise InvalidIdentity('身份令牌无效，请重新登录')
        duration = int(body['expires_in'])
        earliest = body.get('earliest_refresh_at') or 0
        if isinstance(earliest, str) and not earliest.isdigit():
            earliest = datetime.fromisoformat(earliest.replace('Z', '+00:00')).timestamp()
        earliest = float(earliest)
        access = body['access_token']
        refresh = body.get('refresh_token')
        scope = body.get('scope', previous['scope'] if previous else '')
        if (body['token_type'].lower() != 'bearer' or duration <= 0 or not math.isfinite(earliest)
                or not isinstance(access, str) or not re.fullmatch(r'[!-~]+', access)
                or not isinstance(scope, str)
                or ((previous or 'offline_access' in scope.split())
                    and (not isinstance(refresh, str) or not refresh))):
            raise ValueError()
        return dict(access_token=access, refresh_token=refresh, scope=scope,
                    expires=time.time() + duration, earliest=earliest,
                    id_token=body.get('id_token') or (previous or {}).get('id_token'))
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        raise OAuthError('令牌响应不完整，请重新授权') from None


def _profile(name):
    if not PROFILE.fullmatch(name):
        raise OAuthError('请使用小写字母开头的账号别名，限 32 位字母、数字、横线和下划线')
    return ROOT / ('profile-' + name + '.json')


def _saved_network(provider, store=None):
    # Web/CLI 显式绑定模型库；独立的凭据操作不应为查代理而隐式迁移生产库。
    store = store or get_bound_model_source_store()
    return store.chatgpt_proxy(provider) if store and provider else None


@_observe_oauth('login')
def login(name, consent=False, cancel=None, *, proxy=None, store=None):
    path = _profile(name)
    with _lock(name):
        old = _load(path)
    store = store or get_bound_model_source_store()
    if proxy and store is None:
        raise OAuthError('保存登录代理需要绑定模型仓库')
    saved = _saved_network(old.get('provider'), store)
    cfg = validate_proxy(proxy or {}, saved)
    client, nonce, grant = authorize(old.get('client'), consent, cancel)
    if cancel is not None and cancel.is_set():
        raise OAuthError('已取消登录')
    with _lock(name), _network(cfg):
        if _load(path) != old:
            raise OAuthError('登录期间会话已变更，请重试')
        try:
            body = _grant(client, **grant)
        except InvalidGrant:
            if not old:
                _atomic(path, {'client': client})
            raise
        tokens = _tokens(body)
        claims = verify_identity(tokens['id_token'], client, nonce, old.get('sub'))
        profile = dict(client=client, sub=claims['sub'], email=claims.get('email', ''),
                       plan=plan.signed_plan(claims),
                       provider=old.get('provider') or 'chatgpt:' + name + ':' + uuid.uuid4().hex,
                       tokens=tokens)
        if cancel is not None and cancel.is_set():
            raise OAuthError('已取消登录')
        if proxy:
            store.save_chatgpt_proxy(name, profile['provider'], cfg)
        _atomic(path, profile)
        return profile['provider']


def _enabled(tokens):
    return {PLAN, 'resource.invoke'} <= set(tokens.get('scope', '').split())


def account_info(provider):
    """Expose only status and sanitized plan hints, without causing a refresh."""
    try:
        _, name, _ = provider.split(':')
        profile = _load(_profile(name))
        tokens = profile.get('tokens')
        if profile.get('provider') != provider:
            status = '未登录'
        elif profile.get('rotation'):
            status = '等待身份复核'
        elif profile.get('reauth') or profile.get('refresh_pending'):
            status = '需要重新登录'
        elif not tokens:
            status = '未登录'
        elif not _enabled(tokens):
            status = '未授权套餐'
        elif tokens['expires'] <= time.time() and not tokens.get('refresh_token'):
            status = '需要重新登录'
        else:
            return {'plan_status': '已授权', 'plan_usage': plan.summary(profile)}
    except (ValueError, KeyError, TypeError, OSError, OAuthError):
        status = '无法读取本机授权'
    return {'plan_status': status}


def account_status(provider):
    return account_info(provider)['plan_status']


def note_access_error(provider, access, code):
    """Only explicit access-token expiry should advance refresh, never a bare 401."""
    if code not in ('access_token_expired', 'token_expired'):
        return
    _, name, _ = provider.split(':')
    path = _profile(name)
    with _lock(name):
        profile = _load(path)
        tokens = profile.get('tokens')
        if profile.get('provider') == provider and tokens and tokens['access_token'] == access:
            tokens['expires'] = 0
            _atomic(path, profile)
        else:
            return
    emit('oauth.access.expired', error_code=code)


def _save_rotation(path, profile):
    try:
        _atomic(path, profile)
    except OSError:
        # Retry the local commit, never the request consuming the rotating grant.
        _atomic(path, profile)


def _clear_credentials(path, profile, *, reauth=False):
    for field in ('rotation', 'tokens', 'refresh_pending', 'rejected', 'plan', 'email', 'reauth'):
        profile.pop(field, None)
    if reauth:
        profile['reauth'] = True
    _save_rotation(path, profile)


def _renew(path, profile):
    rotation = profile.get('rotation')
    try:
        if rotation is None:
            if profile.get('refresh_pending'):
                raise ReauthRequired('上次刷新结果未知，不能重复提交，请重新登录')
            previous = profile['tokens']
            profile['refresh_pending'] = True
            _atomic(path, profile)
            try:
                body = _grant(profile['client'], grant_type='refresh_token',
                              refresh_token=previous['refresh_token'])
            except ConnectionNotSent:
                profile.pop('refresh_pending')
                _atomic(path, profile)
                raise
            except InvalidGrant:
                raise
            except RemoteError as exc:
                if exc.status in (400, 401, 403, 407, 429) or exc.code == 'temporarily_unavailable':
                    profile.pop('refresh_pending')
                    _atomic(path, profile)
                    raise
                raise ReauthRequired(f'刷新接口返回 HTTP {exc.status}，刷新结果未知，请重新登录') from exc
            except OAuthError as exc:
                # A read timeout or malformed response can follow a successful rotation.
                raise ReauthRequired(f'{exc}，刷新结果未知，为避免重复使用刷新令牌，请重新登录') from exc
            received = time.time()
            try:
                tokens = _tokens(body, previous)
            except OAuthError as exc:
                raise InvalidGrant('续期结果无效，请重新登录') from exc
            rotation = dict(tokens=tokens, received=received)
            if 'id_token' not in body:
                profile.pop('refresh_pending')
                profile['tokens'] = tokens
                _save_rotation(path, profile)
                return tokens
            profile.pop('refresh_pending')
            profile.pop('tokens')
            profile['rotation'] = rotation
            _save_rotation(path, profile)

        # Recovery after a key service outage or process exit starts here. The
        # previous refresh token is gone and the successor is not yet usable.
        tokens = rotation['tokens']
        if rotation.get('received') is None or not profile.get('sub'):
            raise InvalidIdentity('续期记录不完整，请重新登录')
        claims = verify_identity(tokens['id_token'], profile['client'], None,
                                 profile['sub'], received=rotation['received'])
        profile['plan'] = plan.signed_plan(claims)
        if isinstance(claims.get('email'), str):
            profile['email'] = claims['email']
        profile.pop('rotation')
        profile.pop('rejected', None)
        profile['tokens'] = tokens
        _save_rotation(path, profile)
        return tokens
    except (InvalidIdentity, InvalidGrant):
        _clear_credentials(path, profile, reauth=True)
        raise


def access_token(provider, *, cfg=None):
    _, name, _ = provider.split(':')
    path = _profile(name)
    if cfg is None:
        cfg = _saved_network(provider)
    with _observe_oauth('access') as event, _lock(name), _network(cfg):
        profile = _load(path)
        if profile.get('provider') != provider:
            event['reason'] = 'registration_mismatch'
            raise OAuthError('连接与本机注册不匹配，请检查账号别名')
        if profile.get('rotation'):
            event.update(operation='refresh', kind='recover_rotation')
            tokens = _renew(path, profile)
        else:
            tokens = profile.get('tokens')
            if not tokens:
                event['reason'] = 'not_logged_in'
                raise ReauthRequired(f'请先运行 python -m chatgpt_oauth login {name}')
            if profile.get('refresh_pending'):
                event.update(operation='refresh', reason='refresh_pending')
                raise ReauthRequired('上次刷新结果未知，请重新登录')
            if (_enabled(tokens) and tokens.get('refresh_token')
                    and time.time() >= max(tokens['expires'] - 90, tokens['earliest'])):
                event.update(operation='refresh', kind='rotate')
                tokens = _renew(path, profile)
        if not _enabled(tokens):
            event['reason'] = 'missing_scope'
            raise OAuthError(f'未获套餐权限，请运行 python -m chatgpt_oauth login {name} --consent')
        if tokens['expires'] <= time.time():
            event['reason'] = 'expired'
            if tokens.get('refresh_token'):
                raise OAuthError('访问令牌已过期，请稍后重试续期')
            raise ReauthRequired('ChatGPT 登录已过期，请重新授权')
        return tokens['access_token']


@_observe_oauth('logout')
def logout(name, *, store=None):
    path = _profile(name)
    with _lock(name):
        profile = _load(path)
        if not profile:
            raise OAuthError('未找到该账号')
        tokens = profile.get('rotation', {}).get('tokens') or profile.get('tokens', {})
        _clear_credentials(path, profile)
        failure = None
        if tokens.get('refresh_token'):
            try:
                cfg = _saved_network(profile.get('provider'), store)
                with _network(cfg):
                    _request(_endpoint('revocation_endpoint'), revoke=True, form={
                        'client_id': profile['client'], 'token': tokens['refresh_token'],
                        'token_type_hint': 'refresh_token'})
            except OAuthError as exc:
                failure = exc
    if failure is not None:
        emit('oauth.revoke.failed', level='WARNING', exc=failure)
        return False
    if not tokens.get('refresh_token'):
        emit('oauth.revoke.skipped', reason='no_refresh_token')
        return False
    emit('oauth.revoke.completed')
    return True


def _model_display_name(label):
    if not re.match(r'^gpt(?=[\s\-\d])', label, re.IGNORECASE):
        return label[:120]
    parts = label.replace('-', ' ').split()
    parts[0] = re.sub(r'^gpt', 'GPT', parts[0], flags=re.IGNORECASE)
    return ' '.join(part.capitalize() if part.islower() else part for part in parts)[:120]


@_observe_oauth('sync')
def sync_models(name, store):
    path = _profile(name)
    profile = _load(path)
    provider = profile.get('provider')
    if not provider:
        raise OAuthError('请先登录')
    cfg = store.chatgpt_proxy(provider)
    access = access_token(provider, cfg=cfg)
    try:
        with _network(cfg):
            catalog = _request(RESOURCE + '/models', bearer=access)
    except RemoteError as exc:
        if exc.status == 401:
            note_access_error(provider, access, exc.code)
        raise
    models = []
    for entry in catalog.get('models') or []:
        if entry.get('visibility') != 'list':
            continue
        slug = entry['slug']
        label = entry.get('display_name') or slug
        context = entry.get('context_window') or entry.get('context_length') or 128000
        digest = hashlib.sha256((provider + '/' + slug).encode()).hexdigest()[:20]
        modalities = entry.get('input_modalities')
        if not isinstance(modalities, list):
            modalities = []
        models.append(dict(id=f'chatgpt:{name}:{digest}', api_model=slug,
                           display_name=_model_display_name(label), context=context,
                           supports_vision='image' in modalities))
    if not models:
        raise OAuthError('此工作区未返回可见模型，原目录未变更')
    with _lock(name):
        current = _load(path)
        if current.get('provider') != provider or not _enabled(current.get('tokens', {})):
            raise OAuthError('同步期间授权已变更')
        store.sync_chatgpt(name, provider, models)
    return models


def main():
    parser = argparse.ArgumentParser(description='nyaliv3 · 本机 ChatGPT 套餐授权')
    parser.add_argument('command', choices=['login', 'sync', 'status', 'logout'])
    parser.add_argument('profile', nargs='?', default='personal', help='账号或工作区别名')
    parser.add_argument('--consent', action='store_true', help='显式重新申请套餐权限')
    args = parser.parse_args()
    name = args.profile
    path = _profile(name)
    if args.command == 'status':
        profile = _load(path)
        status = account_status(profile['provider']) if profile.get('provider') else '未登录'
        print(name, profile.get('email', ''), status)
        return
    store = get_default_model_source_store()
    if args.command == 'logout':
        revoked = logout(name, store=store)
        print('已本地退出。', '远端撤销成功。' if revoked else '未确认远端撤销，请在 ChatGPT 设置中检查。')
        return
    if args.command == 'login':
        print('授权后，所选 ChatGPT 模型及其后台请求会使用该工作区的套餐或额度。', USAGE)
        login(name, args.consent, store=store)
        print('身份验证成功。', _load(path).get('email', ''))
    models = sync_models(name, store)
    print('请刷新 Nyaliv3 页面选择模型：')
    for model in models:
        print(model['display_name'], model['api_model'])


if __name__ == '__main__':
    from observability.config import configure_cli, shutdown
    configure_cli('oauth-cli')
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit('已取消') from None
    except (OAuthError, OSError, ValueError, KeyError) as exc:
        raise SystemExit(str(exc)) from None
    finally:
        shutdown()
