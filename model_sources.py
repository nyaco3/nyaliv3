"""用户可管理的连接源与模型存储。

运行时配置使用 SQLite v9 两级结构：``model_connections`` 保存上游连接、代理与凭据，
``models`` 保存模型及多模态能力。公开序列化保持旧版扁平模型契约，API Key 永不回显。
每次查询使用独立连接，适配 Flask 多线程与 CLI；WAL + busy_timeout 降低读写争用。
"""

from __future__ import annotations

import math
import re
import sqlite3
import threading
import time
import unicodedata
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlparse, urlsplit, urlunsplit

from model_proxy import normalize_proxy
from observability import emit

# 协议后缀：endpoint 现在只保存基础地址，完整请求地址由 api_type 推导。
ENDPOINT_SUFFIXES = ('/chat/completions', '/responses')
API_TYPE_SUFFIX = {'completion': '/chat/completions', 'responses': '/responses'}

VALID_API_TYPES = frozenset({'completion', 'responses'})
VALID_REASONING_PROFILES = frozenset({'none', 'deepseek', 'openai'})
MODEL_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$')
PRICE_KEYS = ('hit', 'miss', 'out', 'write')
ZERO_PRICE = {key: 0.0 for key in PRICE_KEYS}
SCHEMA_VERSION = 9
INPUT_CAPABILITIES = ('supports_file_api', 'supports_audio', 'supports_video')
MAX_BATCH_MODELS = 50
MAX_OUTPUT_TOKENS_LIMIT = 1_000_000


def strip_endpoint_suffix(endpoint: str) -> str:
    """去掉 endpoint 路径末尾的 ``/chat/completions`` 或 ``/responses``（含末尾 ``/``）。

    幂等；保留 scheme/host/前缀路径/查询串。无后缀的地址只会被去掉末尾 ``/``。
    """
    text = str(endpoint or '').strip()
    parts = urlsplit(text)
    path = parts.path.rstrip('/')
    lowered = path.lower()
    for suffix in ENDPOINT_SUFFIXES:
        if lowered.endswith(suffix):
            path = path[:-len(suffix)].rstrip('/')
            break
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))


def build_endpoint(endpoint: str, api_type: str) -> str:
    """按协议把基础地址（或旧版带后缀地址）拼成完整请求地址。"""
    suffix = API_TYPE_SUFFIX.get(api_type, '/chat/completions')
    parts = urlsplit(strip_endpoint_suffix(endpoint))
    return urlunsplit((
        parts.scheme, parts.netloc, parts.path + suffix, parts.query, parts.fragment,
    ))


def models_endpoint(endpoint: str) -> str:
    """基础地址 → ``{base}/models`` 列表地址。"""
    parts = urlsplit(strip_endpoint_suffix(endpoint))
    return urlunsplit((
        parts.scheme, parts.netloc, parts.path + '/models', parts.query, parts.fragment,
    ))


class ModelSourceError(ValueError):
    """模型或连接源字段、状态不合法。"""


def validate_proxy(fields, saved=None):
    try:
        return normalize_proxy(fields, saved)
    except ValueError as exc:
        raise ModelSourceError(str(exc)) from None


class ModelSourceExistsError(ModelSourceError):
    """模型 ID 或连接源已存在。"""


class ModelSourceNotEmptyError(ModelSourceError):
    """连接源仍含模型，不能按 restrict 语义删除。"""


class UnknownModelError(LookupError):
    """运行时找不到指定模型。"""


class UnknownModelSourceError(LookupError):
    """找不到指定连接源。"""


def _observe_change(change):
    """只在写方法退出事务后记录结果；模型 ID 也可能包含账号别名。"""
    @wraps(change)
    def observed(*args, **kwargs):
        try:
            result = change(*args, **kwargs)
        except Exception as exc:
            emit('model_source.failed', level='WARNING', operation=change.__name__, exc=exc)
            raise
        emit('model_source.completed', operation=change.__name__,
             status='not_found' if result is False else 'ok')
        return result
    return observed


