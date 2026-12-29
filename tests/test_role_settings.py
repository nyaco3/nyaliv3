"""Role settings through the authenticated API with temporary stores only."""
import sqlite3
from contextlib import closing
from unittest.mock import Mock

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from flask import Flask

from model_sources import ModelSourceStore, use_model_source_store
from server.api import bp
from server.auth import AuthConfig
from server.auth.credentials import KeyStore, normalize_jwk, p256_id
from server.auth.http import install_auth
from server.auth.util import b64, unb64
from server.conversations import ConversationStore
from server.registry import default_registry
from server.settings import SettingsStore

ORIGIN = 'https://roles.test'
URL = '/api/settings/roles'
CUSTOM_DEFAULTS = {
    'scenario_designer', 'backend_designer', 'minecraft_player',
}
RETIRED_ROLES = {'turtle_soup', 'mellowary', 'luminousora', 'fallacy_analyst'}
REMOVED_TOOLS = {
    'draw_turtle_soup', 'reveal_turtle_soup', 'fallacy_knowledge',
    'append_diary_event', 'set_diary_mood', 'view_diary', 'lunar_calendar',
    'luminousora.append_memory', 'luminousora.create_memory',
    'luminousora.list_memories', 'luminousora.read_memory',
    'luminousora.search_memories', 'origin_story', 'wearing_recommendation',
}


@pytest.fixture
def env(tmp_path, request):
    root = tmp_path / 'assets' if getattr(request, 'param', False) else None
    settings = SettingsStore(tmp_path / 'settings.sqlite3', asset_root=root)
    conversations = ConversationStore(tmp_path / 'conversations.sqlite3')
    models = ModelSourceStore(tmp_path / 'models.sqlite3')
    models.create({'id': 'offline', 'api_model': 'offline', 'display_name': '离线模型',
                   'endpoint': 'https://offline.invalid/v1', 'api_type': 'completion',
                   'api_key': '', 'context': 4096})
    registry = default_registry(settings)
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
    app.config.update(TESTING=True, PROMPT_REGISTRY=registry,
                      SETTINGS_STORE=settings, CONVERSATION_STORE=conversations,
                      MODEL_ALLOWLIST=['offline'], MODEL_SOURCE_STORE=models)
    app.register_blueprint(bp, url_prefix='/api')
    install_auth(app, AuthConfig(mode='authenticated', origins=(ORIGIN,),
                                key_file=key_file, state_file=tmp_path / 'auth.sqlite3'))
    client = app.test_client(use_cookies=False)

    def request(method, path, *, token=None, headers=None, **kwargs):
        merged = {'X-Nyaliv3-Client': 'native'}
        if token:
            merged['Authorization'] = 'Bearer ' + token
        merged.update(headers or {})
        with use_model_source_store(models):
            return client.open(path, method=method, base_url=ORIGIN, headers=merged, **kwargs)

    challenge = request('POST', '/api/auth/challenge', json={
        'purpose': 'login', 'type': 'p256', 'credential_id': credential['id']})
    assert challenge.status_code == 200
    payload = challenge.get_json()
    der = private.sign(unb64(payload['payload']), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    login = request('POST', '/api/auth/verify', json={
        'challenge_id': payload['id'], 'credential_id': credential['id'],
        'signature': b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))})
    assert login.status_code == 200
    token = login.get_json()['token']
    yield app, request, token, settings, conversations
    settings._engine.dispose()
    conversations._engine.dispose()


def roles(request, token):
    response = request('GET', URL, token=token)
    assert response.status_code == 200
    return {role['key']: role for role in response.get_json()['roles']}


def catalog(request, token):
    response = request('GET', '/api/roles', token=token)
    assert response.status_code == 200
    return response.get_json()['roles']


def test_default_roles_and_tool_catalog(env):
    _, request, token, _, _ = env
    entries = roles(request, token)
    assert set(entries) == CUSTOM_DEFAULTS | {'test', 'nyaliv3_code'}
    assert {key for key, value in entries.items() if value['builtin']} == {'test', 'nyaliv3_code'}
    assert set(catalog(request, token)) == set(entries)
    tools = request('GET', URL, token=token).get_json()['tools']
    assert REMOVED_TOOLS.isdisjoint(tool['id'] for tool in tools)


