"""角色注册表：配置角色、设置覆盖和程序化注册。"""

from __future__ import annotations

import copy
import json
from contextlib import contextmanager
from pathlib import Path
import re
from threading import Lock
from typing import TYPE_CHECKING, Any, Callable
from uuid import uuid4

from prompt.base_prompt import ScenarioPrompt
from prompt.role_tools import ROLE_TOOLS

from . import role_cards

if TYPE_CHECKING:
    from .settings import SettingsStore


RETIRED_ROLES = frozenset({
    'ohos_compile_agent', 'turtle_soup', 'mellowary', 'luminousora', 'fallacy_analyst',
})

_ROLES_PATH = Path(__file__).resolve().parents[1] / 'prompt' / 'roles.json'
_ROLES_NAMESPACE = 'roles'
_OVERRIDES_KEY = 'overrides'
# 多个注册表可能共享设置库；整行的读改写需要在同一进程内串行。
_ROLE_WRITE_LOCK = Lock()
_TEXT_LIMITS = {
    'display_name': 120,
    'description': 1000,
    'self_identity': 24000,
    'capability': 24000,
    'behavior': 24000,
    'chat_rules': 24000,
    'boundaries': 24000,
    'output_format': 24000,
}
_DEFAULT_FLAGS = {
    field: getattr(ScenarioPrompt, field) for field in (
        'needs_cwd', 'enable_visualization', 'enable_genui', 'enable_context_fold',
        'enable_read_image', 'enable_image_generation', 'enable_document_conversion',
        'enable_browser', 'enable_subagent',
    )
}
_USER_FIELDS = {*_TEXT_LIMITS, 'tools', 'flags'}


def _validate_fields(payload: Any, *, require_name: bool = False) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError('角色设置必须是 JSON 对象')
    changes: dict[str, Any] = {}
    for field, value in payload.items():
        if field not in _USER_FIELDS:
            raise ValueError(f'未知的角色字段：{field!r}')
        if field in _TEXT_LIMITS:
            limit = _TEXT_LIMITS[field]
            if not isinstance(value, str) or len(value) > limit:
                raise ValueError(f'字段 "{field}" 必须为不超过 {limit} 字符的文本')
            try:
                value.encode('utf-8')
            except UnicodeEncodeError as exc:
                raise ValueError(f'字段 "{field}" 包含无效字符') from exc
            changes[field] = value.strip() if field == 'display_name' else value
        elif field == 'tools':
            if not isinstance(value, list):
                raise ValueError('字段 "tools" 必须为工具 ID 数组')
            seen = set()
            for tool_id in value:
                if not isinstance(tool_id, str) or tool_id not in ROLE_TOOLS:
                    raise ValueError(f'无效的工具 ID：{tool_id!r}')
                name = ROLE_TOOLS[tool_id].name
                if name in seen:
                    raise ValueError(f'不能同时选择多个同名工具：{name}')
                seen.add(name)
            changes[field] = list(value)
        else:
            if not isinstance(value, dict):
                raise ValueError('字段 "flags" 必须为布尔开关对象')
            for flag, enabled in value.items():
                if flag not in _DEFAULT_FLAGS or not isinstance(enabled, bool):
                    raise ValueError(f'未知的开关或非布尔值：{flag!r}')
            if value:
                changes[field] = value.copy()
    if (require_name or 'display_name' in changes) and not changes.get('display_name'):
        raise ValueError('字段 "display_name" 不能为空')
    return changes


