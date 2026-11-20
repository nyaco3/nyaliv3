"""个性化设置：临时 SQLite、真实认证边界及并发写入。"""
from concurrent.futures import ThreadPoolExecutor
from html import unescape
import json
import re
import threading

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from flask import Flask
import pytest
from sqlalchemy import text

from server import web
from server.api import bp
from server.auth import AuthConfig
from server.auth.credentials import KeyStore, normalize_jwk, p256_id
from server.auth.http import install_auth
from server.auth.util import b64, unb64
from server.settings import SettingsStore

ORIGIN = 'https://personalization.test'
URL = '/api/settings/personalization'
DEFAULTS = {'theme': 'classic', 'font_size': 'medium', 'line_width': 'medium',
            'density': 'medium', 'detail': 'standard', 'thinking_labels': ['正在思考中……'],
            'brand_name': 'Nyaliv3', 'brand_subtitle': '你的 Agent 工作台', 'data_dir': '.nyaliv3'}
NATIVE = {'X-Nyaliv3-Client': 'native'}


@pytest.fixture
def store(tmp_path):
    result = SettingsStore(tmp_path / 'settings.sqlite3')
    yield result
    result._engine.dispose()


@pytest.fixture
def api_client(store, tmp_path):
    private = ec.generate_private_key(ec.SECP256R1())
    numbers = private.public_key().public_numbers()
    jwk = normalize_jwk({'kty': 'EC', 'crv': 'P-256',
                         'x': b64(numbers.x.to_bytes(32, 'big')),
                         'y': b64(numbers.y.to_bytes(32, 'big'))})
    credential = {'id': p256_id(jwk), 'name': 'test', 'type': 'p256',
                  'public_key': jwk, 'created_at': 1700000000}
    key_file = tmp_path / 'keys.json'
    keys = KeyStore(key_file)
    before = keys.read(allow_missing=True)
    keys.mutate(before.revision, lambda entries: KeyStore.add(entries, credential),
                allow_missing=True)
    app = Flask(__name__)
    app.config.update(TESTING=True, SETTINGS_STORE=store)
    app.register_blueprint(bp, url_prefix='/api')
    install_auth(app, AuthConfig(mode='authenticated', origins=(ORIGIN,),
                                key_file=key_file, state_file=tmp_path / 'auth.sqlite3'))
    client = app.test_client(use_cookies=False)
    def request(method, path, *, token=None, headers=None, **kwargs):
        merged = dict(NATIVE)
        if token:
            merged['Authorization'] = 'Bearer ' + token
        merged.update(headers or {})
        return client.open(path, method=method, base_url=ORIGIN, headers=merged, **kwargs)
    challenge = request('POST', '/api/auth/challenge', json={
        'purpose': 'login', 'type': 'p256', 'credential_id': credential['id']})
    assert challenge.status_code == 200
    payload = challenge.get_json()
    der = private.sign(unb64(payload['payload']), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    signed = b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))
    login = request('POST', '/api/auth/verify', json={
        'challenge_id': payload['id'], 'credential_id': credential['id'], 'signature': signed})
    assert login.status_code == 200
    return app, request, login.get_json()['token']


def test_template_uses_escaped_backend_defaults(monkeypatch):
    defaults = {**DEFAULTS, 'brand_name': '<猫 & 狗>', 'brand_subtitle': '"副标题"',
                'thinking_labels': ['</textarea><script>']}
    monkeypatch.setattr(web, 'DEFAULT_PERSONALIZATION', defaults)
    app = Flask(__name__)
    app.register_blueprint(web.bp)
    response = app.test_client().get('/')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    match = re.search(r'<form id="personalizationForm" data-defaults="([^"]+)"', html)
    assert match and json.loads(unescape(match.group(1))) == defaults
    assert '<span class="brand-name-text">&lt;猫 &amp; 狗&gt;</span>' in html
    assert '</textarea><script>' not in html