def test_retired_overrides_do_not_reactivate_roles(env):
    app, request, token, settings, _ = env
    settings.set('roles', 'overrides', {
        key: {'display_name': 'Old override', 'tools': ['read_file']}
        for key in RETIRED_ROLES
    })
    assert RETIRED_ROLES.isdisjoint(roles(request, token))
    assert RETIRED_ROLES.isdisjoint(catalog(request, token))
    reloaded = default_registry(settings)
    for key in RETIRED_ROLES:
        assert not app.config['PROMPT_REGISTRY'].contains(key)
        assert not reloaded.contains(key)
        assert request('POST', '/api/conversations', token=token,
                       json={'role': key, 'model': 'offline'}).status_code == 403


def test_saved_custom_role_with_removed_tool_remains_usable(env):
    _, request, token, settings, _ = env
    key = 'custom_legacy'
    settings.set('roles', 'overrides', {
        key: {'display_name': 'Legacy custom', 'tools': ['draw_turtle_soup', 'read_file']},
    })
    assert roles(request, token)[key]['display_name'] == 'Legacy custom'
    assert 'read_file' in catalog(request, token)[key]['tools']
    assert 'draw_turtle_soup' not in catalog(request, token)[key]['tools']
    assert [tool.name for tool in default_registry(settings).get(key).tools] == ['read_file']
    assert request('PUT', f'{URL}/{key}', token=token,
                   json={'display_name': 'Still usable'}).status_code == 200
    assert request('POST', '/api/conversations', token=token,
                   json={'role': key, 'model': 'offline'}).status_code == 200


@pytest.mark.parametrize('tool_id', sorted(REMOVED_TOOLS))
def test_removed_tool_cannot_be_newly_selected(env, tool_id):
    _, request, token, _, _ = env
    assert request('POST', URL, token=token, json={
        'display_name': 'Invalid', 'tools': [tool_id]}).status_code == 400
    before = roles(request, token)['scenario_designer']
    assert request('PUT', f'{URL}/scenario_designer', token=token, json={
        'tools': ['read_file', tool_id]}).status_code == 400
    assert roles(request, token)['scenario_designer'] == before


def test_create_edit_and_persist_allowed_tools_and_flags(env):
    _, request, token, settings, _ = env
    response = request('POST', URL, token=token, json={
        'display_name': 'Offline role', 'self_identity': 'Initial identity',
        'tools': ['read_file', 'simple_question'],
        'flags': {'needs_cwd': False, 'enable_browser': False}})
    assert response.status_code == 201
    key = response.get_json()['key']
    response = request('PUT', f'{URL}/{key}', token=token, json={
        'display_name': 'Edited role', 'behavior': 'Be concise',
        'tools': ['glob'], 'flags': {'enable_visualization': True}})
    assert response.status_code == 200
    entry = roles(request, token)[key]
    assert entry['display_name'] == 'Edited role'
    assert entry['self_identity'] == 'Initial identity'
    assert entry['behavior'] == 'Be concise'
    assert entry['tools'] == ['glob']
    assert entry['flags']['needs_cwd'] is False
    assert entry['flags']['enable_visualization'] is True
    reloaded = default_registry(settings)
    persisted = {role['key']: role for role in reloaded.role_settings()['roles']}[key]
    assert persisted == entry
    assert [tool.name for tool in reloaded.get(key).tools] == ['glob']
    assert catalog(request, token)[key]['name'] == 'Edited role'


def test_unavailable_tool_is_rejected_without_changing_role(env):
    _, request, token, _, _ = env
    assert request('POST', URL, token=token, json={
        'display_name': 'Invalid', 'tools': ['not_an_available_tool']}).status_code == 400
    created = request('POST', URL, token=token, json={
        'display_name': 'Valid', 'tools': ['read_file']})
    key = created.get_json()['key']
    before = roles(request, token)[key]
    assert request('PUT', f'{URL}/{key}', token=token, json={
        'tools': ['read_file', 'not_an_available_tool']}).status_code == 400
    assert roles(request, token)[key] == before


def test_builtin_override_and_reset(env):
    _, request, token, settings, _ = env
    before = roles(request, token)['test']
    assert request('PUT', f'{URL}/test', token=token, json={
        'display_name': 'Overridden', 'tools': ['read_file'],
        'flags': {'needs_cwd': False}}).status_code == 200
    changed = roles(request, token)['test']
    assert changed['overridden'] is True
    assert changed['display_name'] == 'Overridden'
    assert changed['tools'] == ['read_file']
    assert changed['flags']['needs_cwd'] is False
    assert default_registry(settings).get('test').display_name == 'Overridden'
    assert request('DELETE', f'{URL}/test', token=token).status_code == 400
    assert request('POST', f'{URL}/test/reset', token=token).status_code == 200
    assert roles(request, token)['test'] == before
    assert default_registry(settings).get('test').display_name == before['display_name']