class ModelSourceStore:
    """SQLite 模型仓库；兼容旧扁平接口并提供连接源分组接口。"""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else Path(__file__).resolve().parent / 'server' / 'model_sources.db'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_lock = threading.Lock()
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA busy_timeout=5000')
        conn.execute('PRAGMA foreign_keys=ON')
        return conn

    @staticmethod
    def _create_v3_tables(conn: sqlite3.Connection) -> None:
        conn.execute('''
            CREATE TABLE model_connections (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                endpoint TEXT NOT NULL,
                api_type TEXT NOT NULL CHECK(api_type IN ('completion', 'responses')),
                api_key TEXT NOT NULL DEFAULT '',
                reasoning_revision TEXT NOT NULL DEFAULT '',
                provider TEXT NOT NULL DEFAULT 'custom',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                UNIQUE(endpoint, api_type, api_key, provider)
            )
        ''')
        conn.execute('''
            CREATE TABLE models (
                id TEXT PRIMARY KEY,
                api_model TEXT NOT NULL,
                display_name TEXT NOT NULL,
                context INTEGER NOT NULL CHECK(context > 0),
                supports_vision INTEGER NOT NULL DEFAULT 1
                    CHECK(supports_vision IN (0, 1)),
                supports_image_generation INTEGER NOT NULL DEFAULT 0
                    CHECK(supports_image_generation IN (0, 1)),
                reasoning_profile TEXT NOT NULL DEFAULT 'none'
                    CHECK(reasoning_profile IN ('none', 'deepseek', 'openai')),
                reasoning_compatibility_group TEXT NOT NULL DEFAULT '',
                price_hit REAL,
                price_miss REAL,
                price_out REAL,
                price_write REAL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                connection_id INTEGER NOT NULL
                    REFERENCES model_connections(id) ON DELETE CASCADE,
                max_output_tokens INTEGER
                    CHECK(max_output_tokens IS NULL OR max_output_tokens > 0)
            )
        ''')
        conn.execute('CREATE INDEX models_connection_id_idx ON models(connection_id)')

    @staticmethod
    def _create_legacy_compat_view(conn: sqlite3.Connection) -> None:
        """为尚未重启的 v1 进程保留扁平读写接口，不重复存储连接凭据。"""
        conn.execute('DROP TRIGGER IF EXISTS model_sources_compat_insert')
        conn.execute('DROP TRIGGER IF EXISTS model_sources_compat_delete')
        conn.execute('DROP VIEW IF EXISTS model_sources')
        conn.execute('''
            CREATE VIEW model_sources AS
            SELECT m.id, m.api_model, m.display_name, c.provider, c.endpoint,
                   c.api_type, c.api_key, m.context, m.supports_vision,
                   m.supports_image_generation, m.reasoning_profile,
                   m.price_hit, m.price_miss, m.price_out, m.price_write,
                   m.created_at, m.updated_at,
                   m.supports_file_api, m.supports_audio, m.supports_video
            FROM models AS m
            JOIN model_connections AS c ON c.id = m.connection_id
        ''')
        conn.execute('''
            CREATE TRIGGER model_sources_compat_insert
            INSTEAD OF INSERT ON model_sources
            BEGIN
                SELECT CASE
                    WHEN NEW.api_type != 'responses' AND
                         (NEW.supports_file_api OR NEW.supports_audio OR NEW.supports_video)
                    THEN RAISE(ABORT, 'File API、音频输入和视频输入仅支持 responses')
                    WHEN NEW.supports_video AND NOT COALESCE(NEW.supports_file_api, 0)
                    THEN RAISE(ABORT, '视频输入需要启用 File API')
                END;
                INSERT OR IGNORE INTO model_connections (
                    name, endpoint, api_type, api_key, provider, created_at, updated_at
                ) VALUES (
                    COALESCE(NULLIF(NEW.provider, ''), 'custom'),
                    NEW.endpoint, NEW.api_type, COALESCE(NEW.api_key, ''),
                    COALESCE(NULLIF(NEW.provider, ''), 'custom'),
                    NEW.created_at, NEW.updated_at
                );
                UPDATE model_connections
                SET updated_at = MAX(updated_at, NEW.updated_at)
                WHERE endpoint = NEW.endpoint
                  AND api_type = NEW.api_type
                  AND api_key = COALESCE(NEW.api_key, '')
                  AND provider = COALESCE(NULLIF(NEW.provider, ''), 'custom');
                INSERT INTO models (
                    id, api_model, display_name, context, supports_vision,
                    supports_image_generation, supports_file_api, supports_audio,
                    supports_video, reasoning_profile,
                    price_hit, price_miss, price_out, price_write,
                    created_at, updated_at, connection_id
                ) VALUES (
                    NEW.id, NEW.api_model, NEW.display_name, NEW.context,
                    COALESCE(NEW.supports_vision, 1),
                    COALESCE(NEW.supports_image_generation, 0),
                    COALESCE(NEW.supports_file_api, 0), COALESCE(NEW.supports_audio, 0),
                    COALESCE(NEW.supports_video, 0),
                    NEW.reasoning_profile, NEW.price_hit, NEW.price_miss,
                    NEW.price_out, NEW.price_write, NEW.created_at, NEW.updated_at,
                    (SELECT id FROM model_connections
                     WHERE endpoint = NEW.endpoint
                       AND api_type = NEW.api_type
                       AND api_key = COALESCE(NEW.api_key, '')
                       AND provider = COALESCE(NULLIF(NEW.provider, ''), 'custom'))
                );
            END
        ''')
        conn.execute('''
            CREATE TRIGGER model_sources_compat_delete
            INSTEAD OF DELETE ON model_sources
            BEGIN
                UPDATE model_connections
                SET updated_at = CAST(strftime('%s', 'now') AS REAL)
                WHERE id = (SELECT connection_id FROM models WHERE id = OLD.id);
                DELETE FROM models WHERE id = OLD.id;
            END
        ''')

    @staticmethod
    def _default_supports_vision(model_id: str, api_model: str) -> bool:
        """旧模型迁移默认值：DeepSeek V4 Flash/Pro 无视觉，其余均支持。"""
        names = (str(model_id or '').lower(), str(api_model or '').lower())
        return not any(
            name.startswith(('deepseek-v4-flash', 'deepseek-v4-pro'))
            for name in names
        )

    @staticmethod
    def _default_supports_image_generation(model_id: str, api_model: str) -> bool:
        """仅回填已通过流式 Responses API 验证的 Luna。"""
        return any(
            str(name or '').lower() == 'gpt-5.6-luna'
            for name in (model_id, api_model)
        )

    @staticmethod
    def _connection_name_from_endpoint(endpoint: str, provider: str = 'custom') -> str:
        parsed = urlparse(endpoint)
        return parsed.netloc or provider.strip() or 'custom'

    def _migrate_legacy(self, conn: sqlite3.Connection) -> None:
        """在调用方事务中把旧 ``model_sources`` 单表分组迁移至 v3。"""
        old_rows = conn.execute(
            'SELECT * FROM model_sources ORDER BY created_at, id'
        ).fetchall()
        old_count = len(old_rows)
        self._create_v3_tables(conn)

        connections: dict[tuple[str, str, str, str], int] = {}
        grouped_times: dict[tuple[str, str, str, str], tuple[float, float]] = {}
        for row in old_rows:
            key = (row['endpoint'], row['api_type'], row['api_key'], row['provider'])
            created_at = float(row['created_at'])
            updated_at = float(row['updated_at'])
            if key not in grouped_times:
                grouped_times[key] = (created_at, updated_at)
            else:
                first, last = grouped_times[key]
                grouped_times[key] = (min(first, created_at), max(last, updated_at))

        for key, (created_at, updated_at) in grouped_times.items():
            endpoint, api_type, api_key, provider = key
            cursor = conn.execute('''
                INSERT INTO model_connections (
                    name, endpoint, api_type, api_key, provider, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ''', (
                self._connection_name_from_endpoint(endpoint, provider), endpoint,
                api_type, api_key, provider, created_at, updated_at,
            ))
            connections[key] = int(cursor.lastrowid)

        for row in old_rows:
            key = (row['endpoint'], row['api_type'], row['api_key'], row['provider'])
            conn.execute('''
                INSERT INTO models (
                    id, api_model, display_name, context, supports_vision,
                    supports_image_generation, reasoning_profile,
                    price_hit, price_miss, price_out, price_write,
                    created_at, updated_at, connection_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                row['id'], row['api_model'], row['display_name'], row['context'],
                self._default_supports_vision(row['id'], row['api_model']),
                self._default_supports_image_generation(row['id'], row['api_model']),
                row['reasoning_profile'], row['price_hit'], row['price_miss'],
                row['price_out'], row['price_write'], row['created_at'],
                row['updated_at'], connections[key],
            ))

        migrated_count = int(conn.execute('SELECT COUNT(*) FROM models').fetchone()[0])
        if migrated_count != old_count:
            raise RuntimeError(
                f'模型源迁移数量校验失败：旧表 {old_count}，新表 {migrated_count}'
            )
        conn.execute('DROP TABLE model_sources')

    @staticmethod
    def _migrate_v2_to_v3(conn: sqlite3.Connection) -> None:
        """为 v2 ``models`` 表补充视觉能力列，并按内置模型规则回填。"""
        columns = {
            row['name'] for row in conn.execute('PRAGMA table_info(models)').fetchall()
        }
        if 'supports_vision' in columns:
            return
        conn.execute('''
            ALTER TABLE models
            ADD COLUMN supports_vision INTEGER NOT NULL DEFAULT 1
                CHECK(supports_vision IN (0, 1))
        ''')
        conn.execute('''
            UPDATE models SET supports_vision = 0
            WHERE lower(id) LIKE 'deepseek-v4-flash%'
               OR lower(api_model) LIKE 'deepseek-v4-flash%'
               OR lower(id) LIKE 'deepseek-v4-pro%'
               OR lower(api_model) LIKE 'deepseek-v4-pro%'
        ''')

    @staticmethod
    def _migrate_v3_to_v4(conn: sqlite3.Connection) -> None:
        """补充图片生成能力列，并只为已验证的 Luna 回填。"""
        columns = {
            row['name'] for row in conn.execute('PRAGMA table_info(models)').fetchall()
        }
        if 'supports_image_generation' in columns:
            return
        conn.execute('''
            ALTER TABLE models
            ADD COLUMN supports_image_generation INTEGER NOT NULL DEFAULT 0
                CHECK(supports_image_generation IN (0, 1))
        ''')
        conn.execute('''
            UPDATE models SET supports_image_generation = 1
            WHERE lower(id) = 'gpt-5.6-luna'
               OR lower(api_model) = 'gpt-5.6-luna'
        ''')

    @staticmethod
    def _migrate_v4_to_v5(conn: sqlite3.Connection) -> None:
        """补充单次输出上限列；NULL = 不显式下发，沿用上游/代理默认值。"""
        columns = {
            row['name'] for row in conn.execute('PRAGMA table_info(models)').fetchall()
        }
        if 'max_output_tokens' in columns:
            return
        conn.execute('''
            ALTER TABLE models
            ADD COLUMN max_output_tokens INTEGER
                CHECK(max_output_tokens IS NULL OR max_output_tokens > 0)
        ''')

    @staticmethod
    def _migrate_v5_to_v6(conn: sqlite3.Connection) -> None:
        """幂等补充兼容组和连接版本；旧模型不自动加入任何兼容组。"""
        model_columns = {
            row['name'] for row in conn.execute('PRAGMA table_info(models)').fetchall()
        }
        if 'reasoning_compatibility_group' not in model_columns:
            conn.execute('''
                ALTER TABLE models
                ADD COLUMN reasoning_compatibility_group TEXT NOT NULL DEFAULT ''
            ''')
        connection_columns = {
            row['name'] for row in conn.execute('PRAGMA table_info(model_connections)').fetchall()
        }
        if 'reasoning_revision' not in connection_columns:
            conn.execute('''
                ALTER TABLE model_connections
                ADD COLUMN reasoning_revision TEXT NOT NULL DEFAULT ''
            ''')
        rows = conn.execute('''
            SELECT id FROM model_connections
            WHERE reasoning_revision IS NULL OR reasoning_revision = ''
        ''').fetchall()
        for row in rows:
            conn.execute(
                'UPDATE model_connections SET reasoning_revision = ? WHERE id = ?',
                (uuid.uuid4().hex, row['id']),
            )
        # SQL 原生随机 UUIDv4：兼容旧进程/扁平 view 新建连接的路径，
        # 不依赖每个连接注册 Python UDF；正常复用已有连接不会改变版本。
        conn.execute('DROP TRIGGER IF EXISTS model_connections_reasoning_revision_insert')
        conn.execute('''
            CREATE TRIGGER model_connections_reasoning_revision_insert
            AFTER INSERT ON model_connections
            WHEN NEW.reasoning_revision = ''
            BEGIN
                UPDATE model_connections
                SET reasoning_revision = lower(
                    hex(randomblob(6)) || '4' || substr(hex(randomblob(2)), 2)
                    || substr('89ab', (random() & 3) + 1, 1)
                    || substr(hex(randomblob(8)), 2)
                )
                WHERE id = NEW.id;
            END
        ''')

    @staticmethod
    def _migrate_v6_to_v7(conn: sqlite3.Connection) -> None:
        """新库和旧库共用；逐列补齐，保留已有配置。"""
        columns = {row['name'] for row in conn.execute('PRAGMA table_info(models)')}
        for field in INPUT_CAPABILITIES:
            if field not in columns:
                conn.execute(f'''
                    ALTER TABLE models ADD COLUMN {field} INTEGER NOT NULL DEFAULT 0
                        CHECK({field} IN (0, 1))
                ''')

    @staticmethod
    def _normalize_endpoints(conn: sqlite3.Connection) -> int:
        """幂等：把全部连接的 endpoint 去掉协议后缀，返回改写条数。

        若去后缀后与另一条连接的 ``(endpoint, api_type, api_key, provider)`` 冲突，
        跳过该条保持原值——运行时拼接对带/不带后缀结果一致，不影响使用。
        """
        rows = conn.execute(
            'SELECT id, endpoint, api_type, api_key, provider FROM model_connections ORDER BY id'
        ).fetchall()
        taken = {
            (r['endpoint'], r['api_type'], r['api_key'], r['provider']): int(r['id'])
            for r in rows
        }
        changed = 0
        for r in rows:
            new = strip_endpoint_suffix(r['endpoint'])
            if new == r['endpoint'] or not new:
                continue
            old_key = (r['endpoint'], r['api_type'], r['api_key'], r['provider'])
            new_key = (new, r['api_type'], r['api_key'], r['provider'])
            if new_key in taken and taken[new_key] != int(r['id']):
                continue
            conn.execute(
                'UPDATE model_connections SET endpoint = ? WHERE id = ?', (new, r['id'])
            )
            taken.pop(old_key, None)
            taken[new_key] = int(r['id'])
            changed += 1
        return changed

    @_observe_change
    def _initialize(self) -> None:
        with self._init_lock:
            conn = self._connect()
            try:
                conn.execute('PRAGMA journal_mode=WAL')
                conn.execute('BEGIN IMMEDIATE')
                table_names = {
                    row['name'] for row in conn.execute('''
                        SELECT name FROM sqlite_master
                        WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
                    ''').fetchall()
                }
                if not table_names:
                    self._create_v3_tables(conn)
                elif table_names == {'model_sources'}:
                    self._migrate_legacy(conn)
                elif table_names != {'model_connections', 'models'}:
                    raise RuntimeError(
                        '模型源数据库结构不受支持：' + ', '.join(sorted(table_names))
                    )
                else:
                    self._migrate_v2_to_v3(conn)
                    self._migrate_v3_to_v4(conn)
                    self._migrate_v4_to_v5(conn)
                self._migrate_v5_to_v6(conn)
                self._migrate_v6_to_v7(conn)
                # v8：新旧连接都默认不采纳上游返回的缓存键；同步目录不重置偏好。
                if 'cache_key_override' not in {r['name'] for r in conn.execute('PRAGMA table_info(model_connections)')}:
                    conn.execute('''ALTER TABLE model_connections ADD COLUMN
                        cache_key_override INTEGER NOT NULL DEFAULT 0 CHECK(cache_key_override IN (0,1))''')
                columns = {r['name'] for r in conn.execute('PRAGMA table_info(model_connections)')}
                if 'proxy_mode' not in columns:
                    conn.execute('''ALTER TABLE model_connections ADD COLUMN proxy_mode TEXT
                        NOT NULL DEFAULT 'system' CHECK(proxy_mode IN ('system','direct','custom'))''')
                if 'proxy_url' not in columns:
                    conn.execute("ALTER TABLE model_connections ADD COLUMN proxy_url TEXT NOT NULL DEFAULT ''")
                # 每次启动都规整 endpoint（去协议后缀），幂等。
                # 仅规范存储形式，不是上游有效变更，不轮换 reasoning_revision。
                self._normalize_endpoints(conn)
                self._create_legacy_compat_view(conn)
                conn.execute(f'PRAGMA user_version={SCHEMA_VERSION}')
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    @staticmethod
    def _validate_connection(
        source: dict[str, Any], *, require_name: bool
    ) -> dict[str, Any]:
        name = source.get('name')
        if require_name:
            if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
                raise ModelSourceError('字段 "name" 必须是长度不超过 120 的非空字符串')
            name = name.strip()

        endpoint = source.get('endpoint')
        if not isinstance(endpoint, str) or len(endpoint.strip()) > 2048:
            raise ModelSourceError('字段 "endpoint" 必须是有效的 HTTP(S) URL')
        endpoint = endpoint.strip()
        parsed = urlparse(endpoint)
        if parsed.scheme not in ('http', 'https') or not parsed.netloc or parsed.username or parsed.password:
            raise ModelSourceError('字段 "endpoint" 必须是无内嵌凭据的 HTTP(S) URL')
        # 允许带 /chat/completions 或 /responses 后缀输入，入库统一去除。
        endpoint = strip_endpoint_suffix(endpoint)

        api_type = source.get('api_type')
        if api_type not in VALID_API_TYPES:
            raise ModelSourceError('字段 "api_type" 只能是 completion 或 responses')
        override = source.get('cache_key_override', False)
        if not isinstance(override, bool):
            raise ModelSourceError('字段 "cache_key_override" 必须是布尔值')
        if override and api_type != 'responses':
            raise ModelSourceError('只有 Responses 连接支持缓存键覆盖')
        api_key = source.get('api_key', '')
        if api_key is None:
            api_key = ''
        if not isinstance(api_key, str) or len(api_key) > 8192:
            raise ModelSourceError('字段 "api_key" 必须是长度不超过 8192 的字符串')

        provider = source.get('provider', 'custom')
        if not isinstance(provider, str) or not provider.strip() or len(provider.strip()) > 80:
            raise ModelSourceError('字段 "provider" 必须是长度不超过 80 的非空字符串')

        return {
            'name': name if require_name else None,
            'endpoint': endpoint,
            'api_type': api_type,
            'cache_key_override': override,
            'api_key': api_key,
            'provider': provider.strip(),
        }

    @staticmethod
    def _validate_model(
        source: dict[str, Any], *, api_type: str, migration: bool = False
    ) -> dict[str, Any]:
        model_id = source.get('id')
        if not isinstance(model_id, str) or not MODEL_ID_RE.fullmatch(model_id):
            raise ModelSourceError('字段 "id" 只能包含字母、数字及 . _ : / -，长度 1~128')

        api_model = source.get('api_model')
        if not isinstance(api_model, str) or not api_model.strip() or len(api_model.strip()) > 256:
            raise ModelSourceError('字段 "api_model" 必须是长度不超过 256 的非空字符串')

        display_name = source.get('display_name')
        if not isinstance(display_name, str) or not display_name.strip() or len(display_name.strip()) > 120:
            raise ModelSourceError('字段 "display_name" 必须是长度不超过 120 的非空字符串')

        context = source.get('context')
        if isinstance(context, bool) or not isinstance(context, int) or not 1 <= context <= 100_000_000:
            raise ModelSourceError('字段 "context" 必须是 1~100000000 的整数')

        supports_vision = source.get('supports_vision', True)
        if not isinstance(supports_vision, bool):
            raise ModelSourceError('字段 "supports_vision" 必须是布尔值')

        supports_image_generation = source.get('supports_image_generation', False)
        if not isinstance(supports_image_generation, bool):
            raise ModelSourceError('字段 "supports_image_generation" 必须是布尔值')
        if supports_image_generation and api_type != 'responses':
            raise ModelSourceError('图片生成仅支持 responses 类型模型')

        inputs = {key: source.get(key, False) for key in INPUT_CAPABILITIES}
        for key, enabled in inputs.items():
            if not isinstance(enabled, bool):
                raise ModelSourceError(f'字段 "{key}" 必须是布尔值')
            if enabled and api_type != 'responses':
                raise ModelSourceError(f'字段 "{key}" 仅支持 responses 类型模型')
        if inputs['supports_video'] and not inputs['supports_file_api']:
            raise ModelSourceError('视频输入需要启用 File API（supports_file_api）')
        max_output_tokens = source.get('max_output_tokens')
        if max_output_tokens is not None and (
            isinstance(max_output_tokens, bool)
            or not isinstance(max_output_tokens, int)
            or not 1 <= max_output_tokens <= MAX_OUTPUT_TOKENS_LIMIT
        ):
            raise ModelSourceError(
                f'字段 "max_output_tokens" 必须是 1~{MAX_OUTPUT_TOKENS_LIMIT} 的整数或 null'
            )

        default_profile = 'openai' if api_type == 'responses' else 'none'
        reasoning_profile = source.get('reasoning_profile', default_profile) if migration else default_profile
        if reasoning_profile not in VALID_REASONING_PROFILES:
            raise ModelSourceError('reasoning_profile 不合法')

        group = source.get('reasoning_compatibility_group', '')
        if (
            not isinstance(group, str)
            or any(unicodedata.category(ch) in ('Cc', 'Cf') for ch in group)
            or len(group.strip()) > 64
        ):
            raise ModelSourceError(
                '字段 "reasoning_compatibility_group" 必须是不含控制字符、'
                '长度不超过 64 的字符串'
            )
        group = group.strip()

        raw_price = source.get('price')
        price: dict[str, float] | None = None
        if raw_price is not None:
            if not isinstance(raw_price, dict):
                raise ModelSourceError('字段 "price" 必须是对象或 null')
            supplied = [raw_price.get(key) for key in PRICE_KEYS]
            if any(value not in (None, '') for value in supplied):
                price = {}
                for key in PRICE_KEYS:
                    value = raw_price.get(key, 0)
                    if value in (None, ''):
                        value = 0
                    if isinstance(value, bool) or not isinstance(value, (int, float)):
                        raise ModelSourceError(f'price.{key} 必须是非负数字')
                    value = float(value)
                    if not math.isfinite(value) or value < 0:
                        raise ModelSourceError(f'price.{key} 必须是非负有限数字')
                    price[key] = value

        return {
            'id': model_id,
            'api_model': api_model.strip(),
            'display_name': display_name.strip(),
            'context': context,
            'supports_vision': supports_vision,
            'supports_image_generation': supports_image_generation,
            **inputs,
            'reasoning_profile': reasoning_profile,
            'reasoning_compatibility_group': group,
            'max_output_tokens': max_output_tokens,
            'price': price,
        }

    @staticmethod
    def _validate_batch(
        models: Any, *, api_type: str, migration: bool = False
    ) -> list[dict[str, Any]]:
        if not isinstance(models, list) or not 1 <= len(models) <= MAX_BATCH_MODELS:
            raise ModelSourceError('字段 "models" 必须是包含 1~50 个模型的数组')
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for index, model in enumerate(models):
            if not isinstance(model, dict):
                raise ModelSourceError(f'models[{index}] 必须是对象')
            item = ModelSourceStore._validate_model(
                model, api_type=api_type, migration=migration
            )
            if item['id'] in seen:
                raise ModelSourceExistsError(f'批内模型 ID 重复：{item["id"]}')
            seen.add(item['id'])
            items.append(item)
        return items

    @staticmethod
    def validate(source: dict[str, Any], *, migration: bool = False) -> dict[str, Any]:
        """校验旧版扁平模型输入；返回兼容的规范化字典。"""
        connection_input = dict(source)
        if not migration:
            connection_input['provider'] = 'custom'
        connection = ModelSourceStore._validate_connection(
            connection_input, require_name=False
        )
        model = ModelSourceStore._validate_model(
            source, api_type=connection['api_type'], migration=migration
        )
        return {**model, **connection}

    @staticmethod
    def _row_to_internal(row: sqlite3.Row) -> dict[str, Any]:
        values = [row[f'price_{key}'] for key in PRICE_KEYS]
        price = None if all(value is None for value in values) else {
            key: float(row[f'price_{key}'] or 0) for key in PRICE_KEYS
        }
        is_chatgpt = row['provider'].startswith('chatgpt:')
        return {
            'id': row['id'],
            'api_model': row['api_model'],
            'display_name': row['display_name'],
            'provider': row['provider'],
            'endpoint': row['endpoint'],
            'api_type': row['api_type'],
            'api_key': row['api_key'],
            'proxy_mode': row['proxy_mode'], 'proxy_url': row['proxy_url'],
            'context': int(row['context']),
            'supports_vision': bool(row['supports_vision']),
            'supports_image_generation': bool(row['supports_image_generation']),
            **{key: not is_chatgpt and bool(row[key]) for key in INPUT_CAPABILITIES},
            'reasoning_profile': row['reasoning_profile'],
            'reasoning_compatibility_group': row['reasoning_compatibility_group'],
            'reasoning_revision': row['reasoning_revision'],
            'cache_key_override': bool(row['cache_key_override']),
            'max_output_tokens': (
                None if row['max_output_tokens'] is None else int(row['max_output_tokens'])
            ),
            'price': price,
            'created_at': float(row['created_at']),
            'updated_at': float(row['updated_at']),
            'source_id': int(row['source_id']),
            'source_name': row['source_name'],
        }

    @staticmethod
    def public(source: dict[str, Any]) -> dict[str, Any]:
        """旧版安全扁平视图：不包含 API Key 和内部推理配置。"""
        price = source.get('price')
        return {
            'id': source['id'],
            'api_model': source['api_model'],
            'display_name': source['display_name'],
            'provider': source['provider'],
            'endpoint': source['endpoint'],
            'api_type': source['api_type'],
            'context': source['context'],
            'supports_vision': bool(source.get('supports_vision', True)),
            'supports_image_generation': bool(source.get('supports_image_generation', False)),
            **{key: bool(source.get(key, False)) for key in INPUT_CAPABILITIES},
            'max_output_tokens': source.get('max_output_tokens'),
            'reasoning_compatibility_group': source.get('reasoning_compatibility_group', ''),
            'price': dict(price) if price is not None else None,
            'free': price is not None and all(float(value) == 0 for value in price.values()),
            'has_api_key': bool(source.get('api_key')),
            'created_at': source['created_at'],
            'updated_at': source['updated_at'],
            'source_id': source['source_id'],
            'source_name': source['source_name'],
        }

    @staticmethod
    def public_source(source: dict[str, Any]) -> dict[str, Any]:
        """连接源安全公开视图；嵌套模型继续使用兼容的扁平公开契约。"""
        return {
            'id': source['id'],
            'name': source['name'],
            'provider': source['provider'],
            'endpoint': source['endpoint'],
            'api_type': source['api_type'],
            'cache_key_override': bool(source.get('cache_key_override', False)),
            'has_api_key': bool(source.get('api_key')),
            'proxy_mode': source['proxy_mode'],
            'created_at': source['created_at'],
            'updated_at': source['updated_at'],
            'models': [ModelSourceStore.public(model) for model in source['models']],
        }

    @staticmethod
    def _model_select(where: str = '') -> str:
        return f'''
            SELECT m.*, c.id AS source_id, c.name AS source_name,
                   c.provider, c.endpoint, c.api_type, c.api_key, c.reasoning_revision,
                   c.cache_key_override, c.proxy_mode, c.proxy_url
            FROM models AS m
            JOIN model_connections AS c ON c.id = m.connection_id
            {where}
        '''

    def list(self, *, public: bool = False) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                self._model_select() + ' ORDER BY m.created_at, m.id'
            ).fetchall()
        models = [self._row_to_internal(row) for row in rows]
        return [self.public(item) for item in models] if public else models

    def get(self, model_id: str, *, public: bool = False) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                self._model_select('WHERE m.id = ?'), (model_id,)
            ).fetchone()
        if row is None:
            return None
        model = self._row_to_internal(row)
        return self.public(model) if public else model

    def require(self, model_id: str) -> dict[str, Any]:
        source = self.get(model_id)
        if source is None:
            raise UnknownModelError(f'模型源不存在或已删除：{model_id}')
        return source

    def contains(self, model_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute('SELECT 1 FROM models WHERE id = ?', (model_id,)).fetchone()
        return row is not None

    @staticmethod
    def _insert_model(
        conn: sqlite3.Connection, item: dict[str, Any], connection_id: int, now: float
    ) -> None:
        price = item['price']
        conn.execute('''
            INSERT INTO models (
                id, api_model, display_name, context, supports_vision,
                supports_image_generation, reasoning_profile,
                price_hit, price_miss, price_out, price_write,
                created_at, updated_at, connection_id, max_output_tokens,
                reasoning_compatibility_group, supports_file_api, supports_audio, supports_video
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            item['id'], item['api_model'], item['display_name'], item['context'],
            int(item['supports_vision']), int(item['supports_image_generation']),
            item['reasoning_profile'],
            None if price is None else price['hit'],
            None if price is None else price['miss'],
            None if price is None else price['out'],
            None if price is None else price['write'], now, now, connection_id,
            item['max_output_tokens'], item['reasoning_compatibility_group'],
            int(item['supports_file_api']), int(item['supports_audio']), int(item['supports_video']),
        ))

    @staticmethod
    def _raise_if_model_ids_exist(
        conn: sqlite3.Connection, items: list[dict[str, Any]]
    ) -> None:
        placeholders = ','.join('?' for _ in items)
        row = conn.execute(
            f'SELECT id FROM models WHERE id IN ({placeholders}) LIMIT 1',
            tuple(item['id'] for item in items),
        ).fetchone()
        if row is not None:
            raise ModelSourceExistsError(f'模型 ID 已存在：{row["id"]}')

    @_observe_change
    def create(self, source: dict[str, Any], *, migration: bool = False) -> dict[str, Any]:
        """兼容旧扁平创建；精确复用相同 endpoint/api_type/api_key/provider 连接。"""
        if 'proxy_mode' in source or 'proxy_url' in source:
            raise ModelSourceError('请通过连接源接口配置代理')
        item = self.validate(source, migration=migration)
        now = time.time()
        conn = self._connect()
        try:
            conn.execute('BEGIN IMMEDIATE')
            self._raise_if_model_ids_exist(conn, [item])
            row = conn.execute('''
                SELECT id FROM model_connections
                WHERE endpoint = ? AND api_type = ? AND api_key = ? AND provider = ?
            ''', (item['endpoint'], item['api_type'], item['api_key'], item['provider'])).fetchone()
            if row is None:
                cursor = conn.execute('''
                    INSERT INTO model_connections (
                        name, endpoint, api_type, api_key, provider, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ''', (
                    self._connection_name_from_endpoint(item['endpoint'], item['provider']),
                    item['endpoint'], item['api_type'], item['api_key'], item['provider'],
                    now, now,
                ))
                connection_id = int(cursor.lastrowid)
            else:
                connection_id = int(row['id'])
            self._insert_model(conn, item, connection_id, now)
            conn.commit()
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            raise ModelSourceExistsError(f'模型 ID 已存在：{item["id"]}') from exc
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return self.require(item['id'])

    def list_sources(self, *, public: bool = False) -> list[dict[str, Any]]:
        with self._connect() as conn:
            connection_rows = conn.execute('''
                SELECT * FROM model_connections ORDER BY created_at, id
            ''').fetchall()
            model_rows = conn.execute(
                self._model_select() + ' ORDER BY m.created_at, m.id'
            ).fetchall()
        models_by_source: dict[int, list[dict[str, Any]]] = {}
        for row in model_rows:
            model = self._row_to_internal(row)
            models_by_source.setdefault(model['source_id'], []).append(model)
        sources = [{
            'id': int(row['id']),
            'name': row['name'],
            'provider': row['provider'],
            'endpoint': row['endpoint'],
            'api_type': row['api_type'],
            'api_key': row['api_key'],
            'proxy_mode': row['proxy_mode'], 'proxy_url': row['proxy_url'],
            'reasoning_revision': row['reasoning_revision'],
            'cache_key_override': bool(row['cache_key_override']),
            'created_at': float(row['created_at']),
            'updated_at': float(row['updated_at']),
            'models': models_by_source.get(int(row['id']), []),
        } for row in connection_rows]
        return [self.public_source(source) for source in sources] if public else sources

    def chatgpt_proxy(self, provider: str) -> dict:
        """按完整注册标识查询，不能只按别名继承已失效注册的代理。"""
        with self._connect() as conn:
            row = conn.execute('SELECT proxy_mode, proxy_url FROM model_connections WHERE provider=?',
                               (provider,)).fetchone()
        return dict(row) if row else validate_proxy({})

    def save_chatgpt_proxy(self, name: str, provider: str, proxy: dict) -> None:
        """授权成功即保存网络策略，即使首次目录同步失败，重试也不会意外直连。"""
        from chatgpt_oauth import RESOURCE
        if not provider.startswith(f'chatgpt:{name}:'):
            raise ModelSourceError('无效的 ChatGPT 连接')
        cfg = validate_proxy(proxy)
        now = time.time()
        with self._connect() as conn:
            conn.execute('''
                INSERT INTO model_connections
                (name, endpoint, api_type, provider, reasoning_revision, created_at, updated_at,
                 proxy_mode, proxy_url)
                VALUES (?, ?, 'responses', ?, ?, ?, ?, ?, ?)
                ON CONFLICT(endpoint, api_type, api_key, provider) DO UPDATE SET
                    proxy_mode=excluded.proxy_mode, proxy_url=excluded.proxy_url,
                    updated_at=excluded.updated_at
            ''', ('ChatGPT · ' + name, RESOURCE, provider, uuid.uuid4().hex, now, now,
                  cfg['proxy_mode'], cfg['proxy_url']))

    @_observe_change
    def sync_chatgpt(self, name: str, provider: str, models: list[dict]) -> None:
        """Replace one account's catalog atomically. Only used by local OAuth management."""
        from chatgpt_oauth import RESOURCE
        if not provider.startswith(f'chatgpt:{name}:') or not models:
            raise ModelSourceError('无效的 ChatGPT 连接')
        items = [self._validate_model(m, api_type='responses') for m in models]
        now = time.time()
        with self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT id FROM model_connections WHERE provider=?',
                               (provider,)).fetchone()
            if row:
                source_id = row['id']
                conn.execute('DELETE FROM models WHERE connection_id=?', (source_id,))
                conn.execute('UPDATE model_connections SET updated_at=? WHERE id=?', (now, source_id))
            else:
                source_id = conn.execute('''
                    INSERT INTO model_connections
                    (name, endpoint, api_type, provider, reasoning_revision, created_at, updated_at)
                    VALUES (?, ?, 'responses', ?, ?, ?, ?)
                ''', ('ChatGPT · ' + name, RESOURCE, provider, uuid.uuid4().hex, now, now)).lastrowid
            for i, item in enumerate(items):
                self._insert_model(conn, item, source_id, now + i * 0.00001)

    @_observe_change
    def create_source(self, source: dict[str, Any]) -> dict[str, Any]:
        """原子创建一个具名连接源及其 1~50 个模型。"""
        if not isinstance(source, dict):
            raise ModelSourceError('连接源必须是对象')
        connection_input = dict(source)
        # 浏览器/API 新建连接统一归为 custom；provider 仅允许内置迁移路径指定，
        # 避免伪造 local 等内部类别改变 prompt cache 等运行时分支。
        connection_input['provider'] = 'custom'
        connection = self._validate_connection(connection_input, require_name=True)
        proxy = validate_proxy(source)
        items = self._validate_batch(source.get('models'), api_type=connection['api_type'])
        now = time.time()
        conn = self._connect()
        try:
            conn.execute('BEGIN IMMEDIATE')
            self._raise_if_model_ids_exist(conn, items)
            if conn.execute('''
                SELECT 1 FROM model_connections
                WHERE endpoint = ? AND api_type = ? AND api_key = ? AND provider = ?
            ''', (
                connection['endpoint'], connection['api_type'], connection['api_key'],
                connection['provider'],
            )).fetchone() is not None:
                raise ModelSourceExistsError('相同连接配置的连接源已存在')
            cursor = conn.execute('''
                INSERT INTO model_connections (
                    name, endpoint, api_type, api_key, provider, created_at, updated_at, cache_key_override,
                    proxy_mode, proxy_url
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                connection['name'], connection['endpoint'], connection['api_type'],
                connection['api_key'], connection['provider'], now, now, connection['cache_key_override'],
                proxy['proxy_mode'], proxy['proxy_url'],
            ))
            connection_id = int(cursor.lastrowid)
            for item in items:
                self._insert_model(conn, item, connection_id, now)
            conn.commit()
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            raise ModelSourceExistsError('连接源或模型 ID 已存在') from exc
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return next(source for source in self.list_sources() if source['id'] == connection_id)

    @_observe_change
    def add_models(self, source_id: int, models: Any) -> list[dict[str, Any]]:
        """向一个连接源原子添加 1~50 个模型。"""
        conn = self._connect()
        try:
            conn.execute('BEGIN IMMEDIATE')
            source = conn.execute(
                'SELECT * FROM model_connections WHERE id = ?', (source_id,)
            ).fetchone()
            if source is None:
                raise UnknownModelSourceError(f'连接源不存在：{source_id}')
            if source['provider'].startswith('chatgpt:'):
                raise ModelSourceError('ChatGPT 连接由本机 chatgpt_oauth 管理')
            items = self._validate_batch(models, api_type=source['api_type'])
            self._raise_if_model_ids_exist(conn, items)
            now = time.time()
            for item in items:
                self._insert_model(conn, item, source_id, now)
            conn.execute(
                'UPDATE model_connections SET updated_at = ? WHERE id = ?',
                (now, source_id),
            )
            conn.commit()
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            raise ModelSourceExistsError('模型 ID 已存在') from exc
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return [self.require(item['id']) for item in items]

    @_observe_change
    def update_source(self, source_id: int, patch: Any) -> dict[str, Any]:
        """部分更新连接源；ChatGPT 托管连接只允许修改缓存键偏好与网络。

        ``api_key`` 缺省或为空表示保持原 Key；仅 ``clear_api_key=True`` 才清空。
        协议切换时同步刷新模型的默认 reasoning_profile（保留内置 deepseek 档）。
        """
        if not isinstance(patch, dict):
            raise ModelSourceError('连接源补丁必须是对象')
        now = time.time()
        conn = self._connect()
        try:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute(
                'SELECT * FROM model_connections WHERE id = ?', (source_id,)
            ).fetchone()
            if row is None:
                raise UnknownModelSourceError(f'连接源不存在：{source_id}')
            if row['provider'].startswith('chatgpt:') and (
                    not patch or set(patch) - {'cache_key_override', 'proxy_mode', 'proxy_url'}):
                raise ModelSourceError('ChatGPT 连接由本机 chatgpt_oauth 管理')
            proxy = validate_proxy(patch, dict(row))
            current = {
                'name': row['name'],
                'endpoint': row['endpoint'],
                'api_type': row['api_type'],
                'api_key': row['api_key'],
                'provider': row['provider'],
                'cache_key_override': bool(row['cache_key_override']),
            }
            merged = dict(current)
            if patch.get('api_type') == 'completion':
                merged['cache_key_override'] = False
            for key in ('name', 'endpoint', 'api_type', 'cache_key_override'):
                if key in patch:
                    merged[key] = patch[key]
            clear_api_key = patch.get('clear_api_key', False)
            if not isinstance(clear_api_key, bool):
                raise ModelSourceError('字段 "clear_api_key" 必须是布尔值')
            if clear_api_key:
                merged['api_key'] = ''
            elif 'api_key' in patch and patch['api_key'] not in (None, ''):
                merged['api_key'] = patch['api_key']
            connection = self._validate_connection(merged, require_name=True)

            if conn.execute('''
                SELECT 1 FROM model_connections
                WHERE endpoint = ? AND api_type = ? AND api_key = ? AND provider = ? AND id != ?
            ''', (
                connection['endpoint'], connection['api_type'], connection['api_key'],
                connection['provider'], source_id,
            )).fetchone() is not None:
                raise ModelSourceExistsError('相同连接配置的连接源已存在')

            if connection['api_type'] != current['api_type']:
                if connection['api_type'] != 'responses':
                    blocked = int(conn.execute('''
                        SELECT COUNT(*) FROM models
                        WHERE connection_id = ? AND (
                            supports_image_generation OR supports_file_api OR supports_audio OR supports_video
                        )
                    ''', (source_id,)).fetchone()[0])
                    if blocked:
                        raise ModelSourceError(
                            f'该连接源仍有 {blocked} 个模型启用了 responses 专属能力；'
                            '切换到 completion 前请先关闭图片生成、File API、音频输入和视频输入'
                        )
                old_default = 'openai' if current['api_type'] == 'responses' else 'none'
                new_default = 'openai' if connection['api_type'] == 'responses' else 'none'
                conn.execute('''
                    UPDATE models SET reasoning_profile = ?, updated_at = ?
                    WHERE connection_id = ? AND reasoning_profile = ?
                ''', (new_default, now, source_id, old_default))

            identity_changed = (
                connection['endpoint'] != strip_endpoint_suffix(current['endpoint'])
                or connection['api_type'] != current['api_type']
                or connection['api_key'] != current['api_key']
            )
            revision = uuid.uuid4().hex if identity_changed else row['reasoning_revision']
            conn.execute('''
                UPDATE model_connections
                SET name = ?, endpoint = ?, api_type = ?, api_key = ?, updated_at = ?,
                    reasoning_revision = ?, cache_key_override = ?, proxy_mode = ?, proxy_url = ?
                WHERE id = ?
            ''', (
                connection['name'], connection['endpoint'], connection['api_type'],
                connection['api_key'], now, revision, connection['cache_key_override'],
                proxy['proxy_mode'], proxy['proxy_url'], source_id,
            ))
            conn.commit()
        except sqlite3.IntegrityError as exc:
            conn.rollback()
            raise ModelSourceExistsError('相同连接配置的连接源已存在') from exc
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return next(item for item in self.list_sources() if item['id'] == source_id)

    @_observe_change
    def update_model(self, model_id: str, patch: Any) -> dict[str, Any]:
        """部分更新模型：本地 ID 只读，其余字段按所属连接的协议重新校验。"""
        if not isinstance(patch, dict):
            raise ModelSourceError('模型补丁必须是对象')
        if 'id' in patch and patch['id'] != model_id:
            raise ModelSourceError('模型本地 ID 不可修改')
        now = time.time()
        conn = self._connect()
        try:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute(
                self._model_select('WHERE m.id = ?'), (model_id,)
            ).fetchone()
            if row is None:
                raise UnknownModelError(f'模型源不存在或已删除：{model_id}')
            if row['provider'].startswith('chatgpt:'):
                raise ModelSourceError('ChatGPT 连接由本机 chatgpt_oauth 管理')
            current = self._row_to_internal(row)
            merged: dict[str, Any] = {
                'id': model_id,
                'api_model': current['api_model'],
                'display_name': current['display_name'],
                'context': current['context'],
                'supports_vision': current['supports_vision'],
                'supports_image_generation': current['supports_image_generation'],
                **{key: current[key] for key in INPUT_CAPABILITIES},
                'max_output_tokens': current['max_output_tokens'],
                'reasoning_compatibility_group': current['reasoning_compatibility_group'],
                'price': current['price'],
            }
            for key in (
                'api_model', 'display_name', 'context',
                'supports_vision', 'supports_image_generation', *INPUT_CAPABILITIES,
                'max_output_tokens', 'price', 'reasoning_compatibility_group',
            ):
                if key in patch:
                    merged[key] = patch[key]
            # reasoning_profile 不随编辑改写，保留内置迁移档位。
            item = self._validate_model(merged, api_type=current['api_type'])
            price = item['price']
            conn.execute('''
                UPDATE models SET
                    api_model = ?, display_name = ?, context = ?, supports_vision = ?,
                    supports_image_generation = ?, price_hit = ?, price_miss = ?,
                    price_out = ?, price_write = ?, max_output_tokens = ?, updated_at = ?,
                    reasoning_compatibility_group = ?, supports_file_api = ?,
                    supports_audio = ?, supports_video = ?
                WHERE id = ?
            ''', (
                item['api_model'], item['display_name'], item['context'],
                int(item['supports_vision']), int(item['supports_image_generation']),
                None if price is None else price['hit'],
                None if price is None else price['miss'],
                None if price is None else price['out'],
                None if price is None else price['write'],
                item['max_output_tokens'], now, item['reasoning_compatibility_group'],
                int(item['supports_file_api']), int(item['supports_audio']),
                int(item['supports_video']), model_id,
            ))
            conn.execute(
                'UPDATE model_connections SET updated_at = ? WHERE id = ?',
                (now, current['source_id']),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return self.require(model_id)

    @_observe_change
    def delete(self, model_id: str) -> bool:
        """兼容旧接口：仅删除模型，不自动删除其连接源。"""
        conn = self._connect()
        try:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute(
                'SELECT connection_id FROM models WHERE id = ?', (model_id,)
            ).fetchone()
            if row is None:
                conn.rollback()
                return False
            conn.execute('DELETE FROM models WHERE id = ?', (model_id,))
            conn.execute(
                'UPDATE model_connections SET updated_at = ? WHERE id = ?',
                (time.time(), int(row['connection_id'])),
            )
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @_observe_change
    def delete_source(self, source_id: int, *, cascade: bool = False) -> bool:
        """删除连接源；默认拒绝非空源，仅 cascade=True 显式级联模型。"""
        conn = self._connect()
        try:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute(
                'SELECT 1 FROM model_connections WHERE id = ?', (source_id,)
            ).fetchone()
            if row is None:
                conn.rollback()
                return False
            model_count = int(conn.execute(
                'SELECT COUNT(*) FROM models WHERE connection_id = ?', (source_id,)
            ).fetchone()[0])
            if model_count and not cascade:
                raise ModelSourceNotEmptyError(
                    f'连接源仍包含 {model_count} 个模型；如需一并删除请显式启用 cascade'
                )
            conn.execute('DELETE FROM model_connections WHERE id = ?', (source_id,))
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


_default_store_lock = threading.Lock()
_default_store: ModelSourceStore | None = None
_context_store: ContextVar[ModelSourceStore | None] = ContextVar(
    'model_source_store',
    default=None,
)


@contextmanager
def use_model_source_store(store: ModelSourceStore) -> Iterator[ModelSourceStore]:
    """在当前请求/执行上下文中绑定模型仓库，不改写进程级默认值。"""
    token = _context_store.set(store)
    try:
        yield store
    finally:
        _context_store.reset(token)


def get_bound_model_source_store() -> ModelSourceStore | None:
    """只获取已绑定的仓库；单独调用凭据工具不能隐式创建或迁移项目库。"""
    contextual = _context_store.get()
    if contextual is not None:
        return contextual
    try:
        from flask import current_app, has_app_context

        if has_app_context() and 'MODEL_SOURCE_STORE' in current_app.config:
            return current_app.config['MODEL_SOURCE_STORE']
    except (ImportError, RuntimeError):
        pass
    return _default_store


def get_default_model_source_store() -> ModelSourceStore:
    global _default_store
    bound = get_bound_model_source_store()
    if bound is not None:
        return bound
    if _default_store is None:
        with _default_store_lock:
            if _default_store is None:
                _default_store = ModelSourceStore()
    return _default_store


def set_default_model_source_store(store: ModelSourceStore) -> None:
    """测试/嵌入式 app 注入模型仓库；client.py 会在每次调用时读取它。"""
    global _default_store
    with _default_store_lock:
        _default_store = store
