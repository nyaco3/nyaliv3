"""仅使用 tmp_path 下的数据库与文件资产。"""
from concurrent.futures import ThreadPoolExecutor
import json
import multiprocessing
from threading import Barrier
import zipfile

import pytest

import build_deploy
from server import config_store
from server.config_store import asset_lock
from server.settings import (DEFAULT_PERSONALIZATION, HighlightError, PersonalizationError,
                             SettingsStore, SubagentSettingsError)


@pytest.fixture
def stores(tmp_path):
    db = tmp_path / 'test.db'
    root = tmp_path / 'assets'
    instances = [SettingsStore(db), SettingsStore(db, asset_root=root),
                 SettingsStore(db, asset_root=str(root / '..' / 'assets'))]
    yield instances
    for store in instances:
        store._engine.dispose()


def test_opt_in_and_routing(stores, tmp_path):
    old, first, second = stores
    assert old.asset_root is None
    assert first.asset_root == second.asset_root == (tmp_path / 'assets').resolve()
    old.patch_personalization({'theme': 'dark'})
    old.set_subagent_models([{'model': 'old', 'note': 'test'}])
    assert first.get_personalization() == DEFAULT_PERSONALIZATION
    assert first.get_highlight() == first.get_subagent_models() == []
    assert not (first.asset_root / 'config').exists()
    first.set_permission('auto', 'test')
    first.set('roles', 'example', {'role': 1})
    assert old.get_permission() == {'mode': 'auto', 'approval_model': 'test'}
    assert old.get('roles', 'example') == {'role': 1}
    first.patch_personalization({'brand_name': ' 名称 '})
    first.set('personalization', 'theme', 'neo')
    assert second.get('personalization', 'brand_name') == '名称'
    assert second.get_personalization()['theme'] == 'neo'
    first.set_highlight([{'color': '#ABCDEF', 'keywords': [' A ', 'a']}])
    assert second.get_highlight() == [{'color': '#abcdef', 'keywords': ['A']}]
    first.set_subagent_models([{'model': ' new ', 'note': 'a\nb'}])
    assert second.get_subagent_models() == [{'model': 'new', 'note': 'a b', 'effort': None}]
    assert old.get_personalization()['theme'] == 'dark'
    assert old.get_highlight() == []
    assert old.get_subagent_models()[0]['model'] == 'old'
    folder = first.asset_root / 'config'
    assert {p.name for p in folder.iterdir()} == {'personalization.json', 'highlight.json', 'subagents.json'}
    for path in folder.iterdir():
        assert json.loads(path.read_text(encoding='utf-8'))['version'] == 1
    with pytest.raises(PersonalizationError):
        first.patch_personalization({'theme': 'invalid'})
    with pytest.raises(HighlightError):
        first.set_highlight([{}])
    with pytest.raises(SubagentSettingsError):
        first.set_subagent_models([{}])


@pytest.mark.parametrize('name,raw', [
    ('personalization', b'{'), ('personalization', b'\xff'),
    ('personalization', b'{"version":1,"data":{"theme":"dark","density":0}}'),
    ('highlight', b'{"version":2,"data":{"rules":[]}}'),
    ('highlight', b'{"version":1,"data":{"rules":false}}'),
    ('subagents', b'{"version":1,"data":{"models":[{}]}}'),
    ('subagents', b'{"version":1,"version":1,"data":{"models":[]}}'),
])
def test_corruption_never_overwritten(stores, name, raw):
    store = stores[1]
    path = store.asset_root / 'config' / (name + '.json')
    path.parent.mkdir(parents=True)
    path.write_bytes(raw)
    if name == 'personalization':
        result = store.get_personalization()
        assert result['density'] == 'medium'
        assert result['theme'] == ('dark' if b'dark' in raw else 'classic')
        with pytest.raises(PersonalizationError, match='拒绝覆盖'):
            store.patch_personalization({'theme': 'neo'})
    elif name == 'highlight':
        assert store.get_highlight() == []
        with pytest.raises(HighlightError, match='拒绝覆盖'):
            store.set_highlight([])
    else:
        assert store.get_subagent_models() == []
        with pytest.raises(SubagentSettingsError, match='拒绝覆盖'):
            store.set_subagent_models([])
    assert path.read_bytes() == raw


def test_atomic_failure(stores, monkeypatch):
    store = stores[1]
    store.patch_personalization({'theme': 'dark'})
    def fail(*args):
        raise OSError('replace failed')
    with monkeypatch.context() as patch:
        patch.setattr(config_store.os, 'replace', fail)
        with pytest.raises(OSError):
            store.patch_personalization({'theme': 'neo'})
    assert store.get_personalization()['theme'] == 'dark'
    assert not list((store.asset_root / 'config').glob('*.tmp'))


def test_shared_patch(stores):
    _, a, b = stores
    barrier = Barrier(2)
    def patch(store, data):
        barrier.wait(timeout=5)
        return store.patch_personalization(data)
    with ThreadPoolExecutor(2) as pool:
        x = pool.submit(patch, a, {'theme': 'dark'})
        y = pool.submit(patch, b, {'density': 'compact'})
        assert x.result()['theme'] == 'dark'
        assert y.result()['density'] == 'compact'
    assert a.get_personalization() == dict(DEFAULT_PERSONALIZATION, theme='dark', density='compact')


def _child(root, ready, entered):
    ready.set()
    with asset_lock(root):
        entered.set()


def test_process_lock(tmp_path):
    ctx = multiprocessing.get_context('spawn')
    ready, entered = ctx.Event(), ctx.Event()
    child = ctx.Process(target=_child, args=(tmp_path, ready, entered))
    with asset_lock(tmp_path), asset_lock(tmp_path):
        child.start()
        assert ready.wait(20)
        assert not entered.wait(0.3)
    child.join(20)
    assert child.exitcode == 0 and entered.is_set()


def test_deploy_filters(tmp_path, monkeypatch):
    monkeypatch.setattr(build_deploy, 'ROOT', tmp_path)
    files = ['config/highlight.json', 'roles/key/role.json', '.assets.lock', '.venv/test',
             'prompt/roles/example.py', 'server/config_store.py']
    for rel in files:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'test')
    monkeypatch.setattr(build_deploy, 'gather_files', lambda: files)
    output = tmp_path / 'test.zip'
    assert build_deploy.build(output, build_deploy.DEFAULT_EXCLUDES, False, False) == 0
    with zipfile.ZipFile(output) as package:
        assert package.namelist() == files[-2:]
