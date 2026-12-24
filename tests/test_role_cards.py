"""角色文件和卡片测试；所有可写数据都在 tmp_path。"""
import io
import json
from pathlib import Path
import stat
from types import SimpleNamespace
import zipfile

import pytest

from server.registry import default_registry
from server.role_cards import SECTIONS, MAX_CARD_BYTES
from server.settings import SettingsStore


def registry(root):
    return default_registry(SimpleNamespace(asset_root=root))


def role(reg, key):
    return next(item for item in reg.role_settings()['roles'] if item['key'] == key)


def test_opt_in_only(tmp_path):
    db = tmp_path / 'temp.sqlite3'
    old = SettingsStore(db)
    new = SettingsStore(db, asset_root=tmp_path / 'assets')
    try:
        legacy = default_registry(old)
        key = legacy.create_role({'display_name': '仅数据库'})
        assert not legacy.cards_enabled
        with pytest.raises(ValueError):
            legacy.export_card(key)
        files = default_registry(new)
        assert files.cards_enabled and not files.contains(key)
        other = files.create_role({'display_name': '仅文件'})
        assert not legacy.contains(other) and legacy.contains(key)
    finally:
        old._engine.dispose()
        new._engine.dispose()


@pytest.mark.parametrize('preset', [False, True])
def test_stable_key_history(tmp_path, preset):
    reg = registry(tmp_path)
    key = 'scenario_designer' if preset else reg.create_role({'display_name': '甲'})
    reg.update_role(key, {'display_name': '乙', 'flags': {'needs_cwd': False}, 'tools': ['read_file']})
    registry(tmp_path).update_role(key, {'flags': {'enable_browser': False}, 'behavior': '中\r\n文'})
    folder = tmp_path / 'roles' / key
    assert {p.name for p in folder.iterdir()} == {'role.json', *(s + '.md' for s in SECTIONS)}
    assert (folder / 'behavior.md').read_bytes() == '中\r\n文'.encode()
    reg.archive_role(key)
    fresh = registry(tmp_path)
    assert not fresh.contains(key) and key not in fresh.describe()
    inst = fresh.get(key)
    assert inst.display_name == '乙' and not inst.needs_cwd and not inst.enable_browser
    assert [t.name for t in inst.tools] == ['read_file']
    with pytest.raises(ValueError):
        reg.reset_role(key)
    fresh.restore_role(key)
    assert reg.contains(key)


def test_partial_override_reset(tmp_path):
    reg = registry(tmp_path)
    before = role(reg, 'test')
    reg.update_role('test', {'behavior': '', 'display_name': '覆盖'})
    changed = role(registry(tmp_path), 'test')
    assert changed == {**before, 'behavior': '', 'display_name': '覆盖', 'overridden': True}
    with pytest.raises(ValueError):
        reg.archive_role('test')
    reg.reset_role('test')
    assert role(reg, 'test') == before
    assert not (tmp_path / 'roles/test').exists()


def test_card_roundtrip(tmp_path):
    reg = registry(tmp_path)
    reg.update_role('test', {'tools': ['read_file'], **{s: '文\r\n' + s for s in SECTIONS}})
    original = role(reg, 'test')
    card = reg.export_card('test')
    preview = reg.preview_card(card)
    assert preview == {k: v for k, v in original.items() if k not in {'archived', 'key', 'builtin', 'overridden'}}
    key = reg.import_card(card)
    reg.archive_role(key)
    second = reg.import_card(reg.export_card(key))
    assert key != second and second.startswith('custom_')
    assert role(reg, second) == {**preview, 'key': second, 'archived': False, 'builtin': False, 'overridden': False}
    assert role(reg, 'test') == original
    with pytest.raises(KeyError):
        reg.export_card('../test')


def tamper(card, kind):
    stream = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(card)) as src, zipfile.ZipFile(stream, 'w') as dst:
        for name in src.namelist():
            content = src.read(name)
            if name == 'role.json':
                doc = json.loads(content)
                if kind in {'key', 'builtin', 'archived'}:
                    doc[kind] = 'test'
                elif kind == 'version':
                    doc['version'] = True
                elif kind == 'tools':
                    doc['tools'] = ['unknown']
                elif kind == 'duplicate_tool':
                    doc['tools'] = ['read_file', 'read_file']
                elif kind == 'flags':
                    doc['flags'] = {}
                content = json.dumps(doc).encode()
                if kind == 'duplicate_json':
                    content = b'{"version":1,' + content[1:]
            elif name == 'behavior.md':
                if kind == 'path':
                    name = '../behavior.md'
                elif kind == 'symlink':
                    name = zipfile.ZipInfo(name)
                    name.external_attr = stat.S_IFLNK << 16
                elif kind == 'missing':
                    continue
                elif kind == 'utf8':
                    content = b'\xff'
                elif kind == 'large':
                    content = b'x' * 100000
                elif kind == 'length':
                    content = b'x' * 24001
            dst.writestr(name, content, compress_type=zipfile.ZIP_DEFLATED)
    return stream.getvalue()


@pytest.mark.parametrize('kind', ['key', 'builtin', 'archived', 'version', 'tools', 'duplicate_tool', 'flags',
                                  'duplicate_json', 'path', 'symlink', 'missing', 'utf8', 'large', 'length'])
def test_reject_invalid_card(tmp_path, kind):
    reg = registry(tmp_path)
    card = tamper(reg.export_card('test'), kind)
    with pytest.raises(ValueError):
        reg.import_card(card)
    assert not list((tmp_path / 'roles').iterdir())


def test_bad_zip(tmp_path):
    reg = registry(tmp_path)
    card = reg.export_card('test')
    for data in (None, b'', b'PK\x03\x04', card[:-10], card + bytes(MAX_CARD_BYTES)):
        with pytest.raises(ValueError):
            reg.preview_card(data)


def test_damage_not_overwritten(tmp_path):
    reg = registry(tmp_path)
    reg.update_role('test', {'description': 'saved'})
    manifest = tmp_path / 'roles/test/role.json'
    manifest.write_bytes(b'{')
    with pytest.raises(ValueError):
        reg.reset_role('test')
    assert manifest.read_bytes() == b'{'


def test_failed_publish_and_crash_recovery(tmp_path, monkeypatch):
    reg = registry(tmp_path)
    reg.update_role('test', {'description': 'saved'})
    folder = tmp_path / 'roles/test'
    rename = Path.rename

    def fail_stage(path, dest):
        if path.name.startswith('.new-'):
            raise OSError('publish failed')
        return rename(path, dest)

    monkeypatch.setattr(Path, 'rename', fail_stage)
    with pytest.raises(OSError):
        reg.update_role('test', {'description': 'lost'})
    assert role(reg, 'test')['description'] == 'saved'
    folder.rename(folder.with_name('.old-test'))
    assert role(registry(tmp_path), 'test')['description'] == 'saved'
