"""兼容组、连接版本与来源快照回归；所有数据库均在 tmp_path 内。

python -m pytest -q tests/test_reasoning_state.py
不启动服务，不访问真实模型，不初始化默认模型数据库。
"""
from __future__ import annotations

from copy import deepcopy
import json
import sqlite3
from uuid import UUID

import pytest

from model_sources import (
    ModelSourceError,
    ModelSourceStore,
    use_model_source_store,
)
from reasoning_state import compatible, origin_for


def model(model_id='claude', **patch):
    return {
        'id': model_id,
        'api_model': model_id,
        'display_name': model_id,
        'context': 8192,
        **patch,
    }


def source(**patch):
    return {
        'name': '代理',
        'endpoint': 'https://proxy.example/v1',
        'api_type': 'responses',
        'api_key': 'test-secret-not-for-snapshot',
        'models': [model()],
        **patch,
    }


@pytest.fixture
def store(tmp_path):
    return ModelSourceStore(tmp_path / 'models.db')


def assert_uuid(value):
    assert isinstance(value, str) and value
    parsed = UUID(value)
    assert parsed.version == 4
    assert parsed.variant == 'specified in RFC 4122'


def test_crud_public_internal_and_connection_reuse(store):
    created = store.create_source(source(models=[model(
        reasoning_compatibility_group='  推理兼容组  ',
    )]))
    source_id = created['id']
    revision = created['reasoning_revision']
    assert_uuid(revision)
    cfg = store.require('claude')
    assert cfg['source_id'] == source_id
    assert cfg['reasoning_revision'] == revision
    assert cfg['reasoning_compatibility_group'] == '推理兼容组'
    for item in (store.get('claude', public=True), store.list(public=True)[0],
                 store.public_source(created)['models'][0],
                 store.list_sources(public=True)[0]['models'][0]):
        assert item['reasoning_compatibility_group'] == '推理兼容组'
        assert 'api_key' not in item
        assert 'reasoning_revision' not in item
    assert 'reasoning_revision' not in store.list_sources(public=True)[0]
    added = store.add_models(source_id, [model('gpt')])[0]
    assert added['reasoning_compatibility_group'] == ''
    assert added['reasoning_revision'] == revision
    flat = store.create({
        **model('flat', reasoning_compatibility_group='扁平组'),
        'endpoint': created['endpoint'], 'api_type': created['api_type'],
        'api_key': created['api_key'],
    })
    assert flat['source_id'] == source_id
    assert flat['reasoning_revision'] == revision
    assert flat['reasoning_compatibility_group'] == '扁平组'
    changed = store.update_model('claude', {'reasoning_compatibility_group': '新组'})
    assert changed['reasoning_compatibility_group'] == '新组'
    assert store.update_model('claude', {'display_name': '名称'})['reasoning_compatibility_group'] == '新组'
    assert store.update_model('claude', {'reasoning_compatibility_group': '  '})['reasoning_compatibility_group'] == ''
    assert store.require('claude')['reasoning_revision'] == revision
    assert store.delete('flat')
    assert store.get('flat') is None


@pytest.mark.parametrize('invalid', [None, False, 3, [], {}, 'x' * 65,
                                    '组\n', '\t组', '组\x00名', '组\x7f',
                                    '组\x85', '组\u202e名'])
def test_group_validation_create_add_update(store, invalid):
    with pytest.raises(ModelSourceError, match='reasoning_compatibility_group'):
        store.create_source(source(models=[model(reasoning_compatibility_group=invalid)]))
    assert store.list_sources() == []
    created = store.create_source(source())
    with pytest.raises(ModelSourceError):
        store.add_models(created['id'], [model('new', reasoning_compatibility_group=invalid)])
    with pytest.raises(ModelSourceError):
        store.update_model('claude', {'reasoning_compatibility_group': invalid})
    assert not store.contains('new')
    assert store.require('claude')['reasoning_compatibility_group'] == ''


def test_group_boundary_unicode_and_strip(store):
    result = store.create_source(source(models=[model(
        reasoning_compatibility_group='  ' + '中' * 64 + '  ',
    )]))
    assert result['models'][0]['reasoning_compatibility_group'] == '中' * 64