@pytest.mark.parametrize('migrated', [True, False], ids=['migrated', 'new'])
def test_archive_restore_hides_selection_but_preserves_history(env, migrated):
    app, request, token, settings, conversations = env
    if migrated:
        key = 'scenario_designer'
        assert request('PUT', f'{URL}/{key}', token=token,
                       json={'display_name': 'Edited preset'}).status_code == 200
    else:
        response = request('POST', URL, token=token, json={
            'display_name': 'New role', 'tools': ['read_file']})
        assert response.status_code == 201
        key = response.get_json()['key']
    original = roles(request, token)[key]
    old = conversations.create(key, 'offline', 'high', True, title='Old session')
    conversations.save_messages(old['id'], [{'role': 'user', 'content': 'Remember this'}])
    assert request('DELETE', f'{URL}/{key}', token=token).status_code == 200
    assert roles(request, token)[key]['archived'] is True
    assert key not in catalog(request, token)
    registry = app.config['PROMPT_REGISTRY']
    assert not registry.contains(key)
    assert registry.get(key).display_name == original['display_name']
    assert default_registry(settings).get(key).display_name == original['display_name']
    denied = request('POST', '/api/conversations', token=token,
                     json={'role': key, 'model': 'offline'})
    assert denied.status_code == 400
    history = request('GET', f"/api/conversations/{old['id']}", token=token)
    assert history.status_code == 200
    saved = history.get_json()['conversation']
    assert saved['role'] == key
    assert saved['messages'][0]['content'] == 'Remember this'
    assert request('POST', f'{URL}/{key}/restore', token=token).status_code == 200
    assert roles(request, token)[key] == original
    assert key in catalog(request, token)
    assert registry.contains(key)


def test_conversation_reasoning_deadline_roundtrip(env):
    _, request, token, _, store = env
    url = '/api/conversations'
    created = request('POST', url, token=token, json={
        'role': 'test', 'model': 'offline', 'effort': 'persistent',
        'reasoning_deadline': '  任意 时限  ', 'service_tier': 'priority',
    }).get_json()['conversation']
    assert created['effort'] == 'persistent'
    assert created['reasoning_deadline'] == '任意 时限'
    cid = created['id']
    path = f'{url}/{cid}'
    assert request('GET', url, token=token).get_json()['conversations'][0]['reasoning_deadline'] == '任意 时限'
    updated = request('PATCH', path, token=token, json={'effort': 'ultra'}).get_json()['conversation']
    assert updated['effort'] == 'max'
    assert updated['reasoning_deadline'] == '任意 时限'
    value = '时' * 64
    assert request('PATCH', path, token=token, json={'reasoning_deadline': f' {value} '}).status_code == 200
    assert store.get_sampling(cid)['reasoning_deadline'] == value
    assert store.get_sampling(cid)['service_tier'] == 'priority'
    assert store.get_history_head(cid)['reasoning_deadline'] == value
    store.save_messages(cid, [{'role': 'user', 'content': 'test'}])
    for suffix in ('', '/history'):
        assert request('GET', path + suffix, token=token).get_json()['conversation']['reasoning_deadline'] == value
    branch = request('POST', path + '/branch', token=token, json={'message_index': 0})
    assert branch.status_code == 201
    assert branch.get_json()['conversation']['reasoning_deadline'] == value


def test_conversation_reasoning_deadline_defaults_and_validation(env):
    _, request, token, _, store = env
    url = '/api/conversations'
    body = {'role': 'test', 'model': 'offline'}
    created = request('POST', url, token=token, json=body).get_json()['conversation']
    assert created['reasoning_deadline'] == '24h'
    cid = created['id']
    path = f'{url}/{cid}'
    for reset in (None, '', '  \t'):
        store.update(cid, reasoning_deadline='3h')
        response = request('PATCH', path, token=token, json={'reasoning_deadline': reset})
        assert response.get_json()['conversation']['reasoning_deadline'] == '24h'
    for invalid in (False, 0, [], 'x' * 65):
        data = {'reasoning_deadline': invalid}
        assert request('POST', url, token=token, json={**body, **data}).status_code == 400
        assert request('PATCH', path, token=token, json=data).status_code == 400
    assert store.get_sampling(cid)['reasoning_deadline'] == '24h'