def test_defaults_corruption_and_unrelated_settings(store):
    store.set('permission', 'mode', 'allow_all')
    assert store.get_personalization() == DEFAULTS
    store.set('personalization', 'theme', 'dark')
    store.set('personalization', 'font_size', ['large'])
    store.set('personalization', 'line_width', 'invalid')
    store.set('personalization', 'thinking_labels', [])
    store.set('personalization', 'brand_name', ['bad'])
    store.set('personalization', 'brand_subtitle', 'first\nsecond')
    store.set('personalization', 'ignored', 'value')
    with store._engine.begin() as conn:
        conn.execute(text("UPDATE app_settings SET value = '{' WHERE namespace = 'personalization' AND key = 'theme'"))
    assert store.get_personalization() == DEFAULTS
    assert store.patch_personalization({'density': 'compact'}) == {**DEFAULTS, 'density': 'compact'}
    assert store.get_permission()['mode'] == 'allow_all'


def test_legacy_database_keeps_existing_settings_and_defaults_missing_brand(tmp_path):
    path = tmp_path / 'legacy.sqlite3'
    legacy = SettingsStore(path)
    legacy.set('personalization', 'theme', 'dark')
    legacy.set('personalization', 'thinking_labels', ['原来的文案'])
    legacy._engine.dispose()

    reopened = SettingsStore(path)
    try:
        expected = {**DEFAULTS, 'theme': 'dark', 'thinking_labels': ['原来的文案']}
        assert reopened.get_personalization() == expected
        assert reopened.get('personalization', 'brand_name') is None
        assert reopened.patch_personalization({'brand_subtitle': ''}) == {
            **expected, 'brand_subtitle': ''}
        assert reopened.get('personalization', 'brand_name') is None
        assert reopened.get_personalization() == {**expected, 'brand_subtitle': ''}
    finally:
        reopened._engine.dispose()


def test_api_auth_patch_and_origin(api_client):
    app, request, token = api_client
    assert request('GET', URL).status_code == 401
    assert request('PATCH', URL, json={'theme': 'dark'}).status_code == 401
    assert request('PATCH', URL, json={'brand_name': '未授权'}).status_code == 401
    response = request('GET', URL, token=token)
    assert response.status_code == 200 and response.get_json() == DEFAULTS
    response = request('PATCH', URL, token=token, json={'theme': 'dark', 'detail': 'concise'})
    assert response.status_code == 200
    assert response.get_json() == {**DEFAULTS, 'theme': 'dark', 'detail': 'concise'}
    assert request('PATCH', URL, token=token, json={}).get_json() == response.get_json()
    cross = app.test_client().patch(URL, base_url=ORIGIN, headers={'Origin': 'https://evil.test'},
                                    json={'brand_subtitle': '跨域修改'})
    assert cross.status_code == 403
    assert 'Access-Control-Allow-Origin' not in cross.headers
    assert request('GET', URL, token=token).get_json() == response.get_json()


@pytest.mark.parametrize('payload', [None, [], 'dark', {'unknown': 'dark'},
    {'theme': None}, {'theme': ['dark']}, {'theme': 'Dark'}, {'detail': 'medium'},
    {'thinking_labels': []}, {'thinking_labels': '等待'}, {'thinking_labels': ['a\nb']},
    {'thinking_labels': ['x' * 161]}, {'thinking_labels': [' ']}, {'thinking_labels': ['a'] * 65},
    {'theme': 'dark', 'density': 'wrong'}, {'personalization': {'theme': 'dark'}},
    {'brand_name': ' 新名称 ', 'brand_subtitle': '非法\n副标题'},
    {'brand_name': ' 新名称 ', 'theme': 'wrong'}])
def test_reject_invalid_atomically(api_client, payload):
    _, request, token = api_client
    response = request('PATCH', URL, token=token, json=payload)
    assert response.status_code == 400
    assert request('GET', URL, token=token).get_json() == DEFAULTS


@pytest.mark.parametrize('field,values', [
    ('theme', ('classic', 'dark', 'neo', 'prism', 'system')),
    ('font_size', ('small', 'medium', 'large')),
    ('line_width', ('narrow', 'medium', 'wide')),
    ('density', ('compact', 'medium', 'spacious')),
    ('detail', ('concise', 'standard', 'detailed')),
    ('thinking_labels', (['思考中……'], ['查一下……', '<自定义>'])),
    ('brand_name', ('猫', '🐱' * 32, 'e\u0301' * 16, '<b>名称</b>')),
    ('brand_subtitle', ('', ' ', '  副标题  ', '🐱' * 80, '<script>原样文本</script>')),
    ('data_dir', ('.agent-data', '.a', '.A_b-c.d', '.' + 'x' * 63)),
])
def test_all_allowed_values(api_client, field, values):
    _, request, token = api_client
    for value in values:
        result = request('PATCH', URL, token=token, json={field: value})
        assert result.status_code == 200
        assert result.get_json()[field] == value
        assert request('GET', URL, token=token).get_json()[field] == value