@pytest.mark.parametrize('patch,rotates', [
    ({'endpoint': 'https://new.example/v1'}, True),
    ({'api_type': 'completion'}, True),
    ({'api_key': 'different-key'}, True),
    ({'clear_api_key': True}, True),
    ({'name': '重命名'}, False),
    ({'provider': 'ignored'}, False),
    ({'api_key': ''}, False),
    ({'api_key': None}, False),
    ({'api_key': 'test-secret-not-for-snapshot'}, False),
    ({'api_type': 'responses'}, False),
    ({'endpoint': ' https://proxy.example/v1/responses/ '}, False),
    ({}, False),
])
def test_revision_rotates_only_for_effective_connection_changes(store, patch, rotates):
    connection = store.create_source(source(models=[model(), model('gpt')]))
    before = connection['reasoning_revision']
    after = store.update_source(connection['id'], patch)['reasoning_revision']
    assert_uuid(after)
    assert (before != after) is rotates
    assert store.require('claude')['reasoning_revision'] == after
    assert store.require('gpt')['reasoning_revision'] == after
    cfg = store.require('claude')
    if patch.get('api_type') == 'completion':
        assert cfg['reasoning_profile'] == 'none'
    if patch.get('api_key') in ('', None) and not patch.get('clear_api_key'):
        assert cfg['api_key'] == 'test-secret-not-for-snapshot'


def test_unrelated_model_changes_keep_revision(store):
    created = store.create_source(source())
    before = created['reasoning_revision']
    store.update_model('claude', {
        'display_name': '新名称', 'context': 16384, 'api_model': 'claude-new',
        'supports_vision': False, 'max_output_tokens': 1024,
        'supports_image_generation': True,
        'price': {'hit': 1, 'miss': 2, 'out': 3, 'write': 4},
        'reasoning_compatibility_group': '同组',
    })
    assert store.require('claude')['reasoning_revision'] == before
    store.add_models(created['id'], [model('gpt')])
    store.delete('gpt')
    assert store.require('claude')['reasoning_revision'] == before


def test_protocol_switch_failure_rolls_back_revision(store):
    connection = store.create_source(source(models=[model(supports_image_generation=True)]))
    before = store.require('claude')
    with pytest.raises(ModelSourceError, match='图片生成'):
        store.update_source(connection['id'], {'api_type': 'completion', 'api_key': 'other'})
    assert store.require('claude') == before
    # 清空已经为空的 Key 不算有效变更。
    store.update_source(connection['id'], {'clear_api_key': True})
    cleared = store.require('claude')['reasoning_revision']
    store.update_source(connection['id'], {'clear_api_key': True})
    assert store.require('claude')['reasoning_revision'] == cleared


MEDIA = {'supports_file_api': True, 'supports_audio': True, 'supports_video': True}


@pytest.mark.parametrize('field', MEDIA)
def test_media_validate_type_and_protocol(store, field):
    for invalid in (None, 0, 1, 'true'):
        with pytest.raises(ModelSourceError, match=field):
            store.create_source(source(models=[model(**{field: invalid})]))
    with pytest.raises(ModelSourceError, match='responses'):
        store.create_source(source(api_type='completion', models=[model(**{field: True})]))
    assert store.list_sources() == []
    conn = store.create_source(source())
    patch = {field: True}
    if field == 'supports_video':
        patch['supports_file_api'] = True
    before = store.update_model('claude', patch)
    with pytest.raises(ModelSourceError, match='completion'):
        store.update_source(conn['id'], {'api_type': 'completion'})
    assert store.require('claude') == before
    store.update_model('claude', dict.fromkeys(MEDIA, False))
    store.update_source(conn['id'], {'api_type': 'completion'})
    with pytest.raises(ModelSourceError, match='responses'):
        store.update_model('claude', patch)


def test_media_batch_and_video_dependency(store):
    conn = store.create_source(source(models=[model(), model('media', **MEDIA)]))
    assert all(store.require('claude')[key] is False for key in MEDIA)
    with pytest.raises(ModelSourceError, match='File API'):
        store.add_models(conn['id'], [model('audio', supports_audio=True), model('bad', supports_video=True)])
    assert not store.contains('audio')
    before = store.require('media')
    with pytest.raises(ModelSourceError, match='File API'):
        store.update_model('media', {'supports_file_api': False})
    assert store.require('media') == before
    changed = store.update_model('media', {'supports_video': False, 'supports_file_api': False})
    assert changed['supports_audio'] is True
    assert changed['supports_video'] is changed['supports_file_api'] is False


