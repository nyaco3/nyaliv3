"""One-time, offline-at-startup conversion. The source database is read-only."""
from __future__ import annotations

import json
import os
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import tempfile
from types import SimpleNamespace

from .config_store import asset_lock, read_config, write_config, _unique_object
from .registry import default_registry, RETIRED_ROLES, _USER_FIELDS
from .role_cards import write_role
from .settings import (_validate_config, DEFAULT_PERSONALIZATION, _personalization_from_rows,
                       normalize_highlight_rules, normalize_subagent_models)

PROJECT = Path(__file__).resolve().parents[1]
DATABASE = PROJECT / 'server' / 'conversations.db'
ROOT = PROJECT / 'user-assets'
MARKER = 'migration.json'
DOMAINS = ('personalization', 'highlight', 'subagent')


def _readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)


def _source(path):
    rows, refs = {}, {}
    if not os.path.lexists(path):
        return rows, refs
    with closing(_readonly(path)) as conn:
        conn.execute('BEGIN')
        tables = {name for name, in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'app_settings' in tables:
            for ns, key, raw in conn.execute(
                    "SELECT namespace,key,value FROM app_settings WHERE namespace IN "
                    "('personalization','highlight','subagent','roles')"):
                rows.setdefault(ns, {})[key] = json.loads(raw, object_pairs_hook=_unique_object)
        if 'conversations' in tables:
            refs = dict(conn.execute('SELECT role,count(*) FROM conversations GROUP BY role'))
    return rows, refs


def _configs(rows):
    result = {'personalization': {**DEFAULT_PERSONALIZATION, **rows.get('personalization', {})},
              'highlight': rows.get('highlight', {'rules': []}),
              'subagent': rows.get('subagent', {'models': []})}
    for ns, data in result.items():
        _validate_config(ns, data)
    result['personalization'] = _personalization_from_rows(
        (k, json.dumps(v)) for k, v in result['personalization'].items())
    result['highlight']['rules'] = normalize_highlight_rules(result['highlight']['rules'])
    result['subagent']['models'] = normalize_subagent_models(result['subagent']['models'])
    return result


def _validate(root):
    marker = root / MARKER
    if not (root / 'roles').is_dir() or not marker.is_file() or marker.is_symlink():
        raise ValueError('资产目录不完整，请恢复备份；不会覆盖现有文件')
    info = json.loads(marker.read_text(encoding='utf-8'), object_pairs_hook=_unique_object)
    if not isinstance(info, dict) or info.get('version') != 1 or not isinstance(info.get('custom'), list):
        raise ValueError('资产迁移标记无效')
    with asset_lock(root):
        configs = {}
        for ns in DOMAINS:
            data = read_config(root, ns)
            if not data:
                raise ValueError(f'缺少 {ns} 配置')
            _validate_config(ns, data)
            configs[ns] = data
        registry = default_registry(SimpleNamespace(asset_root=root))
        roles = registry.role_settings()['roles']
        if (set(info['custom']) | set(info['legacy_ids'])) - {r['key'] for r in roles}:
            raise ValueError('缺少已迁移的自定义角色')
    return configs, roles


def _build(stage, rows, refs):
    configs = _configs(rows)
    if set(rows.get('roles', {})) - {'overrides'}:
        raise ValueError('未知旧角色设置')
    overrides = rows.get('roles', {}).get('overrides', {})
    if not isinstance(overrides, dict):
        raise ValueError('角色覆盖记录异常')
    legacy = default_registry(SimpleNamespace(get=lambda ns, key, default=None: rows.get(ns, {}).get(key, default)))
    before = legacy.role_settings()['roles']
    for ns, data in configs.items():
        write_config(stage, ns, data)
    (stage / 'roles').mkdir()
    custom, legacy_ids = [], []
    for key, patch in overrides.items():
        if key in RETIRED_ROLES:
            continue  # intentionally inactive; original SQLite records are retained
        if not isinstance(patch, dict) or set(patch) - _USER_FIELDS - {'archived'}:
            raise ValueError('角色覆盖包含不支持的字段')
        if key.startswith('custom_'):
            custom.append(key)
        elif key not in legacy._role_defaults:
            legacy_ids.append(key)
        if patch:
            write_role(stage, key, patch)
    manifest = {'version': 1, 'custom': sorted(custom), 'legacy_ids': sorted(legacy_ids)}
    (stage / MARKER).write_text(json.dumps(manifest), encoding='utf-8')
    saved, after = _validate(stage)
    if configs != saved or before != after:
        raise ValueError('新旧配置或角色（含 ID、归档、提示词、工具和开关）不一致')
    known = {r['key'] for r in after}
    return dict(migrated=True, configs=len(saved), roles=len(after), custom=len(custom),
                legacy_ids=len(legacy_ids), legacy_refs=sum(refs.get(k, 0) for k in legacy_ids),
                archived=sum(bool(r['archived']) for r in after), conversations=sum(refs.values()),
                retired_overrides=len(RETIRED_ROLES.intersection(overrides)),
                retired_refs=sum(n for k, n in refs.items() if k in RETIRED_ROLES),
                unresolved_refs=sum(n for k, n in refs.items() if k not in known | RETIRED_ROLES))


def prepare_assets(database: Path, root: Path) -> dict:
    """Caller must have stopped legacy writers. Existing file assets always win."""
    database, root = Path(database), Path(root)
    state = root.with_name('.' + root.name + '-state')
    with asset_lock(state):
        receipt = state / 'published'
        if os.path.lexists(root):
            if root.resolve() != root.absolute():
                raise ValueError('资产目录不能重定向')
            configs, roles = _validate(root)
            result = dict(migrated=False, configs=len(configs), roles=len(roles))
        else:
            if receipt.exists():
                raise ValueError('已迁移的资产目录丢失，请从备份恢复')
            rows, refs = _source(database)
            stage = Path(tempfile.mkdtemp(dir=state, prefix='stage-'))
            try:
                result = _build(stage, rows, refs)
                if os.path.lexists(root):
                    raise FileExistsError('资产目录已存在')
                stage.rename(root)
            finally:
                if stage.exists():
                    shutil.rmtree(stage)
        if not receipt.exists():
            receipt.touch(exist_ok=False)
        return result


def rehearse(database: Path) -> dict:
    """Only the SQLite online backup API touches the live source. No content in output."""
    with tempfile.TemporaryDirectory(prefix='nyaliv3-rehearsal-') as temp:
        copy = Path(temp) / 'snapshot.db'
        root = Path(temp) / 'user-assets'
        with closing(_readonly(database)) as source, closing(sqlite3.connect(copy)) as target:
            source.backup(target, pages=256)
        report = prepare_assets(copy, root)
        if prepare_assets(copy, root)['migrated']:
            raise RuntimeError('重复启动再次触发迁移')
    report['cleaned'] = not Path(temp).exists()
    return report


if __name__ == '__main__':
    print(json.dumps(rehearse(DATABASE)))