def test_brand_name_is_trimmed_before_length_check_and_storage(api_client):
    app, request, token = api_client
    name = '🐱' * 32
    response = request('PATCH', URL, token=token,
                       json={'brand_name': '\u3000' + name + '\t', 'brand_subtitle': '  保留空格  '})
    assert response.status_code == 200
    expected = {**DEFAULTS, 'brand_name': name, 'brand_subtitle': '  保留空格  '}
    assert response.get_json() == expected
    store = app.config['SETTINGS_STORE']
    assert store.get('personalization', 'brand_name') == name
    assert request('GET', URL, token=token).get_json() == expected

    # 读取未归一化的历史 KV 时，返回同样的规范化结果。
    store.set('personalization', 'brand_name', '  旧名称  ')
    assert request('GET', URL, token=token).get_json()['brand_name'] == '旧名称'


@pytest.mark.parametrize('field', ['brand_name', 'brand_subtitle'])
@pytest.mark.parametrize('value', [None, 1, [], 'a\nb', 'a\rb', 'a\v b', 'a\f b',
                                   'a\x1cb', 'a\x85b', 'a\u2028b', 'a\u2029b', '\ud800'])
def test_brand_rejects_non_strings_newlines_and_invalid_unicode_atomically(api_client, field, value):
    _, request, token = api_client
    baseline = {**DEFAULTS, 'theme': 'system', 'brand_name': '已保存', 'brand_subtitle': '旧副标题'}
    assert request('PATCH', URL, token=token,
                   json={'theme': 'system', 'brand_name': '已保存', 'brand_subtitle': '旧副标题'}).get_json() == baseline
    response = request('PATCH', URL, token=token, json={'theme': 'dark', field: value})
    assert response.status_code == 400
    assert response.get_json() == {'error': f'字段 "{field}" 的值无效'}
    assert request('GET', URL, token=token).get_json() == baseline


@pytest.mark.parametrize('field,value', [
    ('brand_name', ''), ('brand_name', ' \u3000\t'), ('brand_name', '猫' * 33),
    ('brand_name', '🐱' * 33), ('brand_name', 'e\u0301' * 17),
    ('brand_subtitle', '猫' * 81), ('brand_subtitle', '🐱' * 81), ('brand_subtitle', ' ' * 81),
])
def test_brand_length_rejected_atomically(api_client, field, value):
    _, request, token = api_client
    response = request('PATCH', URL, token=token, json={'theme': 'dark', field: value})
    assert response.status_code == 400
    assert request('GET', URL, token=token).get_json() == DEFAULTS


@pytest.mark.parametrize('field,value', [
    ('brand_name', None), ('brand_name', ''), ('brand_name', '🐱' * 33),
    ('brand_name', '含\u2028换行'), ('brand_subtitle', []),
    ('brand_subtitle', '猫' * 81), ('brand_subtitle', '含\n换行'),
])
def test_invalid_stored_brand_values_fall_back_per_field(store, field, value):
    custom = {**DEFAULTS, 'theme': 'dark', 'brand_name': '已保存', 'brand_subtitle': '已保存副标题'}
    store.patch_personalization({'theme': 'dark', 'brand_name': '已保存', 'brand_subtitle': '已保存副标题'})
    store.set('personalization', field, value)
    assert store.get_personalization() == {**custom, field: DEFAULTS[field]}


def test_route_same_origin_protection_without_auth_boundary(store):
    # 单独验证路由层的旧同源写保护；真实认证边界也在上方测试。
    app = Flask(__name__)
    app.config.update(TESTING=True, SETTINGS_STORE=store)
    app.register_blueprint(bp, url_prefix='/api')
    client = app.test_client()
    denied = client.patch(URL, base_url='http://localhost',
                          headers={'Origin': 'http://evil.test'}, json={'theme': 'dark'})
    assert denied.status_code == 403
    assert store.get_personalization() == DEFAULTS
    allowed = client.patch(URL, base_url='http://localhost',
                           headers={'Origin': 'http://localhost'}, json={'theme': 'dark'})
    assert allowed.status_code == 200