def _old_database(path, legacy):
    with sqlite3.connect(path) as conn:
        if legacy:
            conn.executescript('''
                CREATE TABLE model_sources (
                    id TEXT PRIMARY KEY, api_model TEXT, display_name TEXT,
                    provider TEXT, endpoint TEXT, api_type TEXT, api_key TEXT,
                    context INTEGER, reasoning_profile TEXT,
                    price_hit REAL, price_miss REAL, price_out REAL, price_write REAL,
                    created_at REAL, updated_at REAL
                );
                INSERT INTO model_sources VALUES (
                    'old', 'claude', '旧模型', 'custom',
                    'https://old.example/v1/responses', 'responses', 'secret',
                    8192, 'openai', NULL, NULL, NULL, NULL, 1, 2
                );
                PRAGMA user_version=1;
            ''')
        else:
            # 真正的 schema5：独立原始 DDL，不调用当前版本的建表帮助函数。
            conn.executescript('''
                CREATE TABLE model_connections (
                    id INTEGER PRIMARY KEY, name TEXT NOT NULL, endpoint TEXT NOT NULL,
                    api_type TEXT NOT NULL, api_key TEXT NOT NULL DEFAULT '',
                    provider TEXT NOT NULL DEFAULT 'custom',
                    created_at REAL NOT NULL, updated_at REAL NOT NULL,
                    UNIQUE(endpoint, api_type, api_key, provider)
                );
                CREATE TABLE models (
                    id TEXT PRIMARY KEY, api_model TEXT NOT NULL,
                    display_name TEXT NOT NULL, context INTEGER NOT NULL,
                    supports_vision INTEGER NOT NULL DEFAULT 1,
                    supports_image_generation INTEGER NOT NULL DEFAULT 0,
                    reasoning_profile TEXT NOT NULL DEFAULT 'none',
                    price_hit REAL, price_miss REAL, price_out REAL, price_write REAL,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL,
                    connection_id INTEGER NOT NULL REFERENCES model_connections(id),
                    max_output_tokens INTEGER
                );
                INSERT INTO model_connections VALUES (
                    1, '旧连接', 'https://old.example/v1/responses',
                    'responses', 'secret', 'custom', 1, 2
                );
                INSERT INTO models VALUES (
                    'old', 'claude', '旧模型', 8192, 1, 0, 'openai',
                    NULL, NULL, NULL, NULL, 1, 2, 1, 512
                );
                PRAGMA user_version=5;
            ''')


@pytest.mark.parametrize('legacy', [False, True])
def test_migration_and_restart_are_idempotent(tmp_path, legacy):
    path = tmp_path / 'old.db'
    _old_database(path, legacy)
    store = ModelSourceStore(path)
    first = store.require('old')
    assert all(first[key] is False for key in MEDIA)
    assert first['reasoning_compatibility_group'] == ''
    assert_uuid(first['reasoning_revision'])
    assert first['endpoint'] == 'https://old.example/v1'
    assert first['api_key'] == 'secret'
    assert first['reasoning_profile'] == 'openai'
    assert first['max_output_tokens'] == (None if legacy else 512)
    # 显式用户配置在下一次初始化中也不能被覆盖。
    store.update_model('old', {'reasoning_compatibility_group': '用户组', **MEDIA})
    expected = store.require('old')
    for _ in range(2):
        reopened = ModelSourceStore(path)
        assert reopened.require('old') == expected
    with sqlite3.connect(path) as conn:
        assert conn.execute('PRAGMA user_version').fetchone()[0] == 7
        assert conn.execute('SELECT COUNT(*) FROM model_connections').fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM models').fetchone()[0] == 1


@pytest.mark.parametrize('legacy', [False, True])
def test_legacy_compat_view_creation_and_reuse(tmp_path, legacy):
    path = tmp_path / 'view.db'
    _old_database(path, legacy)
    store = ModelSourceStore(path)
    old_revision = store.require('old')['reasoning_revision']
    columns = ('id, api_model, display_name, provider, endpoint, api_type, api_key, '
               'context, reasoning_profile, created_at, updated_at')
    with sqlite3.connect(path) as conn:
        for model_id, endpoint in [('reuse', 'https://old.example/v1'),
                                   ('new', 'https://view.example/v1')]:
            conn.execute(
                f'INSERT INTO model_sources ({columns}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (model_id, model_id, model_id, 'custom', endpoint, 'responses',
                 'secret', 8192, 'openai', 3, 4),
            )
    assert store.require('reuse')['reasoning_revision'] == old_revision
    new = store.require('new')
    assert_uuid(new['reasoning_revision'])
    assert new['reasoning_revision'] != old_revision
    assert new['reasoning_compatibility_group'] == ''
    assert all(new[key] is False for key in MEDIA)
    assert ModelSourceStore(path).require('new')['reasoning_revision'] == new['reasoning_revision']


