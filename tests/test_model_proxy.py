"""供应商代理回归。只使用临时数据库、模拟 OAuth 与回环 HTTP 服务。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import sqlite3
import threading
from unittest.mock import MagicMock, patch

import pytest
import requests

import chatgpt_oauth as oauth
import client
from model_proxy import proxy_errors, proxy_kwargs
from model_sources import ModelSourceError, ModelSourceStore, use_model_source_store, validate_proxy


SECRET = 'proxy-canary'
URL = f'http://demo:{SECRET}@127.0.0.1:8080'
CUSTOM = dict(proxy_mode='custom', proxy_url=URL)
MODEL = dict(id='local', display_name='Local', api_model='upstream', context=4096)
SOURCE = dict(name='Demo', api_type='responses', endpoint='https://upstream.invalid/v1',
              api_key='key-canary', models=[MODEL])
ORIGIN = 'http://127.0.0.1:5011'


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(oauth, 'ROOT', tmp_path / 'profile')
    db = ModelSourceStore(tmp_path / 'models.db')
    with use_model_source_store(db):
        yield db


@pytest.fixture
def web(store, tmp_path):
    from server.app import create_app
    from server.conversations import ConversationStore
    from server.settings import SettingsStore
    conversations = ConversationStore(tmp_path / 'chat.db')
    settings = SettingsStore(tmp_path / 'settings.db')
    try:
        app = create_app(model_source_store=store, conversation_store=conversations,
                         settings_store=settings, skill_root=str(tmp_path / 'skills'),
                         auth_config={'origins': (ORIGIN,), 'state_file': tmp_path / 'auth.db',
                                      'key_file': tmp_path / 'keys.json'})
        http = app.test_client()
        csrf = http.get('/api/auth/status', base_url=ORIGIN).json['csrf_token']
        yield http, dict(base_url=ORIGIN, headers={'Origin': ORIGIN, 'X-CSRF-Token': csrf})
    finally:
        conversations._engine.dispose()
        settings._engine.dispose()


def test_upgrade_v8_and_shared_updates(store):
    sid = store.create_source(SOURCE)['id']
    with sqlite3.connect(store.path) as db:
        db.execute('ALTER TABLE model_connections DROP COLUMN proxy_url')
        db.execute('ALTER TABLE model_connections DROP COLUMN proxy_mode')
        db.execute('PRAGMA user_version=8')
    db.close()
    db = ModelSourceStore(store.path)
    assert db.require('local')['proxy_mode'] == 'system'
    assert db.require('local')['api_key'] == SOURCE['api_key']
    db.add_models(sid, [dict(MODEL, id='second')])
    before = db.require('local')['reasoning_revision']
    db.update_source(sid, CUSTOM)
    db.update_source(sid, dict(name='Renamed', proxy_url=''))
    assert all(m['proxy_url'] == URL for m in ModelSourceStore(db.path).list())
    assert db.require('local')['reasoning_revision'] == before
    db.update_source(sid, dict(proxy_mode='direct'))
    assert all(m['proxy_url'] == '' and m['proxy_mode'] == 'direct' for m in db.list())
    with pytest.raises(ModelSourceError):
        db.update_source(sid, {'proxy_mode': 'custom'})
    assert db.require('local')['proxy_mode'] == 'direct'


@pytest.mark.parametrize('bad', ['', None, 1, 'ftp://host:80', 'http://:80', 'http://host:0',
                                  'http://host:65536', 'http://host:80/path', 'http://host?q=1',
                                  'http://host#x', 'http://a b', 'http://host\\a', 'http://[',
                                  'http://user:%0D%0A@host', URL + '/bad', 'socks5h://host'])
def test_bad_proxy_never_echoes(bad):
    with pytest.raises(ModelSourceError) as error:
        validate_proxy(dict(proxy_mode='custom', proxy_url=bad))
    assert SECRET not in str(error.value)


def test_protocols_and_error_privacy():
    for scheme in ('http', 'https', 'socks5', 'socks5h'):
        url = scheme + '://a:p%40ss@[::1]:3128'
        cfg = validate_proxy(dict(proxy_mode='custom', proxy_url=url + '/'))
        assert proxy_kwargs(cfg)['proxies']['https'] == url
        assert proxy_kwargs(cfg)['proxies']['http'] == url
    with pytest.raises(requests.exceptions.ProxyError) as error:
        with proxy_errors(CUSTOM):
            raise requests.exceptions.ProxyError(URL)
    assert SECRET not in str(error.value)
    assert proxy_kwargs({}) == {}


def test_standalone_credentials_do_not_open_project_db(monkeypatch, tmp_path):
    import model_sources
    monkeypatch.setattr(oauth, 'ROOT', tmp_path)
    monkeypatch.setattr(model_sources, '_default_store', None)
    with patch.object(model_sources, 'ModelSourceStore', side_effect=AssertionError('implicit DB open')):
        with pytest.raises(oauth.OAuthError, match='不匹配'):
            oauth.access_token('chatgpt:demo:test')


def test_background_and_media_routes(store):
    from server import approval, title_generation
    import media_files
    store.create_source(dict(SOURCE, **CUSTOM))
    cfg = store.require('local')
    with patch.object(requests, 'post') as send:
        response = send.return_value
        response.__enter__.return_value = response
        response.status_code = 200
        response.json.return_value = {'id': 'file-test', 'output_text': '{"decision":"allow"}'}
        response.iter_content.return_value = [b'{"output_text":"Local title"}']
        assert title_generation.request_title(cfg, 'text')[0] == 'Local title'
        assert approval.review_permission('local', tool_name='example')['decision'] == 'allow'
        assert media_files._upload('https://upstream.invalid/files', '', b'bytes', 'image/png',
                                   'demo.png', cfg=cfg)[0] == 'file-test'
        assert send.call_count == 3
        assert all(c.kwargs['proxies']['https'] == URL for c in send.call_args_list)


def test_api_and_model_list(web, store):
    http, opts = web
    path = '/api/model-sources'
    r = http.post(path, json=dict(SOURCE, **CUSTOM), **opts)
    assert r.status_code == 201, r.data
    sid = r.json['source']['id']
    assert r.json['source']['proxy_mode'] == 'custom'
    for response in (r, http.get(path, **opts), http.get('/api/models', **opts),
                     http.patch(f'{path}/{sid}', json={'proxy_mode': 'custom'}, **opts)):
        assert response.status_code in (200, 201)
        for private in (SECRET, 'proxy_url', 'key-canary'):
            assert private.encode() not in response.data
    with patch('server.api.requests.get') as get:
        get.return_value.status_code = 200
        get.return_value.json.return_value = {'data': [{'id': 'new-model'}]}
        for body in (dict(source_id=sid), dict(endpoint=SOURCE['endpoint'], **CUSTOM)):
            r = http.post(path + '/fetch-models', json=body, **opts)
            assert r.status_code == 200
            assert get.call_args.kwargs['proxies']['https'] == URL
        get.side_effect = requests.exceptions.ProxyError(URL)
        r = http.post(path + '/fetch-models', json=dict(source_id=sid), **opts)
        assert r.status_code == 502 and SECRET.encode() not in r.data
        r = http.post(path + '/fetch-models', json=dict(source_id=sid, proxy_mode='bad'), **opts)
        assert r.status_code == 400 and get.call_count == 3


def test_oauth_first_login_refresh_sync_and_logout(web, store):
    http, opts = web
    seen = []

    def remote(method, url, **kwargs):
        seen.append((url, kwargs['proxies']['https']))
        response = MagicMock(status_code=200)
        response.__enter__.return_value = response
        if url.endswith('/token'):
            body = dict(access_token='access', token_type='Bearer', refresh_token='rotate',
                        expires_in=3600, scope=oauth.SCOPES, id_token='fake-id')
        elif url.endswith('/models'):
            body = {'models': [dict(visibility='list', slug='one')]}
        elif url.endswith('openid-configuration'):
            body = dict(issuer=oauth.ISSUER, jwks_uri=oauth.ISSUER + '/keys',
                        revocation_endpoint=oauth.ISSUER + '/revoke')
        else:
            body = {}
        response.json.return_value = body
        return response

    def verify(*args, **kwargs):
        oauth._request(oauth._endpoint('jwks_uri'))
        return {'sub': 'user'}

    payload = dict(profile='demo', action='login')
    endpoint = '/api/model-sources/chatgpt'
    with patch.object(oauth, 'authorize', return_value=('issued', 'nonce', {'code': 'abc'})), \
            patch.object(oauth, 'verify_identity', side_effect=verify), \
            patch.object(oauth.requests, 'request', side_effect=remote):
        r = http.post(endpoint, json=dict(payload, **CUSTOM), **opts)
        assert r.status_code == 200, r.data
        assert [url.split('/')[-1] for url, _ in seen] == ['token', 'openid-configuration', 'keys', 'models']
        cfg = store.list()[0]
        assert cfg['proxy_url'] == URL
        path = oauth._profile('demo')
        assert SECRET not in path.read_text('utf-8')
        profile = oauth._load(path)
        profile['tokens']['expires'] = 1
        oauth._atomic(path, profile)
        assert oauth.access_token(cfg['provider'], cfg=cfg) == 'access'
        assert http.post(endpoint, json=payload, **opts).status_code == 200
        assert http.post(endpoint, json=dict(payload, action='sync'), **opts).status_code == 200
        assert http.post(endpoint, json=dict(payload, action='logout'), **opts).status_code == 200
        assert seen[-1][0].endswith('/revoke') and all(url == URL for _, url in seen)
    assert oauth._oauth_network.get() is None
    sid = cfg['source_id']
    assert store.update_source(sid, {'proxy_mode': 'direct'})['proxy_url'] == ''
    with pytest.raises(ModelSourceError):
        store.update_source(sid, dict(proxy_mode='system', endpoint='http://localhost'))


@contextmanager
def local_server(label, status=200):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get('Content-Length', 0)))
            self.send_response(status)
            self.end_headers()
            self.wfile.write(label.encode())

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}'
        finally:
            server.shutdown()
            worker.join(2)


def test_parallel_stream_routing_and_no_fallback(monkeypatch):
    with local_server('direct') as target, local_server('one') as one, local_server('two') as two:
        for key in ('http_proxy', 'https_proxy', 'all_proxy'):
            monkeypatch.setenv(key, two)
            monkeypatch.setenv(key.upper(), two)
        for key in ('NO_PROXY', 'no_proxy'):
            monkeypatch.setenv(key, '')
        configs = [dict(proxy_mode='direct'), dict(CUSTOM, proxy_url=one), dict(CUSTOM, proxy_url=two)]

        def read(i):
            with client._open_stream(target, cfg=configs[i % 3], headers={}, timeout=(2, 3),
                                     cancel_event=threading.Event() if i % 2 else None) as response:
                return response.text

        with ThreadPoolExecutor(6) as pool:
            assert list(pool.map(read, range(12))) == ['direct', 'one', 'two'] * 4
        monkeypatch.setenv('no_proxy', '*')
        assert read(1) == 'one'
        with local_server(SECRET, 407) as auth_proxy:
            configs[1]['proxy_url'] = auth_proxy
            with pytest.raises(client.ModelAPIError) as exc:
                read(1)
            assert SECRET not in str(exc.value)
        # 仅测试创建的临时代理退出；目标仍然可用，失败不能绕过代理。
        with pytest.raises(requests.exceptions.ProxyError):
            read(1)
        assert read(0) == 'direct'


@pytest.mark.parametrize('scheme, address_type', [('socks5', 1), ('socks5h', 3)])
def test_local_socks_transport(scheme, address_type):
    # 只握手并就地回复，不转发流量。SOCKS5h 应把域名交给代理，SOCKS5 发送 IPv4。
    from socketserver import StreamRequestHandler, TCPServer
    seen = []

    class SocksStub(StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(3)
            version, count = self.rfile.read(2)
            self.rfile.read(count)
            self.wfile.write(b'\x05\x00')
            version, command, _, kind = self.rfile.read(4)
            host = self.rfile.read(4 if kind == 1 else self.rfile.read(1)[0])
            port = int.from_bytes(self.rfile.read(2), 'big')
            seen.append((version, command, kind, host, port))
            self.wfile.write(b'\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x50')
            while self.rfile.readline(8192) not in (b'\r\n', b''):
                pass
            self.wfile.write(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok')

    with TCPServer(('127.0.0.1', 0), SocksStub) as proxy:
        proxy.timeout = 4
        thread = threading.Thread(target=proxy.handle_request, daemon=True)
        thread.start()
        cfg = dict(CUSTOM, proxy_url=f'{scheme}://127.0.0.1:{proxy.server_address[1]}')
        target = '127.0.0.1' if address_type == 1 else 'upstream.invalid'
        with client._open_stream('http://' + target, cfg=cfg, headers={}, timeout=(2, 3)) as response:
            assert response.text == 'ok'
        thread.join(4)
    assert seen == [(5, 1, address_type, b'\x7f\x00\x00\x01' if address_type == 1 else target.encode(), 80)]

@pytest.mark.skipif(os.getenv('NYALI_PROXY_UI') != '1', reason='opt-in: local Chromium required')
def test_proxy_ui_offline(store, web):
    """真实 HTML、脚本和主题，浏览器请求仅交给临时 Flask 测试客户端，不连接运行中服务。"""
    from playwright.sync_api import sync_playwright, expect
    from urllib.parse import urlsplit

    http, opts = web
    store.create_source(SOURCE)
    store.sync_chatgpt('demo', 'chatgpt:demo:test', [dict(MODEL, id='managed')])
    changes = []
    errors = []

    def serve(route):
        req = route.request
        path = urlsplit(req.url).path
        if not req.url.startswith(ORIGIN + '/'):
            return route.abort()
        if req.method == 'PATCH' and path.startswith('/api/model-sources/'):
            changes.append(req.post_data_json)
            response = http.patch(path, json=req.post_data_json, **opts)
        elif req.method == 'GET':
            response = http.get(path, base_url=ORIGIN)
        else:
            return route.abort()
        try:
            response.direct_passthrough = False
            route.fulfill(status=response.status_code, content_type=response.content_type, body=response.data)
        finally:
            response.close()

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page(service_workers='block', reduced_motion='reduce',
                                    viewport={'width': 1440, 'height': 940})
            page.set_default_timeout(5000)
            page.route('**/*', serve)
            page.on('pageerror', lambda e: errors.append(str(e)))
            page.goto(ORIGIN + '/')
            loc = page.locator
            loc('#settingsBtn').click()
            loc('[aria-label="编辑连接源 Demo"]').click()
            mode, url = loc('#sourceProxyMode'), loc('#sourceProxyUrl')
            mode.select_option('custom')
            url.fill(URL)
            loc('#sourceSubmit').click()
            expect(loc('#sourceFormStatus')).to_have_text('已保存连接源。')
            expect(url).to_have_value('')
            expect(mode).to_have_value('custom')
            assert changes[-1]['proxy_url'] == URL
            loc('[aria-label^="网络设置 ChatGPT"]').click()
            expect(loc('#sourceConnectionFields')).to_be_hidden()
            mode.select_option('direct')
            loc('#sourceSubmit').click()
            expect(loc('#sourceFormStatus')).to_have_text('已保存网络设置。')
            assert changes[-1] == {'proxy_mode': 'direct'}
            loc('#planLogin summary').click()
            loc('#planProxyMode').select_option('custom')
            loc('#planProxyUrl').fill(URL)
            loc('#planProfile').fill('another')
            expect(loc('#planProxyMode')).to_have_value('')
            expect(loc('#planProxyUrl')).to_have_value('')
            mode.select_option('custom')
            for theme in ('classic', 'dark', 'neo', 'prism'):
                loc('#settingsTabPersonalization').click()
                loc(f'input[name=theme][value={theme}]').locator('..').click()
                expect(loc('html')).to_have_attribute('data-theme', theme)
                loc('#settingsTabModels').click()
                for width in (390, 1440):
                    page.set_viewport_size({'width': width, 'height': 900})
                    for control in (mode, url, loc('#planProxyMode')):
                        expect(control).to_be_visible()
                        box = control.bounding_box()
                        assert box['width'] > 100 and 0 <= box['x'] <= width - box['width'] + 1, (theme, width, box)
            assert not errors, errors
        finally:
            browser.close()
