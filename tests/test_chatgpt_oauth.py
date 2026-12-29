"""Offline integration tests. All OAuth credentials and replies are locally generated."""
import gc
import json
import sqlite3
import os
import tempfile
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

import chatgpt_oauth as auth
import client
from message import MessageSeq
from model_sources import ModelSourceError, ModelSourceStore, use_model_source_store
from server.model_retry import classify_model_error


original_request = auth._request


class Integration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        # Windows 不允许清理仍被 sqlite 循环引用持有的临时文件。
        self.addCleanup(gc.collect)
        self.enterContext(patch.object(auth, 'ROOT', self.root / 'auth'))
        self.store = ModelSourceStore(self.root / 'models.db')
        self.enterContext(use_model_source_store(self.store))
        self.request = self.enterContext(patch.object(auth, '_request', side_effect=self.remote))
        self.claims = dict(iss=auth.ISSUER, aud='issued', sub='user', nonce='nonce',
                           iat=int(time.time()), exp=int(time.time()) + 600)
        self.tokens = dict(token_type='Bearer', expires_in=3600, access_token='access-secret',
                           refresh_token='refresh-secret', scope=auth.SCOPES)
        self.catalog = [dict(visibility='hidden', slug='private'),
                        dict(visibility='list', slug='visible', display_name='Test')]
        self.path = auth._profile('demo')

    def remote(self, url, **kwargs):
        if url.endswith('openid-configuration'):
            return dict(issuer=auth.ISSUER, jwks_uri=auth.ISSUER + '/keys',
                        revocation_endpoint=auth.ISSUER + '/revoke')
        if url.endswith('/keys'):
            jwk = jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key(), as_dict=True)
            return {'keys': [dict(jwk, kid='k')]}
        if url.endswith('/token'):
            self.assertEqual(kwargs['form']['client_id'], 'issued')
            self.assertEqual(kwargs['form']['resource'], auth.RESOURCE)
            return dict(self.tokens, id_token=jwt.encode(self.claims, self.key,
                                                        algorithm='RS256', headers={'kid': 'k'}))
        if url == auth.RESOURCE + '/models':
            self.assertEqual(kwargs['bearer'], 'access-secret')
            return {'models': self.catalog}
        if url.endswith('/revoke'):
            self.assertEqual(kwargs['form']['token_type_hint'], 'refresh_token')
            return
        self.fail(url)

    def login(self):
        with patch.object(auth, 'authorize', return_value=('issued', 'nonce', {'code': 'abc'})):
            return auth.login('demo')

    def configure(self):
        self.provider = self.login()
        self.model = auth.sync_models('demo', self.store)[0]['id']
        self.cfg = self.store.require(self.model)

    def test_pkce_and_callback(self):
        url, params, verifier = auth.auth_url('http://127.0.0.1:111/auth/callback')
        next_url, second, other = auth.auth_url('redirect', 'issued')
        self.assertNotIn(verifier, url)
        self.assertIn('agent_name_hint=nyaliv3', url)
        self.assertNotIn('agent_name_hint', next_url)
        self.assertEqual(params['ext_agent_host_id'], second['ext_agent_host_id'])
        self.assertNotEqual(verifier, other)
        for key in ('state', 'nonce', 'code_challenge'):
            self.assertNotEqual(params[key], second[key])
        callback = auth.CALLBACK + '?state=x&'
        self.assertIsNone(auth.parse_callback(callback, 'y', None))
        for query in ('error=access_denied', 'code=c', 'code=c&code=d&client_id=i',
                      'code=c&client_id=dynamic_agent_client'):
            with self.assertRaises(auth.OAuthError):
                auth.parse_callback(callback + query, 'x', None)
        with self.assertRaises(auth.OAuthError):
            auth.parse_callback(callback + 'code=c&client_id=j', 'x', 'i')
        self.assertEqual(auth.parse_callback(callback + 'code=c', 'x', 'i'), ('i', 'c'))

    @unittest.skipUnless(os.getenv('NYA_TEST_LOOPBACK'), 'optional real loopback socket')
    def test_loopback(self):
        from http.client import HTTPConnection
        def open_browser(url):
            query = parse_qs(urlsplit(url).query)
            uri = urlsplit(query['redirect_uri'][0])
            def callback():
                conn = HTTPConnection(uri.hostname, uri.port, timeout=4)
                conn.request('GET', uri.path + '?code=c&client_id=issued&state=' + query['state'][0])
                self.assertEqual(conn.getresponse().status, 200)
                conn.close()
            self.worker = ThreadPoolExecutor(1)
            self.future = self.worker.submit(callback)
            return True
        with patch.object(auth.webbrowser, 'open', open_browser):
            client_id, nonce, grant = auth.authorize(None, False)
        self.future.result()
        self.worker.shutdown()
        self.assertEqual((client_id, grant['code']), ('issued', 'c'))

    def test_verification(self):
        self.login()
        original = self.path.read_bytes()
        for key, wrong in [('nonce', 'other'), ('aud', 'other'), ('sub', 'other'),
                           ('iss', 'other'), ('azp', 'other'), ('exp', 1234)]:
            with patch.dict(self.claims, {key: wrong}), self.assertRaises(auth.OAuthError):
                self.login()
            self.assertEqual(original, self.path.read_bytes())
        with self.assertRaises(auth.OAuthError):
            auth.verify_identity('invalid', 'issued', 'nonce')
        if os.name == 'posix':
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_missing_plan(self):
        self.tokens['scope'] = 'openid'
        provider = self.login()
        with self.assertRaises(auth.OAuthError):
            auth.access_token(provider)
        self.assertEqual(auth.account_status(provider), '未授权套餐')

    def test_single_refresh(self):
        self.tokens['expires_in'] = 20
        provider = self.login()
        replacement = dict(self.tokens, expires_in=3600, access_token='new', refresh_token='rotated')
        replacement.pop('scope')
        with patch.object(auth, '_grant', return_value=replacement) as refresh, ThreadPoolExecutor(8) as pool:
            self.assertEqual(list(pool.map(auth.access_token, [provider]*8)), ['new']*8)
            refresh.assert_called_once_with('issued', grant_type='refresh_token', refresh_token='refresh-secret')
        self.assertEqual(auth._load(self.path)['tokens']['refresh_token'], 'rotated')

    def test_logout_while_refreshing(self):
        self.tokens['expires_in'] = 20
        provider = self.login()
        started, release = threading.Event(), threading.Event()
        def refresh(*args, **kwargs):
            started.set()
            release.wait(3)
            return dict(self.tokens, expires_in=3600, refresh_token='updated')
        with patch.object(auth, '_grant', refresh), ThreadPoolExecutor(2) as pool:
            active = pool.submit(auth.access_token, provider)
            self.assertTrue(started.wait(2))
            logout = pool.submit(auth.logout, 'demo')
            release.set()
            active.result()
            self.assertTrue(logout.result())
        self.assertNotIn('tokens', auth._load(self.path))
        with self.assertRaises(auth.OAuthError):
            auth.access_token(provider)

    def test_catalog_display_names_and_resync(self):
        self.configure()
        old_id = self.model
        old_source = self.cfg['source_id']
        self.catalog = [
            dict(visibility='list', slug='visible', display_name='GPT-6.3-Astra'),
            dict(visibility='list', slug='gpt-6.3-astra'),
            dict(visibility='list', slug='other', display_name='Other-Model v2'),
            dict(visibility='list', slug='gpt-5.1-mini', display_name='GPT-5.1-mini'),
        ]
        models = auth.sync_models('demo', self.store)
        self.assertEqual([model['display_name'] for model in models],
                         ['GPT 6.3 Astra', 'GPT 6.3 Astra', 'Other-Model v2', 'GPT 5.1 Mini'])
        self.assertEqual([model['api_model'] for model in models],
                         ['visible', 'gpt-6.3-astra', 'other', 'gpt-5.1-mini'])
        self.assertEqual(models[0]['id'], old_id)
        self.assertEqual(self.store.require(old_id)['display_name'], 'GPT 6.3 Astra')
        self.assertEqual(self.store.require(old_id)['source_id'], old_source)

    def test_sync_input_modalities(self):
        self.configure()
        for modalities, expected in [
            (['text', 'image', 'audio'], (True, False, False)),
            (['text', 'video'], (False, False, False)),
            (None, (False, False, False)),
            ('audio', (False, False, False)),
        ]:
            with self.subTest(modalities=modalities):
                self.catalog = [dict(visibility='list', slug='visible')]
                if modalities is not None:
                    self.catalog[0]['input_modalities'] = modalities
                auth.sync_models('demo', self.store)
                cfg = self.store.require(self.model)
                self.assertEqual((cfg['supports_vision'], cfg['supports_audio'], cfg['supports_video']), expected)
                self.assertFalse(cfg['supports_file_api'])

    def _web(self):
        from server.app import create_app
        from server.conversations import ConversationStore
        from server.settings import SettingsStore
        conversations = ConversationStore(self.root / 'chat.db')
        settings = SettingsStore(self.root / 'settings.db')
        self.addCleanup(conversations._engine.dispose)
        self.addCleanup(settings._engine.dispose)
        app = create_app(model_source_store=self.store,
                         conversation_store=conversations, settings_store=settings,
                         auth_config={'state_file': self.root / 'auth.sqlite3',
                                      'key_file': self.root / 'authorized_keys.json'},
                         skill_root=str(self.root / 'skills'))
        return app.test_client(), conversations
    def test_oauth_ignores_legacy_media_flags(self):
        self.configure()
        with self.store._connect() as conn:
            conn.execute('UPDATE models SET supports_file_api=1, supports_audio=1, supports_video=1 WHERE id=?',
                         (self.model,))
        cfg = self.store.require(self.model)
        self.assertFalse(cfg['supports_file_api'])
        self.assertFalse(cfg['supports_audio'])
        self.assertFalse(cfg['supports_video'])
        with patch('media_files.requests.post') as post:
            with self.assertRaises(ValueError):
                client.media_files.audio_part(cfg, {'mime': 'audio/mpeg', 'name': 'test.mp3'}, b'test')
            with self.assertRaises(ValueError):
                client.media_files.file_id(dict(cfg, supports_file_api=True), b'test', 'image/png', 'test.png')
            post.assert_not_called()

    def test_catalog_and_public_api(self):
        self.configure()
        auth.sync_models('demo', self.store)
        self.assertEqual(len(self.store.list()), 1)
        self.assertEqual(self.cfg['api_key'], '')
        self.assertFalse(self.cfg['supports_video'])
        with self.assertRaises(ModelSourceError):
            self.store.update_source(self.cfg['source_id'], {'endpoint': 'https://example.org'})
        with self.assertRaises(ModelSourceError):
            self.store.update_model(self.model, {'supports_file_api': True})
        with self.assertRaises(ValueError):
            client._auth_headers(dict(self.cfg, endpoint='https://example.org'), 'text/event-stream')
        http, _ = self._web()
        for path in ('/', '/api/models', '/api/model-sources'):
            response = http.get(path, base_url='http://127.0.0.1:5002')
            self.assertEqual(response.status_code, 200, response.data[:150])
            self.assertNotIn(b'-secret', response.data)
        self.assertEqual(response.json['sources'][0]['plan_status'], '已授权')
        endpoint = '/api/model-sources/chatgpt'
        origin = 'http://127.0.0.1:5002'
        payload = {'profile': 'demo', 'action': 'login'}
        csrf = http.get('/api/auth/status', base_url=origin).json['csrf_token']
        self.assertFalse(response.json['sources'][0]['cache_key_override'])
        url = '/api/model-sources/' + str(self.cfg['source_id'])
        headers = {'Origin': origin, 'X-CSRF-Token': csrf}
        for payload_patch, status in [({'cache_key_override': True}, 200),
                                      ({'cache_key_override': 1}, 400),
                                      ({'cache_key_override': False, 'api_key': 'x'}, 400)]:
            r = http.patch(url, json=payload_patch, base_url=origin, headers=headers)
            self.assertEqual(r.status_code, status, r.data)
            self.assertNotIn(b'-secret', r.data)
        self.assertTrue(http.get('/api/model-sources', base_url=origin).json['sources'][0]['cache_key_override'])
        self.assertEqual(http.post(endpoint, json=payload, base_url=origin).status_code, 403)
        with patch.object(auth, 'authorize', return_value=('issued', 'nonce', {'code': 'abc'})):
            for action in ['login', 'sync', 'logout']:
                payload['action'] = action
                r = http.post(endpoint, json=payload, base_url=origin, headers={'Origin': origin, 'X-CSRF-Token': csrf})
                self.assertEqual(r.status_code, 200, r.data)
                self.assertNotIn(b'-secret', r.data)
        self.assertEqual(auth.account_status(self.provider), '未登录')

    @unittest.skipUnless(os.getenv('NYALI_OAUTH_UI') == '1', 'opt-in: offline Chromium')
    def test_reauth_from_paused_question(self):
        from playwright.sync_api import sync_playwright, expect
        self.configure()
        http, conversations = self._web()
        conversations.create('nyaliv3_code', self.model, 'high', True, title='Offline', cwd=str(self.root))
        origin = 'http://127.0.0.1:5002'
        question = dict(type='question', id='paused', tool='__model_retry__', question='Refresh uncertain',
                        code='oauth_reauth_required', reauth_profile='demo', retry_actions=[
                            dict(value='retry', label='继续重试'), dict(value='stop', label='停止本轮任务')])
        logins, answers, held = [], [], []

        def serve(route):
            req = route.request
            path = urlsplit(req.url).path
            if not req.url.startswith(origin + '/'):
                return route.abort()
            if req.method == 'GET':
                with http.get(path, base_url=origin) as response:
                    response.direct_passthrough = False
                    return route.fulfill(status=response.status_code, content_type=response.content_type, body=response.data)
            if path == '/api/chat':
                return route.fulfill(content_type='application/x-ndjson', body=json.dumps(question) + '\n')
            if path == '/api/model-sources/chatgpt':
                logins.append(req.post_data_json)
                if len(logins) == 1:
                    return route.fulfill(status=400, json={'error': 'login cancelled'})
                if len(logins) == 3:
                    held.append(route)
                    return
                return route.fulfill(json={'message': 'ok'})
            if path == '/api/answer':
                answers.append(req.post_data_json)
                return route.fulfill(content_type='application/x-ndjson', body='{"type":"run_end"}\n')
            route.abort()

        with sync_playwright() as pw, pw.chromium.launch() as browser:
            page = browser.new_page(service_workers='block', reduced_motion='reduce')
            page.set_default_timeout(5000)
            page.route('**/*', serve)
            for index, width in enumerate((390, 1280)):
                page.set_viewport_size({'width': width, 'height': 850})
                page.goto(origin + '/')
                page.get_by_text('已打开会话「Offline」', exact=True).wait_for(state='attached')
                page.locator('#input').fill('test')
                with page.expect_request(origin + '/api/chat'):
                    page.locator('#sendBtn').click()
                login = page.get_by_role('button', name='重新登录并继续')
                expect(login).to_be_enabled()
                if not index:
                    login.press('Enter')
                    expect(page.locator('.question-card [role=status]')).to_contain_text('login cancelled')
                    self.assertFalse(answers)
                    login.click()
                else:
                    login.click()
                    expect(login).to_be_disabled()
                    page.get_by_role('button', name='停止本轮任务').click()
                expect(page.locator('.question-card')).to_have_class('question-card answered')
                if held:
                    held.pop().fulfill(json={'message': 'ok'})
                    page.wait_for_load_state('networkidle')
        self.assertEqual(logins, [{'action': 'login', 'profile': 'demo'}] * 3)
        self.assertEqual([(r['question_id'], r['answer']) for r in answers], [('paused', 'retry'), ('paused', 'stop')])

    def test_refresh_timeout_and_earliest(self):
        self.tokens.update(expires_in=12, earliest_refresh_at=time.time() + 9)
        provider = self.login()
        with patch.object(auth, '_grant', side_effect=auth.OAuthError('timeout')) as refresh:
            self.assertEqual(auth.access_token(provider), 'access-secret')
            refresh.assert_not_called()
            with patch.object(auth.time, 'time', return_value=time.time()+15):
                for _ in range(2):
                    with self.assertRaises(auth.OAuthError):
                        auth.access_token(provider)
            self.assertEqual(refresh.call_count, 1)

    def test_refresh_read_timeout_pauses_once_and_recovers_after_login(self):
        from server.engine import run_agent
        self.configure()
        auth.note_access_error(self.provider, 'access-secret', 'access_token_expired')
        seq = MessageSeq()
        seq.user('test')
        prompt = Mock(sampling=None)
        prompt.build_tools.return_value = []
        with patch.object(auth, '_request', original_request), patch.object(auth.requests, 'request',
                side_effect=auth.requests.ReadTimeout('proxy-secret')) as post, self.stream([]) as stream:
            for attempt in range(2):
                events = list(run_agent(seq, prompt, self.model, max_rounds=1,
                                        defer_pending=True, persist_messages=False))
                question, = [e for e in events if e['type'] == 'question']
                self.assertEqual(question['tool'], '__model_retry__')
                self.assertEqual(question['code'], 'oauth_reauth_required')
                self.assertEqual(question['reauth_profile'], 'demo')
                self.assertIn('重新登录', question['question'])
                self.assertIn('上次刷新结果未知' if attempt else '响应超时', question['question'])
                self.assertNotIn('稍后重试', question['question'])
                self.assertNotIn('-secret', repr(events))
                self.assertNotIn(self.provider, repr(question))
            post.assert_called_once()
            stream.assert_not_called()
        self.assertTrue(auth._load(self.path)['refresh_pending'])
        self.assertEqual(self.login(), self.provider)
        self.assertNotIn('refresh_pending', auth._load(self.path))
        self.assertEqual(auth.access_token(self.provider), 'access-secret')

    def test_connect_failure_can_retry_same_grant(self):
        from urllib3.exceptions import MaxRetryError, NewConnectionError, ProxyError
        refused = NewConnectionError(None, 'proxy-secret')
        for error in (auth.requests.ConnectTimeout('proxy-secret'),
                      auth.requests.ConnectionError(MaxRetryError(None, '/', refused)),
                      auth.requests.exceptions.ProxyError(MaxRetryError(None, '/', ProxyError('proxy-secret', refused)))):
            with self.subTest(error=type(error).__name__):
                self.rotate()
                cfg = dict(provider=self.provider, endpoint=auth.RESOURCE, api_type='responses')
                with patch.object(auth, '_request', original_request), patch.object(auth.requests, 'request', side_effect=error):
                    with self.assertRaises(auth.requests.ConnectionError) as caught:
                        client._auth_headers(cfg, 'text/event-stream')
                decision = classify_model_error(caught.exception)
                self.assertTrue(decision.retryable)
                self.assertEqual(decision.code, 'network_disconnected')
                self.assertNotIn('proxy-secret', decision.reason)
                self.assertNotIn('refresh_pending', auth._load(self.path))
                self.assertEqual(auth.access_token(self.provider), 'successor')
                self.claims['nonce'] = 'nonce'

    def test_ambiguous_disconnect_must_not_resend(self):
        self.rotate()
        with patch.object(auth, '_request', original_request), patch.object(auth.requests, 'request',
                side_effect=auth.requests.ConnectionError('proxy-secret')) as post:
            for _ in range(2):
                with self.assertRaises(auth.ReauthRequired) as caught:
                    auth.access_token(self.provider)
                self.assertNotIn('proxy-secret', str(caught.exception))
            post.assert_called_once()

    def test_refresh_uncertain_response_vs_explicit_refusal(self):
        for status, code, pending in [(200, '', True), (503, '', True), (503, 'temporarily_unavailable', False),
                                      (407, '', False), (429, '', False)]:
            with self.subTest(status=status, code=code):
                self.tokens['expires_in'] = 10
                provider = self.login()
                response = Mock(status_code=status, headers={}, text=json.dumps({'error': code}))
                response.json.side_effect = auth.requests.exceptions.JSONDecodeError('bad', 'x', 0)
                with patch.object(auth, '_request', original_request), patch.object(auth.requests, 'request',
                        return_value=nullcontext(response)) as post:
                    with self.assertRaises(auth.OAuthError) as caught:
                        auth.access_token(provider)
                    self.assertEqual(isinstance(caught.exception, auth.ReauthRequired), pending)
                    self.assertEqual(bool(auth._load(self.path).get('refresh_pending')), pending)
                    if pending:
                        with self.assertRaises(auth.ReauthRequired):
                            auth.access_token(provider)
                    else:
                        self.assertEqual(caught.exception.status, status)
                    post.assert_called_once()

    def test_unauthorized(self):
        self.configure()
        seq = MessageSeq()
        seq.user('hi')
        with self.stream([], 401), self.assertRaises(client.ModelAPIError) as caught:
            list(client.stream_completions(seq, model=self.model))
        self.assertFalse(classify_model_error(caught.exception).retryable)
        self.assertEqual(classify_model_error(caught.exception).code, 'auth_failed')
        self.assertIsNone(caught.exception.reauth_profile)
        self.assertIn('核对账号', str(caught.exception))
        self.assertEqual(auth.access_token(self.provider), 'access-secret')
        self.assertEqual(auth.account_status(self.provider), '已授权')

    def test_structured_auth_errors(self):
        self.configure()
        seq = MessageSeq()
        seq.user('hi')
        for status, code, message in [
            (401, 'subscription_sharing_invalid_user', '验证套餐所属账号'),
            (403, 'chatpass_v2_scope_not_authorized', '缺少授权'),
            (403, 'subscription_sharing_user_not_eligible', '资格'),
            (401, 'invalid_token', '凭据未被接受'),
            (401, 'invalid_client', '注册无效'),
        ]:
            body = {'error': {'code': code, 'message': 'secret', 'param': 'model'}}
            with self.stream([], status, body, {'x-request-id': 'req_safe'}), self.assertRaises(client.ModelAPIError) as caught:
                list(client.stream_completions(seq, model=self.model))
            self.assertNotIn('secret', str(caught.exception))
            self.assertIn(message, str(caught.exception))
            self.assertEqual(caught.exception.detail['request_id'], 'req_safe')
            self.assertFalse(classify_model_error(caught.exception).retryable)
            self.assertEqual(auth.access_token(self.provider), 'access-secret')

    def test_explicit_expiry_refreshes_once_without_replaying_model(self):
        self.configure()
        auth.note_access_error(self.provider, 'stale', 'token_expired')
        self.assertEqual(auth.access_token(self.provider), 'access-secret')
        seq = MessageSeq()
        seq.user('hi')
        with self.stream([], 401, {'error': 'access_token_expired'}) as stream, self.assertRaises(client.ModelAPIError):
            list(client.stream_completions(seq, model=self.model))
        self.assertEqual(stream.call_count, 1)
        with patch.object(auth, '_grant', return_value=dict(self.tokens, access_token='renewed')) as grant:
            self.assertEqual(auth.access_token(self.provider), 'renewed')
            grant.assert_called_once()

    def rotate(self):
        self.tokens['expires_in'] = 10
        self.provider = self.login()
        self.claims.pop('nonce')
        self.tokens.update(access_token='successor', refresh_token='renewed', expires_in=3600)

    def interrupt(self):
        self.rotate()
        with patch.object(auth, '_endpoint', side_effect=auth.OAuthError('offline')):
            with self.assertRaises(auth.VerificationUnavailable):
                auth.access_token(self.provider)
        profile = auth._load(self.path)
        self.assertNotIn('tokens', profile)
        self.assertEqual(profile['rotation']['tokens']['refresh_token'], 'renewed')
        self.assertEqual(auth.account_status(self.provider), '等待身份复核')

    def test_recover_after_identity_expiry_in_new_process(self):
        import subprocess
        import sys
        self.interrupt()
        jwk = jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key(), as_dict=True)
        # Use an independent interpreter and the same temporary persisted state.
        script = """
from pathlib import Path
from unittest.mock import patch
import chatgpt_oauth as a
import time
import sys
import json
a.ROOT = Path(sys.argv[1])
key = json.loads(sys.argv[3])
def request(url, **kwargs):
    assert not kwargs
    if url.endswith('/keys'):
        return {'keys':[dict(key, kid='k')]}
    assert url.endswith('openid-configuration')
    return dict(issuer=a.ISSUER, jwks_uri=a.ISSUER+'/keys')
with patch.object(a, '_request', request), patch.object(a.time, 'time', return_value=time.time()+900):
    assert a.access_token(sys.argv[2]) == 'successor'
"""
        subprocess.run([sys.executable, '-B', '-c', script, str(auth.ROOT), self.provider,
                        json.dumps(jwk)], check=True, timeout=20)
        self.assertNotIn('rotation', auth._load(self.path))
        self.assertEqual(auth.access_token(self.provider), 'successor')

    def test_future_receipt_rejected(self):
        self.interrupt()
        profile = auth._load(self.path)
        profile['rotation']['received'] = time.time() + 60
        auth._atomic(self.path, profile)
        with self.assertRaises(auth.InvalidIdentity):
            auth.access_token(self.provider)
        self.assertNotIn('rotation', auth._load(self.path))

    def test_expired_successor_never_used(self):
        self.interrupt()
        with patch.object(auth.time, 'time', return_value=time.time()+3700):
            with self.assertRaises(auth.OAuthError):
                auth.access_token(self.provider)
            with patch.object(auth, '_grant', return_value=dict(self.tokens, access_token='second')) as grant:
                self.assertEqual(auth.access_token(self.provider), 'second')
                grant.assert_called_once_with('issued', grant_type='refresh_token', refresh_token='renewed')

    def test_refresh_rejects_identity_changes(self):
        for field, value in [('sub', 'other'), ('aud', 'another-client'), ('azp', 'other'),
                             ('iss', 'other'), ('exp', 123), ('iat', time.time()+300),
                             ('nbf', time.time()+300)]:
            with self.subTest(field=field):
                self.claims['nonce'] = 'nonce'
                self.rotate()
                with patch.dict(self.claims, {field: value}), self.assertRaises(auth.InvalidIdentity):
                    auth.access_token(self.provider)
                profile = auth._load(self.path)
                self.assertEqual(profile['client'], 'issued')
                self.assertEqual(profile['sub'], 'user')
                self.assertNotIn('tokens', profile)
                self.assertNotIn('rotation', profile)
                self.assertEqual(auth.account_status(self.provider), '需要重新登录')

    def test_invalid_signature_after_refresh(self):
        self.rotate()
        other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        raw = jwt.encode(self.claims, other, algorithm='RS256', headers={'kid': 'k'})
        with patch.object(auth, '_grant', return_value=dict(self.tokens, id_token=raw)):
            with self.assertRaises(auth.InvalidIdentity):
                auth.access_token(self.provider)
        self.assertNotIn('tokens', auth._load(self.path))

    def test_pending_logout_revokes_successor(self):
        self.interrupt()
        self.assertTrue(auth.logout('demo'))
        self.assertEqual(self.request.call_args.kwargs['form']['token'], 'renewed')
        self.assertNotIn('rotation', auth._load(self.path))
        self.assertEqual(auth.account_status(self.provider), '未登录')

    def test_recovery_after_interrupted_promotion(self):
        self.rotate()
        save = auth._atomic
        def fail_final(path, profile):
            if profile.get('tokens', {}).get('access_token') == 'successor':
                raise OSError('disk unavailable')
            save(path, profile)
        with patch.object(auth, '_atomic', fail_final), self.assertRaises(OSError):
            auth.access_token(self.provider)
        with patch.object(auth, '_grant', side_effect=AssertionError):
            self.assertEqual(auth.access_token(self.provider), 'successor')

    def test_token_endpoint_errors(self):
        for code in ['invalid_client', 'invalid_grant', 'refresh_token_reused', 'token_expired']:
            self.claims['nonce'] = 'nonce'
            self.rotate()
            response = Mock(status_code=401, headers={}, text=json.dumps({'error': code}))
            with patch.object(auth, '_request', original_request), patch.object(auth.requests, 'request',
                    return_value=nullcontext(response)), self.assertRaises(auth.OAuthError):
                auth.access_token(self.provider)
            self.assertEqual('tokens' in auth._load(self.path), code == 'invalid_client')
            self.assertNotIn('refresh_pending', auth._load(self.path))

    def test_catalog_401_keeps_session(self):
        self.configure()
        response = Mock(status_code=401, headers={}, text='not JSON')
        with patch.object(auth, '_request', original_request), patch.object(auth.requests, 'request',
                return_value=nullcontext(response)), self.assertRaises(auth.RemoteError):
            auth.sync_models('demo', self.store)
        self.assertEqual(auth.access_token(self.provider), 'access-secret')

    def test_plan_metadata(self):
        self.claims['https://api.openai.com/auth'] = {'chatgpt_plan_type': 'plus'}
        self.configure()
        self.assertEqual(auth.account_info(self.provider)['plan_usage']['type'], 'Plus')
        seq = MessageSeq()
        seq.user('hello')
        completed = {'type': 'response.completed', 'response': {'output': []}}
        headers = {'x-codex-primary-used-percent':'33.6', 'x-codex-primary-window-minutes':'300'}
        with self.stream([completed], headers=headers):
            list(client.stream_completions(seq, model=self.model))
        info = auth.account_info(self.provider)['plan_usage']
        self.assertEqual(info['windows'][0]['remaining'], 66.4)
        event = dict(type='codex.rate_limits', plan_type='pro', credits={'balance': '12.5'}, rate_limits={
            'secondary': {'used_percent': 62, 'window_minutes': 10080, 'reset_at': int(time.time())+100}})
        with self.stream([event, completed]):
            list(client.stream_completions(seq, model=self.model))
        info = auth.account_info(self.provider)['plan_usage']
        self.assertEqual(info['type'], 'Pro')
        self.assertEqual(info['credits']['balance'], '12.5')
        self.assertEqual(info['windows'][1]['remaining'], 38)
        self.assertNotIn('secret', json.dumps(info))
        with patch.object(auth.time, 'time', return_value=time.time()+150):
            self.assertEqual(len(auth.account_info(self.provider)['plan_usage']['windows']), 1)
        with patch.object(auth.time, 'time', return_value=time.time()+1000):
            self.assertEqual(auth.account_info(self.provider)['plan_usage']['windows'], [])

    def test_usage_limit_has_no_fabricated_balance(self):
        self.configure()
        seq = MessageSeq()
        seq.user('hello')
        with self.stream([], 429, {'error':{'code': auth.plan.LIMIT}}), self.assertRaises(client.ModelAPIError) as caught:
            list(client.stream_completions(seq, model=self.model))
        self.assertFalse(classify_model_error(caught.exception).retryable)
        info = auth.account_info(self.provider)['plan_usage']
        self.assertTrue(info['limited'])
        self.assertIsNone(info['type'])
        self.assertEqual(info['windows'], [])

    def test_normal_provider(self):
        model = self.store.create(dict(provider='chatgpt:fake:fake', api_key='key',
                 endpoint='https://example.org', api_type='responses', context=10000,
                 id='regular', api_model='model', display_name='Regular', max_output_tokens=100))
        self.assertEqual(model['provider'], 'custom')
        seq = MessageSeq()
        seq.system('system')
        seq.user('test')
        with self.stream([dict(type='response.completed', response={'output': []})]) as stream:
            list(client.stream_completions(seq, model=model['id'], sampling={'temperature': 0.5}))
        kwargs = stream.call_args.kwargs
        self.assertEqual(kwargs['headers']['Authorization'], 'Bearer key')
        self.assertEqual(kwargs['json']['max_output_tokens'], 100)
        self.assertEqual(kwargs['json']['temperature'], 0.5)
        self.assertEqual(kwargs['json']['input'][0]['role'], 'system')

    def test_oauth_session_across_rounds_and_reload(self):
        from server.engine import run_agent, SCOPE_MAIN, SCOPE_SUBAGENT
        self.configure()
        self.store.update_source(self.cfg['source_id'], {'cache_key_override': True})
        parent, child, other = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        events = [dict(type='response.output_text.delta', delta='done'),
                  dict(type='response.completed', response={'output': [], 'prompt_cache_key': 'remote'})]

        def request(cid, sub=None, key=None):
            seq = MessageSeq()  # 模拟下次 HTTP 请求重建上下文
            seq.user('test')
            prompt = Mock()
            prompt.build_tools.return_value = []
            prompt.sampling = None
            with self.stream(events) as stream:
                list(run_agent(seq, prompt, self.model, conversation_id=cid.hex,
                               usage_scope=SCOPE_SUBAGENT if sub else SCOPE_MAIN,
                               usage_scope_id=sub.hex if sub else None,
                               prompt_cache_key=key, max_rounds=1, persist_messages=False))
            stream.assert_called_once()
            sent = stream.call_args.kwargs
            self.assertEqual(sent['headers']['session_id'], str(sub or cid))
            self.assertNotIn('session_id', sent['json'])
            self.assertEqual(sent['json']['prompt_cache_key'], key or str(cid))
            self.assertEqual(seq._prompt_cache_key, 'remote')
            return seq._prompt_cache_key

        saved = request(parent)
        request(parent, key=saved)
        request(other, key=saved)
        request(parent, child, key=str(parent))  # fork 仍使用独立的 session_id
        request(parent, child, key=saved)

    def test_oauth_session_without_persistent_id(self):
        self.configure()
        def send(seq, key):
            with self.stream([dict(type='response.completed', response={'output': []})]) as stream:
                list(client.stream_completions(seq, model=self.model, prompt_cache_key=key))
            return stream.call_args.kwargs['headers']['session_id']
        seq = MessageSeq()
        seq.user('test')
        first = send(seq, 'a')
        self.assertEqual(uuid.UUID(first).version, 4)
        self.assertEqual(first, send(seq, 'b'))
        other = MessageSeq()
        other.user('test')
        self.assertNotEqual(first, send(other, 'a'))

    def test_cache_key_per_source(self):
        self.configure()
        source = self.store.create_source(dict(name='Custom', endpoint='https://example.org',
            api_type='responses', models=[dict(id=i, api_model=i, display_name=i, context=10000)
                                         for i in ('first', 'second')]))
        self.assertFalse(source['cache_key_override'])
        seq = MessageSeq()
        seq.user('test')
        events = [dict(type='response.created', response={'prompt_cache_key': 'temporary'}),
                  dict(type='response.completed', response={'output': [], 'prompt_cache_key': 'remote'})]
        for mid in (self.model, 'first'):
            cfg = self.store.require(mid)
            self.assertFalse(cfg['cache_key_override'])
            for enabled in (False, True, False):
                self.store.update_source(cfg['source_id'], {'cache_key_override': enabled})
                if mid == self.model:
                    auth.sync_models('demo', self.store)
                    self.assertFalse(self.store.require('first')['cache_key_override'])
                else:
                    self.assertEqual(self.store.require('second')['cache_key_override'], enabled)
                self.assertEqual(self.store.require(mid)['reasoning_revision'], cfg['reasoning_revision'])
                with self.stream(events) as stream:
                    result = list(client.stream_completions(seq, model=mid, prompt_cache_key='local',
                                                            oauth_session_id='a' * 32))
                headers = stream.call_args.kwargs['headers']
                if mid == self.model:
                    self.assertEqual(headers['session_id'], str(uuid.UUID('a' * 32)))
                else:
                    self.assertNotIn('session_id', headers)
                self.assertEqual(stream.call_args.kwargs['json']['prompt_cache_key'], 'local')
                self.assertEqual([e['key'] for e in result if e['type'] == '_prompt_cache_key'],
                                 ['remote'] if enabled else [])
        self.store.update_source(source['id'], {'api_type': 'completion'})
        with self.assertRaises(ModelSourceError):
            self.store.update_source(source['id'], {'cache_key_override': True})

    def test_cache_v7_migration(self):
        self.configure()
        conn = sqlite3.connect(self.store.path)
        try:
            conn.execute('ALTER TABLE model_connections DROP COLUMN cache_key_override')
            conn.execute('PRAGMA user_version=7')
            conn.commit()
        finally:
            conn.close()
        migrated = ModelSourceStore(self.store.path)
        self.assertFalse(migrated.require(self.model)['cache_key_override'])
        migrated.update_source(self.cfg['source_id'], {'cache_key_override': True})
        self.assertTrue(ModelSourceStore(self.store.path).require(self.model)['cache_key_override'])

    def test_cache_missing_and_zero(self):
        from server.conversations import ConversationStore, session_usage_summary
        from server.engine import _UsageRecorder
        self.store.create_source(dict(name='Custom', endpoint='https://example.org', api_type='responses',
            models=[dict(id='priced', api_model='priced', display_name='Priced', context=10000,
                         price=dict(hit=1, miss=10, out=0, write=0))]))
        store = ConversationStore(self.root / 'ledger.db')
        self.addCleanup(store._engine.dispose)
        cid = store.create('role', 'priced', 'high', True)['id']
        recorder = _UsageRecorder(store, cid, 'priced')
        for i, (details, known, hit, miss) in enumerate([
                ({}, False, 0, 0), ({'cached_tokens': None}, False, 0, 0),
                ({'cached_tokens': 0}, True, 0, 100), ({'cached_tokens': 80}, True, 80, 20)]):
            raw = client._responses_usage(dict(input_tokens=100, output_tokens=5, input_tokens_details=details))
            self.assertEqual(client.normalize_chat_usage(raw), raw)
            result = recorder.record(raw, invocation_id=str(i), label='test')
            self.assertEqual(result['cache_known'], known)
            self.assertEqual(result['session_usage']['cache_known'], known)
            self.assertEqual(result['prompt_cache_hit_tokens'], hit)
            self.assertEqual(result['prompt_cache_miss_tokens'], miss)
            self.assertEqual(result['turn_cost'], (hit + (100-hit)*10)/1e6)
            self.assertEqual(result['session_usage']['tokens'], 105)
        recorder.record(raw, invocation_id='3', label='replay')
        sub = _UsageRecorder(store, cid, 'priced', scope='subagent', scope_id='s')
        sub.record(dict(prompt_tokens=20), invocation_id='sub', label='sub')
        saved = store.get(cid)['usage']
        self.assertEqual((saved['total_hit'], saved['total_miss'], saved['total_cache_unknown_tokens']), (80, 120, 200))
        self.assertEqual(saved['subagents']['s']['total_cache_unknown_tokens'], 20)
        self.assertEqual([t['cache_known'] for t in saved['history']], [False, False, True, True, False])
        self.assertTrue(session_usage_summary({'hit': 0, 'miss': 30})['cache_known'])
        self.assertFalse(client.normalize_chat_usage({'prompt_tokens': 30})['cache_known'])
        self.assertTrue(client.normalize_chat_usage({'prompt_tokens_details': {'cached_tokens': 0}})['cache_known'])
        self.assertTrue(client.normalize_chat_usage({'prompt_cache_hit_tokens': 0})['cache_known'])

    def test_title_unknown_cache_keeps_main_context(self):
        from server.conversations import ConversationStore
        from server.title_generation import TitleGenerator
        self.configure()
        store = ConversationStore(self.root / 'titles.db')
        self.addCleanup(store._engine.dispose)
        cid = store.create('role', self.model, 'high', True)['id']
        store.save_usage(cid, {'tokens': 120, 'hit': 80, 'miss': 20, 'completion': 20,
                               'total_hit': 80, 'total_miss': 20, 'total_completion': 20})
        generator = TitleGenerator(store, {}, self.store)
        generator.settings = Mock()
        generator.settings.get.return_value = self.model
        for_title = client._responses_usage({'input_tokens': 70, 'output_tokens': 3})
        done = threading.Event()
        finish = store.finish_title
        def finished(*args):
            finish(*args)
            done.set()
        with patch('server.title_generation.request_title', return_value=('test', for_title)), \
                patch.object(store, 'finish_title', side_effect=finished):
            generator(cid, [{'role': 'user', 'content': 'test'}])
            self.assertTrue(done.wait(5))
        u = store.get(cid)['usage']
        self.assertEqual((u['tokens'], u['hit'], u['miss']), (120, 80, 20))
        self.assertEqual((u['total_miss'], u['total_cache_unknown_tokens']), (20, 70))
        self.assertFalse(u['history'][-1]['cache_known'])

    def stream(self, events, status=200, body=None, headers=None):
        response = Mock(status_code=status, text=json.dumps(body), headers=headers or {})
        response.iter_lines.return_value = [b'data: ' + json.dumps(e).encode() for e in events]
        return patch.object(client, '_open_stream', return_value=nullcontext(response))

    def test_tools_and_stream(self):
        self.configure()
        seq = MessageSeq()
        seq.system('rules')
        seq.user('test')
        tool = {'type': 'function', 'function': {'name': 'read'}}
        item = dict(type='function_call', name='read', namespace='nyaliv3', call_id='c', arguments='{}')
        with self.stream([dict(type='response.completed', response={'output': [item]})]) as stream:
            result = list(client.stream_responses(seq, tools=[tool], model=self.model,
                          sampling={'temperature': 1, 'service_tier': 'priority'}))
        self.assertEqual(result[-1]['content'], 'tool_calls')
        kwargs = stream.call_args.kwargs
        self.assertFalse(kwargs['allow_redirects'])
        self.assertEqual(kwargs['headers']['Authorization'], 'Bearer access-secret')
        payload = kwargs['json']
        self.assertEqual(payload['tools'][0]['type'], 'namespace')
        self.assertEqual(payload['input'][0]['role'], 'developer')
        self.assertNotIn('temperature', payload)
        self.assertNotIn('service_tier', payload)
        seq.assistant('', tool_calls=[dict(id='c', type='function', function=dict(name='read', arguments='{}'))])
        seq.tool('ok', 'c')
        with self.stream([dict(type='response.completed', response={'output': []})]) as follow:
            list(client.stream_responses(seq, tools=[tool], model=self.model))
        items = follow.call_args.kwargs['json']['input']
        self.assertEqual(items[-2]['namespace'], 'nyaliv3')
        self.assertEqual(items[-1]['call_id'], 'c')

    def test_persistent_clock_and_replay(self):
        self.configure()
        seq = MessageSeq()
        seq.system('rules')
        seq.user('test')
        items = [{'type': kind} for kind in ('reasoning_deadline', 'current_time_reminder',
                                             'clock_call', 'clock_call_output')]
        events = [{'type': 'response.output_item.added', 'item': item} for item in items]
        events.append({'type': 'response.completed', 'response': {'output': items}})
        tool = {'type': 'function', 'function': {'name': 'read'}}
        with self.stream(events) as stream:
            result = list(client.stream_responses(seq, tools=[tool], model=self.model,
                          effort='persistent', sampling={'reasoning_deadline': '45m'}))
        payload = stream.call_args.kwargs['json']
        self.assertEqual(payload['reasoning']['experimental']['persistent'], {'deadline': '45m'})
        self.assertNotIn('effort', payload['reasoning'])
        self.assertEqual([t['type'] for t in payload['tools']], ['namespace', 'clock'])
        self.assertEqual(payload['input'][0], {'role': 'developer', 'content': 'rules'})
        self.assertFalse(any(e['type'] == 'tool' for e in result))
        saved = next(e['items'] for e in result if e['type'] == '_response_items')
        self.assertEqual(saved, items)
        seq.assistant('', response_items=saved, response_origin=client.origin_for(client.model_config(self.model)))
        with self.stream(events) as follow:
            list(client.stream_responses(seq, model=self.model, effort='persistent'))
        payload = follow.call_args.kwargs['json']
        self.assertEqual(payload['tools'], [{'type': 'clock'}])
        self.assertEqual(payload['input'][-len(items):], items)
        self.assertEqual(payload['reasoning']['experimental']['persistent']['deadline'], '24h')

    def test_persistent_plain_responses_and_legacy_effort(self):
        self.configure()
        seq = MessageSeq()
        seq.system('rules')
        seq.user('test')
        events = [{'type': 'response.completed', 'response': {'output': []}}]
        for effort in ('persistent', 'max', 'ultra'):
            with self.stream(events) as stream, patch.object(client, 'is_chatgpt', return_value=False), \
                    patch.object(client, '_auth_headers', return_value={}):
                list(client.stream_responses(seq, model=self.model, effort=effort,
                     sampling={'reasoning_deadline': '6h', 'top_p': 0.4}))
            payload = stream.call_args.kwargs['json']
            self.assertEqual(payload['input'][0]['content'], 'rules')
            self.assertEqual(payload['top_p'], 0.4)
            self.assertNotIn('reasoning_deadline', payload)
            if effort == 'persistent':
                self.assertEqual(payload['tools'], [{'type': 'clock'}])
                self.assertNotIn('effort', payload['reasoning'])
                self.assertEqual(payload['reasoning']['experimental']['persistent']['deadline'], '6h')
            else:
                self.assertEqual(payload['tools'], [])
                self.assertNotIn('experimental', payload['reasoning'])
                self.assertEqual(payload['reasoning']['effort'], 'max')

    def test_failures(self):
        self.configure()
        seq = MessageSeq()
        seq.user('hi')
        error = {'code': 'subscription_sharing_usage_limit_exceeded', 'message': 'secret'}
        for events, status, retry in [([], 429, True), ([], 503, True), ([], 200, True),
                ([dict(type='response.failed', response={'error': error})], 200, False),
                ([dict(type='error', error=error), dict(type='response.completed')], 200, False)]:
            with self.stream(events, status), self.assertRaises(client.ModelAPIError) as caught:
                list(client.stream_responses(seq, model=self.model))
            self.assertNotIn('secret', str(caught.exception))
            self.assertEqual(classify_model_error(caught.exception).retryable, retry)

    def test_auxiliary(self):
        self.configure()
        from server.title_generation import request_title
        from server.approval import review_permission
        for content in ['A title', '{"decision":"deny","reason":"test"}']:
            with self.stream([dict(type='response.completed', response={'output_text': content})]) as stream:
                if content.startswith('{'):
                    self.assertEqual(review_permission(self.model, tool_name='test')['decision'], 'deny')
                else:
                    self.assertEqual(request_title(self.cfg, 'Hi')[0], content)
            self.assertTrue(stream.call_args.kwargs['json']['stream'])