def test_v6_migration_and_compat_media(tmp_path):
    path = tmp_path / 'v6.db'
    _old_database(path, False)
    with sqlite3.connect(path) as conn:
        conn.executescript('''
            ALTER TABLE models ADD COLUMN reasoning_compatibility_group TEXT NOT NULL DEFAULT '';
            ALTER TABLE model_connections ADD COLUMN reasoning_revision TEXT NOT NULL DEFAULT '';
            UPDATE model_connections SET reasoning_revision = 'keep';
            PRAGMA user_version=6;
        ''')
    store = ModelSourceStore(path)
    old = store.require('old')
    assert old['reasoning_revision'] == 'keep'
    assert all(old[key] is False for key in MEDIA)
    with sqlite3.connect(path) as conn:
        insert = '''INSERT INTO model_sources (
            id, api_model, display_name, endpoint, api_type, context, reasoning_profile,
            created_at, updated_at, supports_file_api, supports_audio, supports_video
        ) VALUES ('media', 'media', 'media', 'https://view.example', ?, 8192, 'openai', 1, 2, ?, 1, 1)'''
        for values in [('completion', 1), ('responses', 0)]:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(insert, values)
        conn.execute(insert, ('responses', 1))
        assert conn.execute('''SELECT supports_file_api, supports_audio, supports_video
                               FROM model_sources WHERE id = 'media' ''').fetchone() == (1, 1, 1)
    saved = ModelSourceStore(path).require('media')
    assert all(saved[key] is True for key in MEDIA)


def snapshot(**patch):
    return origin_for({
        'id': 'claude', 'api_model': 'claude', 'source_id': 7,
        'reasoning_revision': 'fixed-revision', 'reasoning_compatibility_group': '',
        **patch,
    })


def test_default_group_isolates_models_on_same_proxy():
    claude = snapshot()
    assert compatible(claude, deepcopy(claude))
    assert not compatible(claude, snapshot(id='gpt', api_model='gpt'))
    assert not compatible(claude, snapshot(id='alias'))
    assert not compatible(claude, snapshot(api_model='claude-new'))


def test_explicit_group_cross_model_but_not_cross_connection_or_revision():
    claude = snapshot(reasoning_compatibility_group='共用组')
    gpt = snapshot(id='gpt', api_model='gpt', reasoning_compatibility_group='共用组')
    assert compatible(claude, gpt)
    assert compatible(gpt, claude)
    assert not compatible(claude, snapshot(source_id=8, reasoning_compatibility_group='共用组'))
    assert not compatible(claude, snapshot(reasoning_revision='new', reasoning_compatibility_group='共用组'))
    assert not compatible(claude, snapshot(reasoning_compatibility_group='另一组'))
    assert not compatible(claude, snapshot())
    assert not compatible(snapshot(), claude)


@pytest.mark.parametrize('key', ['v', 'source_id', 'revision', 'model_id', 'api_model', 'group'])
def test_missing_snapshot_fields_are_unknown(key):
    broken = snapshot()
    del broken[key]
    assert not compatible(broken, snapshot())
    assert not compatible(snapshot(), broken)


@pytest.mark.parametrize('broken', [
    None, {}, [], 'legacy', {'v': 0}, {'v': 2},
    {'source_id': True}, {'source_id': '7'}, {'source_id': 0},
    {'v': True}, {'revision': ''}, {'revision': None},
    {'model_id': ''}, {'api_model': ''}, {'group': None},
    {'group': 2}, {'group': ' '}, {'group': 'x' * 65}, {'group': '组\n'},
])
def test_invalid_or_unknown_snapshot_is_conservatively_rejected(broken):
    if isinstance(broken, dict) and broken:
        broken = {**snapshot(), **broken}
    assert not compatible(broken, snapshot())
    assert not compatible(snapshot(), broken)


