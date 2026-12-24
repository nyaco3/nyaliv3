import shutil
from concurrent.futures import ThreadPoolExecutor

import pytest

from server import migrate_assets as migration
from server.settings import SettingsStore
from server.registry import default_registry


def test_restart(tmp_path):
    db, root = tmp_path / 'test.db', tmp_path / 'user-assets'
    old = SettingsStore(db)
    try:
        old.patch_personalization({'theme': 'dark'})
        old.set_subagent_models([{'model': 'local', 'note': 'test'}])
        old.set_highlight([{'color': '#123456', 'keywords': ['one']}])
        old.set('roles', 'overrides', {'old_preset': {'archived': True},
                                      'older_id': {'display_name': '旧角色'}})
        reg = default_registry(old)
        key = reg.create_role({'display_name': '测试', 'behavior': 'hello'})
        reg.archive_role(key)
        assert migration.rehearse(db)['cleaned'] and not root.exists()
        old.patch_personalization({'theme': 'prism'})
        report = migration.prepare_assets(db, root)
        assert report['migrated'] and report['custom'] == 1
        new = SettingsStore(db, asset_root=root)
        try:
            assert new.get_personalization() == old.get_personalization()
            assert new.get_highlight() == old.get_highlight()
            assert new.get_subagent_models() == old.get_subagent_models()
            assert default_registry(new).role_settings() == reg.role_settings()
            assert default_registry(new).get(key) is not None
            new.patch_personalization({'theme': 'dark'})
            assert not migration.prepare_assets(db, root)['migrated']
            assert new.get_personalization()['theme'] == 'dark'
            assert old.get_personalization()['theme'] == 'prism'
        finally:
            new._engine.dispose()
    finally:
        old._engine.dispose()


def test_race_and_missing(tmp_path):
    db, root = tmp_path / 'absent.db', tmp_path / 'user-assets'
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: migration.prepare_assets(db, root), range(2)))
    assert sum(r['migrated'] for r in results) == 1 and not db.exists()
    (root / 'config/highlight.json').unlink()
    with pytest.raises(ValueError):
        migration.prepare_assets(db, root)
    shutil.rmtree(root)
    with pytest.raises(ValueError):
        migration.prepare_assets(db, root)
    assert not root.exists()


def test_fail_closed(tmp_path, monkeypatch):
    root, db = tmp_path / 'user-assets', tmp_path / 'empty.db'
    with monkeypatch.context() as patch:
        patch.setattr(migration, 'write_config', lambda *args: None)
        with pytest.raises(ValueError):
            migration.prepare_assets(db, root)
    assert not root.exists() and not list(tmp_path.glob('.user-assets-state/stage-*'))
    root.mkdir()
    with pytest.raises(ValueError):
        migration.prepare_assets(db, root)
    assert not list(root.iterdir())


def test_web_entrypoint(tmp_path, monkeypatch):
    from unittest.mock import Mock
    import observability
    from server import __main__ as entry
    from importlib import import_module
    monkeypatch.setattr(migration, 'DATABASE', tmp_path / 'startup.db')
    monkeypatch.setattr(migration, 'ROOT', tmp_path / 'user-assets')
    for name in ('configure', 'emit', 'shutdown'):
        monkeypatch.setattr(observability, name, Mock())
    factory = Mock()
    monkeypatch.setattr(import_module('server.app'), 'create_app', factory)
    for _ in range(2):
        entry.main(['--mode', 'local'])
        settings = factory.call_args.kwargs['settings_store']
        try:
            assert settings.asset_root == migration.ROOT.resolve()
            assert default_registry(settings).cards_enabled
        finally:
            settings._engine.dispose()
    assert factory.return_value.run.call_count == 2
    (migration.ROOT / 'migration.json').unlink()
    with pytest.raises(ValueError):
        entry.main(['--mode', 'local'])
    assert factory.call_count == 2