class PromptRegistry:
    """角色注册表。

    支持注册三种形式的角色：
    - ScenarioPrompt 子类：每次请求自动实例化（推荐，天然线程安全）
    - ScenarioPrompt 实例：每次请求浅拷贝
    - 可调用工厂：每次请求调用，返回新的 ScenarioPrompt 实例
    """

    def __init__(
        self,
        *,
        settings_store: SettingsStore | None = None,
        role_defaults: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self._items: dict[str, dict[str, Any]] = {}
        self._settings_store = settings_store
        self._role_defaults = role_defaults if role_defaults is not None else {}
        self._memory_overrides: dict[str, dict[str, Any]] = {}
        self._asset_root = getattr(settings_store, 'asset_root', None)

    def register(
        self,
        key: str,
        prompt: type[ScenarioPrompt] | ScenarioPrompt | Callable[[], ScenarioPrompt],
        name: str | None = None,
        description: str = '',
    ) -> None:
        """注册一个角色。

        Args:
            key: 请求体中使用的角色标识（如 "nyaliv3_code"）。
            prompt: ScenarioPrompt 子类 / 实例 / 工厂函数。
            name: 显示名称，默认优先取 prompt.display_name，其次取本参数，
                最后回退为类名。
            description: 角色描述（会在 GET /api/roles 中展示）。
        """
        if key in RETIRED_ROLES:
            raise ValueError(f'角色已退役：{key}')
        if isinstance(prompt, type):
            factory: Callable[[], ScenarioPrompt] = prompt
            display_name = getattr(prompt, 'display_name', '') or name or prompt.__name__
        elif callable(prompt):
            factory = prompt
            display_name = (
                getattr(prompt, 'display_name', '')
                or name
                or getattr(prompt, '__name__', type(prompt).__name__)
            )
        else:
            # 实例：每次请求浅拷贝，避免跨请求共享可变状态
            factory = (lambda inst: (lambda: copy.copy(inst)))(prompt)
            display_name = getattr(prompt, 'display_name', '') or name or type(prompt).__name__

        with _ROLE_WRITE_LOCK:
            self._items[key] = {
                'factory': factory,
                'name': display_name,
                'description': description,
            }

    def unregister(self, key: str) -> None:
        """注销程序化注册的角色。"""
        with _ROLE_WRITE_LOCK:
            self._items.pop(key, None)

    @property
    def cards_enabled(self) -> bool:
        return self._asset_root is not None

    def _require_cards(self) -> None:
        if not self.cards_enabled:
            raise ValueError('未启用文件角色库')

    def export_card(self, key: str) -> bytes:
        self._require_cards()
        overrides = self._read_overrides()
        self._editable_builtin(key, overrides)
        role = self._role(key, overrides)
        return role_cards.pack_card({k: role[k] for k in _USER_FIELDS})

    def preview_card(self, data: bytes) -> dict[str, Any]:
        self._require_cards()
        fields = _validate_fields(role_cards.unpack_card(data), require_name=True)
        if fields.get('flags', {}).keys() != _DEFAULT_FLAGS.keys():
            raise ValueError('角色卡缺少必要开关')
        return fields

    def import_card(self, data: bytes) -> str:
        return self.create_role(self.preview_card(data))

    @contextmanager
    def _locked_overrides(self):
        with _ROLE_WRITE_LOCK:
            if not self.cards_enabled:
                yield self._read_overrides()
                return
            from .config_store import asset_lock
            with asset_lock(self._asset_root):
                overrides = role_cards.read_roles(self._asset_root)
                marker = self._asset_root / 'migration.json'
                legacy = set()
                if marker.is_file() and not marker.is_symlink():
                    info = json.loads(marker.read_text(encoding='utf-8'))
                    if info.get('version') == 1:
                        legacy = set(info.get('legacy_ids', []))
                for key, patch in overrides.items():
                    custom = key not in self._role_defaults
                    if key in RETIRED_ROLES or (custom and key not in legacy and not re.fullmatch('custom_[0-9a-f]{32}', key)):
                        raise ValueError(f'未知的角色目录：{key}')
                    archived = patch.pop('archived', False)
                    if archived and self._role_defaults.get(key, {}).get('builtin'):
                        raise ValueError('内置角色不可归档')
                    # 旧快照允许已下架工具；新请求和卡片仍严格校验。
                    tools = patch.get('tools')
                    if isinstance(tools, list) and all(isinstance(t, str) for t in tools):
                        patch['tools'] = [t for t in tools if t in ROLE_TOOLS]
                    validated = _validate_fields(patch, require_name=custom and key not in legacy)
                    if archived:
                        validated['archived'] = True
                    overrides[key] = validated
                yield overrides

    def _read_overrides(self) -> dict[str, dict[str, Any]]:
        if self.cards_enabled:
            with self._locked_overrides() as overrides:
                return overrides
        if self._settings_store is None:
            return self._memory_overrides
        return self._settings_store.get(_ROLES_NAMESPACE, _OVERRIDES_KEY, default={})

    def _write_override(
        self,
        overrides: dict[str, dict[str, Any]],
        key: str,
        patch: dict[str, Any],
    ) -> None:
        if self.cards_enabled:
            role_cards.write_role(self._asset_root, key, patch)
            return
        # 调用方持有写锁；原地修改不得影响已经取得快照的读者。
        updated = overrides.copy()
        if patch:
            updated[key] = patch
        else:
            updated.pop(key, None)
        if self._settings_store is None:
            self._memory_overrides = updated
        else:
            self._settings_store.set(_ROLES_NAMESPACE, _OVERRIDES_KEY, updated)

    def _role(self, key: str, overrides: dict[str, dict[str, Any]]) -> dict[str, Any]:
        default = self._role_defaults.get(key, {})
        patch = overrides.get(key, {})
        fields = {**default, **patch}
        return {
            'key': key,
            'builtin': default.get('builtin', False),
            'archived': patch.get('archived', False),
            'overridden': bool(default) and any(field in patch for field in _USER_FIELDS),
            **{field: fields.get(field, '') for field in _TEXT_LIMITS},
            'tools': [tool_id for tool_id in fields.get('tools', []) if tool_id in ROLE_TOOLS],
            'flags': {**_DEFAULT_FLAGS, **default.get('flags', {}), **patch.get('flags', {})},
        }

    def _active_role_keys(self, overrides: dict[str, dict[str, Any]]) -> set[str]:
        configured = self._role_defaults.keys() | overrides.keys()
        return {key for key in configured if key not in RETIRED_ROLES and not overrides.get(key, {}).get('archived')}

    def contains(self, key: str) -> bool:
        if key in RETIRED_ROLES:
            return False
        if key in self._items:
            return True
        overrides = self._read_overrides()
        if key not in self._role_defaults and key not in overrides:
            return False
        return not overrides.get(key, {}).get('archived', False)

    def keys(self) -> list[str]:
        return sorted(self._items.keys() | self._active_role_keys(self._read_overrides()))

    @staticmethod
    def _scenario(role: dict[str, Any]) -> ScenarioPrompt:
        instance = ScenarioPrompt()
        for field in _TEXT_LIMITS:
            setattr(instance, field, role[field])
        for field in _DEFAULT_FLAGS:
            setattr(instance, field, role['flags'][field])
        instance.tools = [ROLE_TOOLS[tool_id] for tool_id in role['tools']]
        instance.runtime_context_blocks = []
        return instance

    def get(self, key: str) -> ScenarioPrompt | None:
        """按 key 获取新实例；归档角色仍可供已有会话和计划任务使用。"""
        if key in RETIRED_ROLES:
            return None
        item = self._items.get(key)
        if item is not None:
            return item['factory']()
        overrides = self._read_overrides()
        if key not in self._role_defaults and key not in overrides:
            return None
        return self._scenario(self._role(key, overrides))

    def describe(self) -> dict[str, dict[str, Any]]:
        """返回可选择角色的显示名、描述和有效工具（沿用工具注册名）。"""
        overrides = self._read_overrides()
        programmatic = self._items.copy()
        result: dict[str, dict[str, Any]] = {}
        for key in sorted(programmatic.keys() | self._active_role_keys(overrides)):
            item = programmatic.get(key)
            role = self._role(key, overrides) if item is None else None
            name = role['display_name'] if role is not None else item['name']
            info: dict[str, Any] = {
                'display_name': name,
                'name': name,
                'description': role['description'] if role is not None else item['description'],
                'needs_cwd': True,
                'tools': [],
                'tool_display_names': {},
            }
            try:
                inst = self._scenario(role) if role is not None else item['factory']()
                info['needs_cwd'] = bool(getattr(inst, 'needs_cwd', True))
                tools = inst._effective_tools()
                info['tools'] = [t.name for t in tools]
                info['tool_display_names'] = {
                    t.name: t.display_name for t in tools
                }
            except Exception:
                # 程序化工厂可能依赖外部环境；单个角色失败不阻断目录。
                pass
            result[key] = info
        return result

    def role_settings(self) -> dict[str, Any]:
        overrides = self._read_overrides()
        keys = (self._role_defaults.keys() | overrides.keys()) - self._items.keys() - RETIRED_ROLES
        return {
            'roles': [self._role(key, overrides) for key in sorted(keys)],
            'tools': [
                {'id': tool_id, 'name': tool.name, 'display_name': tool.display_name}
                for tool_id, tool in ROLE_TOOLS.items()
            ],
            'default_flags': _DEFAULT_FLAGS.copy(),
        }

    def _editable_builtin(self, key: str, overrides: dict[str, dict[str, Any]]) -> bool:
        if key in RETIRED_ROLES or key in self._items or (key not in self._role_defaults and key not in overrides):
            raise KeyError(f'可编辑角色不存在：{key}')
        return self._role_defaults.get(key, {}).get('builtin', False)

    def create_role(self, payload: Any) -> str:
        changes = _validate_fields(payload, require_name=True)
        with self._locked_overrides() as overrides:
            key = f'custom_{uuid4().hex}'
            while key in self._items or key in self._role_defaults or key in overrides:
                key = f'custom_{uuid4().hex}'
            self._write_override(overrides, key, changes)
        return key

    def update_role(self, key: str, payload: Any) -> None:
        with self._locked_overrides() as overrides:
            self._editable_builtin(key, overrides)
            changes = _validate_fields(payload)
            if not changes:
                return
            previous = overrides.get(key, {})
            if 'flags' in changes:
                changes['flags'] = {**previous.get('flags', {}), **changes['flags']}
            self._write_override(overrides, key, {**previous, **changes})

    def _set_archived(self, key: str, archived: bool) -> None:
        with self._locked_overrides() as overrides:
            if self._editable_builtin(key, overrides):
                raise ValueError('内置角色不可归档或恢复')
            patch = overrides.get(key, {}).copy()
            if patch.get('archived', False) == archived:
                return
            if archived:
                patch['archived'] = True
            else:
                patch.pop('archived')
            self._write_override(overrides, key, patch)

    def archive_role(self, key: str) -> None:
        self._set_archived(key, True)

    def restore_role(self, key: str) -> None:
        self._set_archived(key, False)

    def reset_role(self, key: str) -> None:
        with self._locked_overrides() as overrides:
            if not self._editable_builtin(key, overrides):
                raise ValueError('仅内置角色可重置')
            if key in overrides:
                self._write_override(overrides, key, {})


def default_registry(settings_store: SettingsStore | None = None) -> PromptRegistry:
    """从项目自带的角色配置加载默认角色，并叠加实例设置。"""
    raw_roles = json.loads(_ROLES_PATH.read_text(encoding='utf-8'))
    if not isinstance(raw_roles, dict):
        raise ValueError('角色配置必须是以角色 key 为键的 JSON 对象')
    defaults = {}
    for key, role in raw_roles.items():
        if key in RETIRED_ROLES:
            continue
        if not isinstance(role, dict) or not isinstance(role.get('builtin'), bool):
            raise ValueError(f'角色 {key!r} 缺少布尔字段 "builtin"')
        fields = {field: value for field, value in role.items() if field != 'builtin'}
        defaults[key] = {'builtin': role['builtin'], **_validate_fields(fields, require_name=True)}
    return PromptRegistry(settings_store=settings_store, role_defaults=defaults)