def test_concurrent_independent_stores_and_last_commit(tmp_path):
    path = tmp_path / 'shared.sqlite3'
    first, second = SettingsStore(path), SettingsStore(path)
    try:
        for _ in range(20):
            barrier = threading.Barrier(2)
            def update(store, changes):
                barrier.wait(timeout=5)
                return store.patch_personalization(changes)
            with ThreadPoolExecutor(max_workers=2) as pool:
                a = pool.submit(update, first, {'theme': 'dark', 'font_size': 'large', 'brand_name': ' 并发名称 '})
                b = pool.submit(update, second, {'density': 'compact', 'detail': 'concise', 'brand_subtitle': '并发副标题'})
                a.result(timeout=10)
                b.result(timeout=10)
            assert first.get_personalization() == {**DEFAULTS, 'theme': 'dark',
                'font_size': 'large', 'density': 'compact', 'detail': 'concise',
                'brand_name': '并发名称', 'brand_subtitle': '并发副标题'}
        first.patch_personalization({'theme': 'classic'})
        second.patch_personalization({'theme': 'system'})
        assert first.get_personalization()['theme'] == 'system'
    finally:
        first._engine.dispose()
        second._engine.dispose()


@pytest.mark.parametrize('value', ['', '.', '..', 'plain', '.a/b', '.a\\b', '../x', '.git', '.GIT',
                                    '.hg', '.svn', '.bad.', '. space', '.' + 'x' * 64, None, 1, ['.a']])
def test_data_dir_rejects_invalid_names_atomically(api_client, value):
    _, request, token = api_client
    response = request('PATCH', URL, token=token, json={'theme': 'dark', 'data_dir': value})
    assert response.status_code == 400
    assert request('GET', URL, token=token).get_json() == DEFAULTS


def test_invalid_stored_data_dir_falls_back_to_default(store):
    store.set('personalization', 'data_dir', '../escape')
    assert store.get_personalization()['data_dir'] == '.nyaliv3'


def test_process_default_app_applies_data_dir_immediately(store, monkeypatch, tmp_path):
    import base64
    import data_dir
    from artifacts import _load_artifact, store_image_artifact

    monkeypatch.setattr(data_dir, '_current', data_dir.DEFAULT_DATA_DIR)
    app = Flask(__name__)
    app.config.update(TESTING=True, SETTINGS_STORE=store, BIND_PROCESS_DEFAULTS=True)
    app.register_blueprint(bp, url_prefix='/api')
    client = app.test_client()
    patch = lambda value: client.patch(URL, base_url='http://localhost',
                                       headers={'Origin': 'http://localhost'}, json={'data_dir': value})
    assert patch('.agent-data').status_code == 200
    assert data_dir.data_dir_name() == '.agent-data'
    payload = base64.b64encode(b'\x89PNG\r\n\x1a\n' + b'0' * 16).decode()
    artifact = store_image_artifact('data:image/png;base64,' + payload, cwd=str(tmp_path))
    assert '.agent-data' in artifact['path'] and (tmp_path / '.agent-data' / 'pics').is_dir()
    # 目录名改回后，旧目录下已落库的图片引用仍可回放。
    assert patch('.nyaliv3').status_code == 200
    assert data_dir.data_dir_name() == '.nyaliv3'
    assert _load_artifact(artifact)[0].parent.parent.name == '.agent-data'
    assert not (tmp_path / '.nyaliv3').exists()


def test_skill_catalog_default_root_follows_data_dir(monkeypatch, tmp_path):
    from pathlib import Path

    import data_dir
    from server.skills import SkillCatalog

    monkeypatch.setattr(data_dir, '_current', '.agent-data')
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    assert SkillCatalog().root == (tmp_path / '.agent-data' / 'skills').resolve()
    assert SkillCatalog(tmp_path / 'explicit').root == (tmp_path / 'explicit').resolve()