def test_old_config_cannot_infer_missing_origin():
    old_config = {'id': 'claude', 'api_model': 'claude', 'endpoint': 'https://proxy.example',
                  'api_key': 'same-key', 'provider': 'custom'}
    assert not compatible(None, snapshot())
    assert not compatible(origin_for(old_config), snapshot())
    assert not compatible(origin_for(old_config), origin_for(old_config))


def test_snapshot_is_credential_free_and_never_rewritten(store):
    created = store.create_source(source())
    cfg = store.require('claude')
    origin = origin_for(cfg)
    saved = json.dumps(origin, ensure_ascii=False, sort_keys=True)
    assert set(origin) == {'v', 'source_id', 'revision', 'model_id', 'api_model', 'group'}
    assert cfg['api_key'] not in saved
    assert cfg['endpoint'] not in saved
    assert origin['v'] == 1
    cfg['reasoning_compatibility_group'] = '修改调用方字典'
    store.update_model('claude', {'reasoning_compatibility_group': '新组'})
    assert not compatible(origin, origin_for(store.require('claude')))
    store.update_model('claude', {'reasoning_compatibility_group': ''})
    assert compatible(origin, origin_for(store.require('claude')))
    store.update_source(created['id'], {'api_key': 'rotated'})
    assert not compatible(origin, origin_for(store.require('claude')))
    store.delete('claude')
    assert json.dumps(origin, ensure_ascii=False, sort_keys=True) == saved
    assert compatible(origin, json.loads(saved))


def test_model_config_returns_internal_revision_without_default_db(store):
    # 延迟导入；上下文绑定临时仓库，不调用或初始化真实默认数据库。
    from client import model_config
    store.create_source(source())
    with use_model_source_store(store):
        cfg = model_config('claude')
    assert cfg == store.require('claude')
    assert cfg['source_id'] > 0
    assert_uuid(cfg['reasoning_revision'])


def test_api_create_update_list_and_public_secrecy(store):
    from flask import Flask
    from server.api import bp
    app = Flask(__name__)
    app.config.update(TESTING=True, MODEL_SOURCE_STORE=store, MODEL_ALLOWLIST=())
    app.register_blueprint(bp, url_prefix='/api')
    client = app.test_client()
    response = client.post('/api/model-sources', json=source(models=[model(
        reasoning_compatibility_group='  初始组  ', **MEDIA,
    )]))
    assert response.status_code == 201
    created = response.get_json()['source']
    source_id = created['id']
    assert created['models'][0]['reasoning_compatibility_group'] == '初始组'
    assert all(created['models'][0][key] is True for key in MEDIA)
    assert client.patch('/api/models/claude', json={'supports_file_api': False}).status_code == 400
    revision = store.require('claude')['reasoning_revision']
    assert client.patch('/api/models/claude', json={
        'reasoning_compatibility_group': '公开组',
    }).get_json()['model']['reasoning_compatibility_group'] == '公开组'
    assert client.post(f'/api/model-sources/{source_id}/models', json={
        'models': [model('added', reasoning_compatibility_group='公开组', supports_audio=True)],
    }).status_code == 201
    assert client.post('/api/models', json={
        **model('flat-api', reasoning_compatibility_group='公开组', supports_file_api=True),
        'endpoint': 'https://proxy.example/v1', 'api_type': 'responses',
        'api_key': 'test-secret-not-for-snapshot',
    }).status_code == 201
    for url in ('/api/models', '/api/model-sources'):
        response = client.get(url)
        assert response.status_code == 200
        text = response.get_data(as_text=True)
        assert 'reasoning_revision' not in text
        assert revision not in text
        assert 'test-secret-not-for-snapshot' not in text
        payload = response.get_json()
        models = payload['models'] if 'models' in payload else payload['sources'][0]['models']
        assert {m['reasoning_compatibility_group'] for m in models} == {'公开组'}
        by_id = {m['id']: m for m in models}
        assert all(by_id['claude'][key] is True for key in MEDIA)
        assert by_id['added']['supports_audio'] is True
        assert by_id['added']['supports_file_api'] is False
        assert by_id['flat-api']['supports_file_api'] is True
        assert by_id['flat-api']['supports_video'] is False
    assert client.patch('/api/models/claude', json={
        'reasoning_compatibility_group': None,
    }).status_code == 400
    assert client.delete('/api/models/added').status_code == 204
    assert store.require('claude')['reasoning_revision'] == revision