def test_saved_chat_reasoning_deadline_only_applies_to_accepted_turn(env, monkeypatch):
    app, request, token, _, store = env
    cid = store.create('test', 'offline', 'high', True)['id']
    saved = store.save_messages(cid, [{'role': 'assistant', 'content': 'test'}])
    runtime = Mock()
    app.config.update(RUN_MANAGER=runtime, SKILL_CATALOG=None, MAX_ROUNDS=None)
    monkeypatch.setattr('server.api._chat_events', lambda **kwargs: ())
    body = {'conversation_id': cid, 'model': 'offline', 'operation': 'regenerate', 'message_index': 0,
            'expected_history_revision': saved['history_revision'], 'client_turn_id': 'turn',
            'reasoning_deadline': '  3h  '}
    runtime.submit.return_value = (None, 'busy')
    assert request('POST', '/api/chat', token=token, json=body).status_code == 409
    assert store.get_sampling(cid)['reasoning_deadline'] == '24h'
    run = Mock(id='run', first_seq=0)
    runtime.submit.return_value = (run, None)
    runtime.subscribe.return_value = ()
    assert request('POST', '/api/chat', token=token, json=body).status_code == 200
    assert runtime.submit.call_args.kwargs['admit']() is None
    events = runtime.submit.call_args.args[1]
    assert list(events(run)) == []
    assert store.get_sampling(cid)['reasoning_deadline'] == '3h'


def test_legacy_conversation_reasoning_deadline_and_ultra(tmp_path):
    path = tmp_path / 'legacy.sqlite3'
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript("""
            CREATE TABLE conversations (id TEXT PRIMARY KEY, title TEXT, role TEXT, model TEXT,
                effort VARCHAR(8), thinking BOOLEAN, created_at FLOAT, updated_at FLOAT);
            INSERT INTO conversations VALUES ('old', 'Legacy', 'test', 'offline', 'ultra', 1, 1, 1);
        """)
    for expected in ('24h', '3h'):
        store = ConversationStore(path)
        try:
            assert store.get('old')['effort'] == 'max'
            assert store.get_sampling('old')['reasoning_deadline'] == expected
            store.update('old', reasoning_deadline='3h')
        finally:
            store._engine.dispose()


def test_role_settings_auth_and_cross_origin_writes(env):
    app, request, token, _, _ = env
    assert request('GET', URL).status_code == 401
    assert request('GET', '/api/roles').status_code == 401
    assert request('POST', URL, json={'display_name': 'No auth'}).status_code == 401
    assert request('PUT', f'{URL}/test', json={'display_name': 'No auth'}).status_code == 401
    before = roles(request, token)
    browser = app.test_client()
    for method, path, body in [
        ('POST', URL, {'display_name': 'Cross origin'}),
        ('PUT', f'{URL}/test', {'display_name': 'Cross origin'}),
        ('DELETE', f'{URL}/scenario_designer', None),
        ('POST', f'{URL}/scenario_designer/restore', None),
        ('POST', f'{URL}/test/reset', None),
    ]:
        response = browser.open(path, method=method, base_url=ORIGIN,
                                headers={'Origin': 'https://evil.test',
                                         'Authorization': 'Bearer ' + token}, json=body)
        assert response.status_code == 403
        assert 'Access-Control-Allow-Origin' not in response.headers
    assert roles(request, token) == before


@pytest.mark.parametrize('env', [False, True], indirect=True)
def test_card_http_roundtrip(env):
    app, call, token, settings, _ = env
    prefix = '/api/settings/role-cards/'
    enabled = settings.asset_root is not None
    assert call('GET', URL, token=token).get_json().get('cards_enabled', False) is enabled
    key = call('POST', URL, token=token, json={'display_name': 'A', 'behavior': '测试'}).get_json()['key']
    export = f'{URL}/{key}/export'
    assert call('GET', export).status_code == 401
    response = call('GET', export, token=token)
    before = roles(call, token)
    for action in ('preview', 'import'):
        path = prefix + action
        assert call('POST', path, json={}).status_code == 401
        assert call('POST', path, token=token, json={'card': '!'}).status_code == (400 if enabled else 404)
    if not enabled:
        assert response.status_code == 404
        return
    assert response.status_code == 200
    payload = response.get_json()
    for action in ('preview', 'import'):
        assert app.test_client().post(prefix + action, base_url=ORIGIN, json=payload,
            headers={'Origin': 'https://evil.test', 'Authorization': 'Bearer ' + token}).status_code == 403
    assert call('POST', prefix + 'import', token=token, json={'card': 'A' * 1500000}).status_code == 413
    preview = call('POST', prefix + 'preview', token=token, json=payload)
    assert preview.get_json()['role']['behavior'] == '测试'
    assert roles(call, token) == before
    result = call('POST', prefix + 'import', token=token, json=payload)
    assert result.status_code == 201
    new_key = result.get_json()['key']
    assert new_key not in before and roles(call, token)[new_key]['behavior'] == '测试'
