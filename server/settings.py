"""应用级（用户级）全局设置存储。

与 `server/conversations.py` 的会话级 KV（`conversation_state`）不同：本模块
存放**跨会话生效的用户偏好**：工具权限授予机制、思维链关键词高亮、
子代理模型列表（见下方 ``SUBAGENT_NAMESPACE``）。其中权限授予机制：

    namespace='permission'
        key='mode'            → 'allow_all' | 'ask' | 'auto'
        key='approval_model'  → 权限审批模型 id（mode='auto' 时使用）

三种模式的语义（仅作用于 `confirm_interactive=True` 的权限授权类工具，
如 shell_exec / shell_kill / shell_send_input / delete_file / http_request；
`simple_question` 等普通提问不受影响）：

    allow_all —— 完全放行：引擎替用户合成「允许」，不再挂起，前端红字警示；
    ask       —— 每次询问：产出 `confirm` 段挂起等待人工点击（**默认，旧行为**）；
    auto      —— 自动批准：交由用户选定的审批模型结构化裁决 allow / deny，
                 审批失败（未配置 / 网络 / 解析异常）则**降级为 ask**。

显式传入 asset_root 时，个性化、高亮、子代理改用独立 JSON，不导入旧库。
其余设置默认与会话库同文件（`server/conversations.db`，SQLite + WAL），表结构见
`server/db.py::AppSetting`。本存储自建 engine，不依赖 Flask 上下文，因此引擎
（`server/engine.py`）可在工具执行时刻直接读取最新设置——用户改完立即生效，
无需重开会话，也不需要把模式写进挂起状态。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Iterator

from sqlalchemy import create_engine, select, text
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.event import listens_for
from sqlalchemy.orm import sessionmaker

from client import NATIVE_EFFORTS
from data_dir import DEFAULT_DATA_DIR, is_valid_data_dir

from .config_store import ConfigError, asset_lock, read_config, write_config
from .db import AppSetting, StorageTransaction, db, storage_event, storage_init

# ── 权限授予机制 ────────────────────────────────────────────
PERMISSION_NAMESPACE = 'permission'

MODE_ALLOW_ALL = 'allow_all'   # ⚠ 完全放行
MODE_ASK = 'ask'               # 每次询问（默认，与历史行为一致）
MODE_AUTO = 'auto'             # 自动批准（审批模型裁决）

PERMISSION_MODES = (MODE_ALLOW_ALL, MODE_ASK, MODE_AUTO)

# 未配置时的兜底：保持「每次询问」，任何异常都不得把用户静默升级为放行。
DEFAULT_PERMISSION: dict[str, Any] = {'mode': MODE_ASK, 'approval_model': ''}


# ── 实例级个性化设置 ──────────────────────────────────────
PERSONALIZATION_NAMESPACE = 'personalization'
PERSONALIZATION_VALUES = {
    'theme': ('classic', 'dark', 'neo', 'prism', 'system'),
    'font_size': ('small', 'medium', 'large'),
    'line_width': ('narrow', 'medium', 'wide'),
    'density': ('compact', 'medium', 'spacious'),
    'detail': ('concise', 'standard', 'detailed'),
}
DEFAULT_PERSONALIZATION = {
    'theme': 'classic', 'font_size': 'medium', 'line_width': 'medium',
    'density': 'medium', 'detail': 'standard', 'thinking_labels': ['正在思考中……'],
    'brand_name': 'Nyaliv3', 'brand_subtitle': '你的 Agent 工作台',
    'data_dir': DEFAULT_DATA_DIR,
}
# 禁止 Unicode 换行符；孤立代理项也无法编码到 SQLite 的 UTF-8 文本中。
_BRAND_INVALID_TEXT = re.compile(r'[\r\n\v\f\x1c-\x1e\x85\u2028\u2029\ud800-\udfff]')


class PersonalizationError(ValueError):
    """个性化设置输入不合法。"""


def _valid_preference(key: str, value: Any) -> bool:
    if key == 'thinking_labels':
        return (isinstance(value, list) and 1 <= len(value) <= 64
                and all(isinstance(s, str) and s == s.strip() and 1 <= len(s) <= 160
                        and '\n' not in s and '\r' not in s for s in value))
    if key in ('brand_name', 'brand_subtitle'):
        return (isinstance(value, str) and not _BRAND_INVALID_TEXT.search(value)
                and (1 <= len(value.strip()) <= 32 if key == 'brand_name' else len(value) <= 80))
    if key == 'data_dir':
        return is_valid_data_dir(value)
    return isinstance(value, str) and value in PERSONALIZATION_VALUES[key]


def _fallback(kind: str, reason: str, *, count: int = 1, exc=None) -> None:
    storage_event('storage.settings.fallback', level='WARNING', kind=kind,
                  reason=reason, count=count, exc=exc)


def _personalization_from_rows(rows: Any) -> dict[str, Any]:
    invalid = 0
    result = {**DEFAULT_PERSONALIZATION, 'thinking_labels': list(DEFAULT_PERSONALIZATION['thinking_labels'])}
    for key, raw in rows:
        if key not in DEFAULT_PERSONALIZATION:
            continue
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            invalid += 1
            continue
        if _valid_preference(key, value):
            result[key] = value.strip() if key == 'brand_name' else value
        else:
            invalid += 1
    if invalid:
        _fallback('personalization', 'invalid_value', count=invalid)
    return result


# ── 思维链关键词高亮 ────────────────────────────────────────
# namespace='highlight', key='rules' → [{'color': '#rrggbb', 'keywords': [str, ...]}, ...]
# 数组顺序即优先级：同一关键词出现在多组时，靠前的组生效。纯关键词匹配（无通配 / 正则）。
HIGHLIGHT_NAMESPACE = 'highlight'
HIGHLIGHT_MAX_GROUPS = 12
HIGHLIGHT_MAX_KEYWORDS = 50
HIGHLIGHT_MAX_KEYWORD_LEN = 40
_HEX_COLOR_RE = re.compile(r'^#[0-9a-fA-F]{6}$')


class HighlightError(ValueError):
    """高亮规则不合法（由 API 层转 400）。"""


def normalize_highlight_rules(rules: Any) -> list[dict[str, Any]]:
    """校验并归一化高亮规则；非法输入抛 HighlightError。

    - 颜色统一为小写 `#rrggbb`；
    - 关键词去首尾空白、丢弃空串，按大小写不敏感去重（跨组靠前者优先）；
    - 关键词全部被去重掉的空组会被丢弃（不保留无意义的组）。
    """
    if not isinstance(rules, list):
        raise HighlightError('字段 "rules" 必须是数组')
    if len(rules) > HIGHLIGHT_MAX_GROUPS:
        raise HighlightError(f'高亮分组最多 {HIGHLIGHT_MAX_GROUPS} 组')
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for i, rule in enumerate(rules):
        if not isinstance(rule, dict):
            raise HighlightError(f'rules[{i}] 必须是对象')
        color = rule.get('color')
        if not isinstance(color, str) or not _HEX_COLOR_RE.match(color.strip()):
            raise HighlightError(f'rules[{i}].color 必须是 #rrggbb 格式')
        keywords = rule.get('keywords')
        if not isinstance(keywords, list) or not all(isinstance(k, str) for k in keywords):
            raise HighlightError(f'rules[{i}].keywords 必须是字符串数组')
        if len(keywords) > HIGHLIGHT_MAX_KEYWORDS:
            raise HighlightError(f'rules[{i}] 关键词最多 {HIGHLIGHT_MAX_KEYWORDS} 个')
        cleaned: list[str] = []
        for raw in keywords:
            word = raw.strip()
            if not word:
                continue
            if len(word) > HIGHLIGHT_MAX_KEYWORD_LEN:
                raise HighlightError(
                    f'rules[{i}] 存在超过 {HIGHLIGHT_MAX_KEYWORD_LEN} 字的关键词'
                )
            fold = word.casefold()
            if fold in seen:
                continue
            seen.add(fold)
            cleaned.append(word)
        if cleaned:
            result.append({'color': color.strip().lower(), 'keywords': cleaned})
    return result


# ── 子代理模型列表 ──────────────────────────────────────────
# namespace='subagent', key='models' →
#     [{'model': str, 'note': str, 'effort': str | None}, ...]
# 数组顺序即主代理 system「# 子代理模型」块中的展示顺序；note 是用户写给主模型的
# 选用说明（主模型据此为 read / work 子代理挑选模型）。effort 为 None 表示沿用
# 主代理推理强度；fork 子代理永远沿用主代理的模型与强度（部分供应商把推理强度
# 纳入缓存键，换强度会让继承来的前缀缓存全部失效）。
SUBAGENT_NAMESPACE = 'subagent'
SUBAGENT_MODELS_KEY = 'models'
SUBAGENT_MAX_MODELS = 12
SUBAGENT_MAX_NOTE_LEN = 500
SUBAGENT_MAX_MODEL_ID_LEN = 200
# 子代理设置中的显式覆盖仅开放原生推理档位；不覆盖时可以继承 Ultra。
SUBAGENT_EFFORTS: tuple[str, ...] = tuple(NATIVE_EFFORTS)


class SubagentSettingsError(ValueError):
    """子代理模型列表不合法（由 API 层转 400）。"""


def normalize_subagent_models(models: Any) -> list[dict[str, Any]]:
    """校验并归一化子代理模型列表；非法输入抛 SubagentSettingsError。

    - model / note 去首尾空白，note 内部空白（含换行）折叠为单个空格——它会以
      单行列表项写入主代理 system，换行会破坏列表结构；
    - effort 空串 / None 统一为 None（沿用主代理），否则必须是原生强度档位；
    - 同一模型只能出现一次（重复条目会让主模型面对两条互相矛盾的说明）。

    只做结构校验；模型是否存在由 API 层结合模型源与允许清单校验。
    """
    if not isinstance(models, list):
        raise SubagentSettingsError('字段 "models" 必须是数组')
    if len(models) > SUBAGENT_MAX_MODELS:
        raise SubagentSettingsError(f'子代理模型最多 {SUBAGENT_MAX_MODELS} 个')
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for i, item in enumerate(models):
        if not isinstance(item, dict):
            raise SubagentSettingsError(f'models[{i}] 必须是对象')
        model = item.get('model')
        if not isinstance(model, str) or not model.strip():
            raise SubagentSettingsError(f'models[{i}].model 必须是非空字符串')
        model = model.strip()
        if len(model) > SUBAGENT_MAX_MODEL_ID_LEN:
            raise SubagentSettingsError(f'models[{i}].model 过长')
        note = item.get('note')
        if not isinstance(note, str) or not note.strip():
            raise SubagentSettingsError(
                f'models[{i}].note 不能为空：说明是主模型选择子代理模型的依据'
            )
        note = ' '.join(note.split())
        if len(note) > SUBAGENT_MAX_NOTE_LEN:
            raise SubagentSettingsError(
                f'models[{i}].note 不能超过 {SUBAGENT_MAX_NOTE_LEN} 字'
            )
        effort = item.get('effort')
        if effort is None or effort == '':
            effort = None
        elif not isinstance(effort, str) or effort not in SUBAGENT_EFFORTS:
            raise SubagentSettingsError(
                f'models[{i}].effort 必须是 {"/".join(SUBAGENT_EFFORTS)} 之一，'
                '或留空沿用主代理'
            )
        if model in seen:
            raise SubagentSettingsError(f'模型 {model} 重复出现，每个模型只能配置一条说明')
        seen.add(model)
        result.append({'model': model, 'note': note, 'effort': effort})
    return result


_FILE_NAMESPACES = (PERSONALIZATION_NAMESPACE, HIGHLIGHT_NAMESPACE, SUBAGENT_NAMESPACE)


def _validate_config(namespace: str, data: dict[str, Any]) -> None:
    if namespace == PERSONALIZATION_NAMESPACE:
        for key, value in data.items():
            if key not in DEFAULT_PERSONALIZATION or not _valid_preference(key, value):
                raise ConfigError('个性化配置字段无效')
    else:
        key, normalize, fields = (
            ('rules', normalize_highlight_rules, {'color', 'keywords'})
            if namespace == HIGHLIGHT_NAMESPACE else
            (SUBAGENT_MODELS_KEY, normalize_subagent_models, {'model', 'note', 'effort'})
        )
        if set(data) != {key}:
            raise ConfigError('配置字段无效')
        normalize(data[key])
        if any(set(item) - fields for item in data[key]):
            raise ConfigError('配置含未知字段')


class SettingsStore:
    """SQLite 设置库，可显式指定三类非权限设置的文件资产根目录。"""

    @storage_init('settings')
    def __init__(self, path: str | os.PathLike | None = None, *,
                 asset_root: str | os.PathLike | None = None) -> None:
        """创建存储。

        Args:
            path: SQLite 数据库文件路径；None 时与会话库同文件
                （`server/conversations.db`，与本模块同目录）。
            asset_root: 显式启用文件配置；None 时仍全部使用 SQLite。
        """
        self.asset_root = Path(asset_root).resolve() if asset_root is not None else None
        self._path = Path(path) if path else Path(__file__).resolve().parent / 'conversations.db'
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._engine = create_engine(
            f'sqlite:///{self._path}',
            connect_args={'check_same_thread': False},
        )

        @listens_for(self._engine, 'connect')
        def _set_sqlite_pragma(dbapi_conn, _record):  # noqa: ANN001
            cur = dbapi_conn.cursor()
            try:
                cur.execute('PRAGMA foreign_keys=ON')
                cur.execute('PRAGMA busy_timeout=5000')
            finally:
                cur.close()

        with self._engine.begin() as conn:
            conn.execute(text('PRAGMA journal_mode=WAL'))
        # 与 ConversationStore 共用同一份 metadata：重复 create_all 幂等，
        # 谁先启动都能保证 app_settings 表存在（旧库自动补表）。
        db.metadata.create_all(self._engine)
        self._Session = sessionmaker(bind=self._engine, expire_on_commit=False)
        self._lock = threading.Lock()

    def _file_read(self, namespace: str) -> dict[str, Any]:
        assert self.asset_root is not None
        try:
            with asset_lock(self.asset_root):
                return read_config(self.asset_root, namespace)
        except (ConfigError, OSError) as exc:
            _fallback(namespace, 'read_failed', exc=exc)
            return {}

    def _file_patch(self, namespace: str, changes: dict[str, Any]) -> dict[str, Any]:
        assert self.asset_root is not None
        with asset_lock(self.asset_root):
            try:
                data = read_config(self.asset_root, namespace)
                if data:
                    _validate_config(namespace, data)
            except ValueError as exc:
                # 复用各设置路由已有的异常边界，不把损坏的文件内容回显给客户端。
                error = {PERSONALIZATION_NAMESPACE: PersonalizationError,
                         HIGHLIGHT_NAMESPACE: HighlightError,
                         SUBAGENT_NAMESPACE: SubagentSettingsError}[namespace]
                raise error(f'{namespace} 配置损坏或版本不兼容，拒绝覆盖') from exc
            data.update(changes)
            _validate_config(namespace, data)
            write_config(self.asset_root, namespace, data)
            return data

    # ---------- 通用 KV ----------

    def get(self, namespace: str, key: str = '', default: Any = None) -> Any:
        """读取一条设置（反序列化后的 JSON）；不存在返回 default。"""
        if self.asset_root is not None and namespace in _FILE_NAMESPACES:
            return self._file_read(namespace).get(key, default)
        with StorageTransaction('settings_get'), self._Session() as s:
            row = s.execute(
                select(AppSetting).where(
                    AppSetting.namespace == namespace,
                    AppSetting.key == key,
                )
            ).scalar_one_or_none()
        if row is None:
            return default
        try:
            return json.loads(row.value)
        except (TypeError, ValueError) as exc:
            _fallback('setting', 'invalid_json', exc=exc)
            return default

    def set(self, namespace: str, key: str, value: Any) -> None:
        """写入 / 覆盖一条设置（自动序列化为 JSON 文本，行级事务）。"""
        try:
            raw = json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            storage_event('storage.settings.skipped', level='WARNING', reason='serialization_failed', exc=exc)
            return
        if self.asset_root is not None and namespace in _FILE_NAMESPACES:
            self._file_patch(namespace, {key: json.loads(raw)})
            return
        with StorageTransaction('settings_set') as tx, self._lock, self._Session() as s:
            row = s.execute(
                select(AppSetting).where(
                    AppSetting.namespace == namespace,
                    AppSetting.key == key,
                )
            ).scalar_one_or_none()
            now = time.time()
            if row is None:
                s.add(AppSetting(namespace=namespace, key=key, value=raw, updated_at=now))
            else:
                row.value = raw
                row.updated_at = now
            tx.commit(s)

    # ---------- 实例级个性化 ----------

    def get_personalization(self) -> dict[str, Any]:
        """一次查询完整集合；缺失、损坏或非法值逐字段回退默认。"""
        if self.asset_root is not None:
            data = self._file_read(PERSONALIZATION_NAMESPACE)
            return _personalization_from_rows((k, json.dumps(v)) for k, v in data.items())
        with StorageTransaction('personalization_get'), self._engine.connect() as conn:
            rows = conn.execute(
                select(AppSetting.key, AppSetting.value).where(
                    AppSetting.namespace == PERSONALIZATION_NAMESPACE
                )
            ).all()
        return _personalization_from_rows(rows)

    def patch_personalization(self, changes: Any) -> dict[str, Any]:
        """严格校验后按字段原子 upsert，返回事务内的完整快照。"""
        if not isinstance(changes, dict):
            raise PersonalizationError('请求体必须是 JSON 对象')
        for key, value in changes.items():
            if key not in DEFAULT_PERSONALIZATION:
                raise PersonalizationError(f'未知的个性化字段：{key}')
            if not _valid_preference(key, value):
                raise PersonalizationError(f'字段 "{key}" 的值无效')
        if not changes:
            return self.get_personalization()
        if self.asset_root is not None:
            patch = dict(changes)
            if 'brand_name' in patch:
                patch['brand_name'] = patch['brand_name'].strip()
            data = self._file_patch(PERSONALIZATION_NAMESPACE, patch)
            return _personalization_from_rows((k, json.dumps(v)) for k, v in data.items())
        now = time.time()
        with StorageTransaction('personalization_patch'), self._engine.begin() as conn:
            for key, value in changes.items():
                if key == 'brand_name':
                    value = value.strip()
                stmt = sqlite_insert(AppSetting).values(
                    namespace=PERSONALIZATION_NAMESPACE, key=key,
                    value=json.dumps(value, ensure_ascii=False), updated_at=now,
                )
                conn.execute(stmt.on_conflict_do_update(
                    index_elements=['namespace', 'key'],
                    set_={'value': stmt.excluded.value, 'updated_at': stmt.excluded.updated_at},
                ))
            rows = conn.execute(
                select(AppSetting.key, AppSetting.value).where(
                    AppSetting.namespace == PERSONALIZATION_NAMESPACE
                )
            ).all()
            result = _personalization_from_rows(rows)
        return result

    # ---------- 权限授予机制 ----------

    def get_permission(self) -> dict[str, Any]:
        """读取当前权限策略；缺失 / 非法值一律回退为「每次询问」。"""
        mode = self.get(PERMISSION_NAMESPACE, 'mode', DEFAULT_PERMISSION['mode'])
        if mode not in PERMISSION_MODES:
            _fallback('permission', 'invalid_mode')
            mode = DEFAULT_PERMISSION['mode']
        model = self.get(PERMISSION_NAMESPACE, 'approval_model', '')
        if not isinstance(model, str):
            _fallback('permission', 'invalid_approval_model')
            model = ''
        return {'mode': mode, 'approval_model': model}

    def set_permission(self, mode: str, approval_model: str = '') -> dict[str, Any]:
        """写入权限策略；mode 非法时抛 ValueError（由 API 层转 400）。"""
        if mode not in PERMISSION_MODES:
            raise ValueError(f'未知的权限模式：{mode!r}')
        self.set(PERMISSION_NAMESPACE, 'mode', mode)
        self.set(PERMISSION_NAMESPACE, 'approval_model', approval_model or '')
        return self.get_permission()

    # ---------- 思维链关键词高亮 ----------

    def get_highlight(self) -> list[dict[str, Any]]:
        """读取高亮规则；未配置 / 数据损坏一律返回空列表（默认不预置关键词）。"""
        raw = self.get(HIGHLIGHT_NAMESPACE, 'rules', [])
        try:
            return normalize_highlight_rules(raw)
        except HighlightError:
            _fallback('highlight', 'invalid_rules')
            return []

    def set_highlight(self, rules: Any) -> list[dict[str, Any]]:
        """校验并写入高亮规则，返回归一化后的结果；非法输入抛 HighlightError。"""
        normalized = normalize_highlight_rules(rules)
        self.set(HIGHLIGHT_NAMESPACE, 'rules', normalized)
        return normalized

    # ---------- 子代理模型列表 ----------

    def get_subagent_models(self) -> list[dict[str, Any]]:
        """读取子代理模型列表；未配置 / 数据损坏一律返回空列表（只允许沿用主模型）。"""
        raw = self.get(SUBAGENT_NAMESPACE, SUBAGENT_MODELS_KEY, [])
        try:
            return normalize_subagent_models(raw)
        except SubagentSettingsError:
            _fallback('subagent', 'invalid_models')
            return []

    def set_subagent_models(self, models: Any) -> list[dict[str, Any]]:
        """校验并整体覆盖子代理模型列表；非法输入抛 SubagentSettingsError。"""
        normalized = normalize_subagent_models(models)
        self.set(SUBAGENT_NAMESPACE, SUBAGENT_MODELS_KEY, normalized)
        return normalized


# ── 进程级默认实例（与 model_sources 的默认仓库同一套路） ──
# 引擎在工具执行时刻通过 get_default_settings_store() 读取最新策略；
# create_app 会用本次应用真正使用的实例覆盖（测试可注入临时库隔离）。
_default_settings_store: SettingsStore | None = None
_default_lock = threading.Lock()
_context_settings_store: ContextVar[SettingsStore | None] = ContextVar(
    'settings_store',
    default=None,
)


@contextmanager
def use_settings_store(store: SettingsStore) -> Iterator[SettingsStore]:
    """在当前请求/执行上下文中绑定设置仓库，不改写进程级默认值。"""
    token = _context_settings_store.set(store)
    try:
        yield store
    finally:
        _context_settings_store.reset(token)


def get_default_settings_store() -> SettingsStore:
    """优先返回执行上下文/app Store，否则惰性创建进程级默认值。"""
    contextual = _context_settings_store.get()
    if contextual is not None:
        return contextual
    try:
        from flask import current_app, has_app_context

        if has_app_context() and 'SETTINGS_STORE' in current_app.config:
            return current_app.config['SETTINGS_STORE']
    except (ImportError, RuntimeError):
        pass
    global _default_settings_store
    if _default_settings_store is None:
        with _default_lock:
            if _default_settings_store is None:
                _default_settings_store = SettingsStore()
    return _default_settings_store


def set_default_settings_store(store: SettingsStore) -> None:
    """覆盖进程级默认设置存储（create_app / 测试注入）。"""
    global _default_settings_store
    _default_settings_store = store


def current_permission() -> dict[str, Any]:
    """读取当前权限策略；任何异常都降级为默认「每次询问」。

    引擎在每次权限授权类工具调用前调用本函数：数据库不可用时绝不能让
    对话直接崩溃，也绝不能静默放行——一律退回人工确认。
    """
    try:
        return get_default_settings_store().get_permission()
    except Exception as exc:
        _fallback('permission', 'read_failed', exc=exc)
        return dict(DEFAULT_PERMISSION)


def current_subagent_models() -> list[dict[str, Any]]:
    """读取当前子代理模型列表；任何异常都降级为空列表。

    引擎在每次请求准备 Prompt 时调用：设置库不可用不应让对话失败，
    最坏情况只是主模型看不到可选列表、子代理沿用主模型。
    """
    try:
        return get_default_settings_store().get_subagent_models()
    except Exception as exc:
        _fallback('subagent', 'read_failed', exc=exc)
        return []
