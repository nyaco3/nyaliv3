"""历史会话数据库：把每次对话持久化到本地 SQLite（WAL 模式）。

每个会话记录包含：标题、场景（ScenarioPrompt key）、模型参数（model /
effort / thinking）与完整消息历史。前端左侧的会话列表、续聊与回放都从这里读取。

存储位置：`server/conversations.db`（SQLite，WAL 模式 + 行级事务）。

表结构（server/db.py）：
    conversation_groups —— 会话分组（用户自建的会话文件夹）
    conversations —— 会话元数据（group_id 为 NULL 表示未分组）
    messages      —— 消息（按 seq, id 排序；对外使用稠密的绝对位置）
    conversation_history_changes —— 每个会话最近若干次消息变更的稳定前缀
    recent_cwds   —— 最近使用的工作目录（独立于会话，删除会话后仍保留）

设计要点（相比旧版单文件 JSON）：
    - 单条变更只写单行，不再全量序列化整库；
    - WAL 模式读写不互斥，busy_timeout 处理并发写；
    - 单条记录损坏不影响其他会话；
    - 保留会话对外接口（list / get / contains / create / update /
      save_messages / branch / delete），另提供 list_recent_cwds 供目录选择器读取；
    - 分组接口：list_groups / get_group / create_group / rename_group /
      delete_group / set_group / ungrouped_count（list / search 支持 group 过滤）。

旧版 `server/conversations.json` 可通过迁移脚本导入：
    python -m server.migrate_json_to_db
"""

from __future__ import annotations

import json
import math
import os
import re
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import case, create_engine, delete, func, null, or_, select, text
from sqlalchemy.event import listens_for
from sqlalchemy.orm import defer, sessionmaker

from client import LEGACY_EFFORT_ALIASES

from .db import (
    Conversation, ConversationGroup, ConversationState, HistoryChange, Message, RecentCwd, db,
    DEFAULT_REASONING_DEADLINE, StorageTransaction, storage_event, storage_init,
)
from .subagent import SUBAGENT_RESUME_NAMESPACE
from .pricing import compute_cost_known
from .registry import RETIRED_ROLES

# 默认标题截断长度（字符）
TITLE_MAX = 28
# 列表预览截断长度（字符）
PREVIEW_MAX = 60
# 最近工作目录保留数量
RECENT_CWD_LIMIT = 10
# 分组名最大长度（字符）
GROUP_NAME_MAX = 40
# 会话列表 / 搜索的分组过滤取值：全部会话、仅未分组
GROUP_ALL = 'all'
GROUP_NONE = 'none'

HISTORY_PAGE_TURNS = 5
HISTORY_PAGE_MAX = 120
HISTORY_DELTA_MAX = 120
HISTORY_JOURNAL_LIMIT = 64
_HISTORY_PREVIEW_MAX = 400
_HISTORY_TOOL_RESULTS_MAX = 4
_HISTORY_TOOL_APP_BLOCK_MAX = 4096  # 仅内联 visualize 的小型回执，不内联任意工具 JSON。
_APP_BLOCK_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}')


class HistoryConflict(Exception):
    def __init__(self, revision: int) -> None:
        super().__init__(revision)
        self.revision = revision

def _dumps(obj: Any) -> str | None:
    """结构化字段序列化为 JSON 文本；None / 不可序列化返回 None。"""
    if obj is None:
        return None
    try:
        return json.dumps(obj, ensure_ascii=False)
    except (TypeError, ValueError):
        return None


def _loads(raw: str | None) -> Any:
    """JSON 文本反序列化；空 / 非法返回 None。"""
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _preview(value: str, limit: int = _HISTORY_PREVIEW_MAX) -> str:
    return value if len(value) <= limit else value[:limit - 1] + '…'


def _subagent_summary(record: dict) -> dict:
    summary = {'events': []}
    for key, limit in (('id', 128), ('resume_id', 128), ('agent_type', 48), ('model', 128),
                       ('effort', 32), ('task', 800), ('result', 400), ('error', 400)):
        value = record.get(key)
        if isinstance(value, str):
            summary[key] = _preview(value, limit)
    for key in ('aborted', 'cost_complete'):
        if isinstance(record.get(key), bool):
            summary[key] = record[key]
    for key in ('tokens', 'cost', 'unknown_cost_attempts'):
        value = record.get(key)
        if type(value) in (int, float) and -2**63 <= value < 2**63 and math.isfinite(value):
            summary[key] = value
    group_id, group_size = record.get('group_id'), record.get('group_size')
    if isinstance(group_id, str) and group_id and type(group_size) is int and 2 <= group_size < 2**63:
        summary.update(group_id=_preview(group_id, 128), group_size=group_size)
    for event in reversed(record['events']):
        if (isinstance(event, dict) and event.get('type') == 'state'
                and event.get('namespace') == 'todo' and isinstance(event.get('data'), list)):
            # 列表只投影展示字段；过长的待办说明随详情懒加载。
            todos = []
            for row in event['data']:
                if not isinstance(row, dict) or not isinstance(row.get('value'), dict):
                    continue
                value = row['value']
                fields = {key: _preview(value[key], limit) for key, limit in
                          (('title', 160), ('detail', 400), ('status', 32)) if isinstance(value.get(key), str)}
                todos.append({'key': _preview(str(row.get('key', '')), 64), 'value': fields})
            summary['todos'] = todos
            break
    return summary


def _app_block_ack(raw: str) -> dict | None:
    """验证并投影现代 / 旧版 visualize 回执：HTML 本身来自 assistant 的工具参数。"""
    if len(raw) > _HISTORY_TOOL_APP_BLOCK_MAX or not raw.lstrip().startswith('{'):
        return None
    value = _loads(raw)
    if not isinstance(value, dict) or value.get('ok') is not True or value.get('rendered') is not True:
        return None
    ack = {'ok': True, 'rendered': True}
    for field, expected in (('language', 'html'), ('entrypoint', 'index.html'), ('bundle_version', 1)):
        if field in value:
            if value[field] != expected:
                return None
            ack[field] = expected
    if 'blocks' in value:
        blocks = value['blocks']
        if not isinstance(blocks, list) or not 1 <= len(blocks) <= 12:
            return None
        output = []
        for index, block in enumerate(blocks):
            if not isinstance(block, dict):
                return None
            block_id = block.get('app_block_id')
            if not isinstance(block_id, str) or not _APP_BLOCK_ID.fullmatch(block_id.strip()):
                return None
            item = {'app_block_id': block_id.strip()}
            if block.get('index') == index:
                item['index'] = index
            if block.get('operation') in ('created', 'updated'):
                item['operation'] = block['operation']
            output.append(item)
        ack['blocks'] = output
        if value.get('kind') == 'app_block_bundle':
            ack['kind'] = 'app_block_bundle'
        if value.get('block_count') == len(output):
            ack['block_count'] = len(output)
    else:
        block_id = value.get('app_block_id')
        if isinstance(block_id, str) and _APP_BLOCK_ID.fullmatch(block_id.strip()):
            ack['app_block_id'] = block_id.strip()
    return ack


def _tool_results_preview(results: Any) -> list[dict] | None:
    if not isinstance(results, list):
        return None
    previews = []
    for result in results[:_HISTORY_TOOL_RESULTS_MAX]:
        if not isinstance(result, dict) or not isinstance(result.get('content'), str):
            continue
        entry: dict[str, Any] = {'content': _preview(result['content'])}
        if isinstance(result.get('ok'), bool):
            entry['ok'] = result['ok']
        previews.append(entry)
    return previews or None

# 消息行的落库列（save_messages 的增量比对与写入共用，顺序固定）
_MESSAGE_FIELDS = (
    'role', 'content', 'reasoning_content', 'reasoning_summary', 'tool_calls',
    'tool_call_id', 'tool_results', 'image_inputs', 'image_outputs',
    'response_items', 'timing', 'response_origin', 'user_meta',
)


def _message_row(m: dict) -> tuple:
    """消息 dict → 与 _MESSAGE_FIELDS 对齐的落库值（结构化字段序列化为 JSON 文本）。"""
    return (
        m.get('role', 'user'),
        m.get('content') or '',
        m.get('reasoning_content'),
        _dumps(m.get('reasoning_summary')),
        _dumps(m.get('tool_calls')),
        m.get('tool_call_id'),
        _dumps(m.get('tool_results')),
        _dumps(m.get('image_inputs')),
        _dumps(m.get('image_outputs')),
        _dumps(m.get('response_items')),
        _dumps(m.get('timing')),
        _dumps(m.get('response_origin')),
        _dumps(m.get('user_meta')) if m.get('role') == 'user' else None,
    )


# ---------- usage 结构（扩展现有 conversations.usage JSON，不改表） ----------

# 计费作用域：主对话 / 子代理。子代理用量单独统计，不混入主对话累计，
# 但其**已知费用**计入会话总费用 total_cost。
SCOPE_MAIN = 'main'
SCOPE_SUBAGENT = 'subagent'

# 最新一轮（主对话上下文水位）
_USAGE_TURN_KEYS = ('tokens', 'hit', 'miss', 'completion', 'write', 'cache_unknown_tokens')
# 累计增量
_USAGE_TOTAL_KEYS = ('total_hit', 'total_miss', 'total_completion', 'total_write', 'total_cache_unknown_tokens')
_USAGE_INPUT_KEYS = _USAGE_TURN_KEYS + _USAGE_TOTAL_KEYS


def _empty_scope_stats() -> dict[str, Any]:
    return {
        'total_hit': 0, 'total_miss': 0, 'total_completion': 0, 'total_write': 0,
        'total_cache_unknown_tokens': 0,
        'total_cost': 0.0, 'invocations': 0,
        'unknown_cost_attempts': 0, 'cost_complete': True,
    }


def _empty_subagent_stats(model: str | None = None) -> dict[str, Any]:
    return {
        'model': model or '',
        'total_hit': 0, 'total_miss': 0, 'total_completion': 0, 'total_write': 0,
        'total_cache_unknown_tokens': 0,
        'tokens': 0, 'cost': 0.0, 'invocations': 0,
        'unknown_cost_attempts': 0, 'cost_complete': True,
    }


def _normalize_usage(prev: Any) -> dict[str, Any]:
    """把任意历史形态的 usage 补齐成当前结构。

    只补结构与「计量完整性」标记，**绝不反推缺失费用**：
    - 旧行没有 `total_cost`（升级前写入）→ 已知费用合计置 0，
      `cost_complete=False`，`unknown_cost_attempts` 记录不可知的轮数；
    - 旧行已有 `total_cost` → 视为当时已按单价结算，保留该数字为已知费用合计。
    """
    raw = prev if isinstance(prev, dict) else {}
    # 空 usage = 这个会话还没有任何模型调用，不是「旧数据缺费用」
    legacy_cost_missing = bool(raw) and 'total_cost' not in raw
    data = dict(raw)
    for key in _USAGE_INPUT_KEYS:
        try:
            data[key] = int(data.get(key) or 0)
        except (TypeError, ValueError):
            data[key] = 0
    history = data.get('history')
    data['history'] = history if isinstance(history, list) else []

    try:
        data['total_cost'] = round(float(data.get('total_cost') or 0.0), 6)
    except (TypeError, ValueError):
        data['total_cost'] = 0.0
    unknown = int(data.get('unknown_cost_attempts') or 0)
    cost_complete = bool(data.get('cost_complete', True))
    if legacy_cost_missing:
        missing = sum(
            1 for item in data['history']
            if not isinstance(item, dict) or item.get('cost') is None
        )
        unknown = max(unknown, missing, 1)
        cost_complete = False
    data['unknown_cost_attempts'] = unknown
    data['cost_complete'] = cost_complete and unknown == 0

    scopes = data.get('scopes') if isinstance(data.get('scopes'), dict) else {}
    main = scopes.get(SCOPE_MAIN)
    if not isinstance(main, dict):
        # 旧数据里的累计全部来自主对话（当时还没有子代理计费）
        main = _empty_scope_stats()
        for key in _USAGE_TOTAL_KEYS:
            main[key] = data[key]
        main['total_cost'] = data['total_cost']
        main['unknown_cost_attempts'] = data['unknown_cost_attempts']
        main['cost_complete'] = data['cost_complete']
        main['invocations'] = len(data['history'])
    sub = scopes.get(SCOPE_SUBAGENT)
    data['scopes'] = {
        SCOPE_MAIN: {**_empty_scope_stats(), **main},
        SCOPE_SUBAGENT: {**_empty_scope_stats(), **(sub if isinstance(sub, dict) else {})},
    }
    subagents = data.get('subagents')
    data['subagents'] = subagents if isinstance(subagents, dict) else {}
    return data


def session_usage_summary(usage: dict | None) -> dict[str, Any]:
    """权威会话累计摘要：主上下文水位 + 主累计 + 总费用 + 计量完整性。

    刻意**排除 history**（逐轮账本）：它随对话线性增长，塞进每个 usage 流段
    会让 NDJSON 事件不断膨胀。前端按 invocation_id / turn_index upsert 单行，
    再用本摘要覆盖会话级数字即可。
    """
    data = _normalize_usage(usage)
    summary = {key: data[key] for key in _USAGE_INPUT_KEYS}
    summary.update({
        'cache_known': data.get('cache_known', True),
        'total_cost': data['total_cost'],
        'cost_complete': data['cost_complete'],
        'unknown_cost_attempts': data['unknown_cost_attempts'],
        'scopes': data['scopes'],
    })
    return summary


def _ensure_usage_column(engine) -> None:
    """轻量迁移：为旧库补 `conversations.usage` 列（新建库由 metadata 直接创建）。"""
    with engine.connect() as conn:
        cols = {row[1] for row in conn.execute(text('PRAGMA table_info(conversations)'))}
    if 'usage' not in cols:
        with engine.begin() as conn:
            conn.execute(text('ALTER TABLE conversations ADD COLUMN usage TEXT'))


def _ensure_cwd_column(engine) -> None:
    """轻量迁移：为旧库补 `conversations.cwd` 列（新建库由 metadata 直接创建）。

    旧会话 cwd 为空字符串 → 引擎回退为进程当前目录 os.getcwd()，行为与升级前一致。
    """
    with engine.connect() as conn:
        cols = {row[1] for row in conn.execute(text('PRAGMA table_info(conversations)'))}
    if 'cwd' not in cols:
        with engine.begin() as conn:
            conn.execute(text('ALTER TABLE conversations ADD COLUMN cwd TEXT'))


def _ensure_group_column(engine) -> None:
    """轻量迁移：为旧库补 `conversations.group_id` 列与索引。

    旧会话 group_id 为 NULL → 前端归入「未分组」，升级前后的可见行为一致。
    分组表本身由 metadata.create_all 创建，因此本迁移只处理既有会话表。
    """
    with engine.connect() as conn:
        cols = {row[1] for row in conn.execute(text('PRAGMA table_info(conversations)'))}
    if 'group_id' in cols:
        return
    with engine.begin() as conn:
        conn.execute(text(
            'ALTER TABLE conversations ADD COLUMN group_id VARCHAR(32) '
            'REFERENCES conversation_groups(id) ON DELETE SET NULL'
        ))
        conn.execute(text(
            'CREATE INDEX IF NOT EXISTS ix_conversations_group_id '
            'ON conversations (group_id)'
        ))


def _ensure_message_columns(engine) -> None:
    """轻量迁移：为旧库补消息结构化字段。"""
    with engine.connect() as conn:
        cols = {row[1] for row in conn.execute(text('PRAGMA table_info(messages)'))}
    with engine.begin() as conn:
        if 'response_items' not in cols:
            conn.execute(text('ALTER TABLE messages ADD COLUMN response_items TEXT'))
        if 'response_origin' not in cols:
            conn.execute(text('ALTER TABLE messages ADD COLUMN response_origin TEXT'))
        if 'reasoning_summary' not in cols:
            conn.execute(text('ALTER TABLE messages ADD COLUMN reasoning_summary TEXT'))
        if 'image_inputs' not in cols:
            conn.execute(text('ALTER TABLE messages ADD COLUMN image_inputs TEXT'))
        if 'image_outputs' not in cols:
            conn.execute(text('ALTER TABLE messages ADD COLUMN image_outputs TEXT'))
        if 'timing' not in cols:
            conn.execute(text('ALTER TABLE messages ADD COLUMN timing TEXT'))
        if 'user_meta' not in cols:
            conn.execute(text('ALTER TABLE messages ADD COLUMN user_meta TEXT'))


def _ensure_message_indexes(engine) -> None:
    """轻量迁移（幂等）：消息表改用 (conversation_id, seq) 复合索引。

    只有 conversation_id 单列索引时，列表预览的「最后一条消息」子查询与读取
    会话都要先读出该会话全部消息再按 seq 排序。复合索引的前缀同样覆盖按会话
    过滤与外键级联删除，因此旧的单列索引一并删除，避免每次写入多维护一份。
    """
    with engine.begin() as conn:
        conn.execute(text(
            'CREATE INDEX IF NOT EXISTS ix_messages_conversation_seq '
            'ON messages (conversation_id, seq)'
        ))
        conn.execute(text('DROP INDEX IF EXISTS ix_messages_conversation_id'))


def _ensure_sampling_columns(engine) -> None:
    """轻量迁移：补会话采样参数、推理时限及标题状态。"""
    with engine.connect() as conn:
        cols = {row[1] for row in conn.execute(text('PRAGMA table_info(conversations)'))}
    with engine.begin() as conn:
        if 'temperature' not in cols:
            conn.execute(text('ALTER TABLE conversations ADD COLUMN temperature FLOAT'))
        if 'top_p' not in cols:
            conn.execute(text('ALTER TABLE conversations ADD COLUMN top_p FLOAT'))
        if 'service_tier' not in cols:
            conn.execute(text('ALTER TABLE conversations ADD COLUMN service_tier VARCHAR(16)'))
        if 'reasoning_deadline' not in cols:
            conn.execute(text(
                "ALTER TABLE conversations ADD COLUMN reasoning_deadline VARCHAR(64) NOT NULL DEFAULT '24h'"
            ))
        if 'title_state' not in cols:
            conn.execute(text("ALTER TABLE conversations ADD COLUMN title_state VARCHAR(16) NOT NULL DEFAULT 'manual'"))


def _ensure_history_revision_column(engine) -> None:
    """轻量迁移：旧会话从版本 0 起算，不改写已有消息。"""
    with engine.connect() as conn:
        cols = {row[1] for row in conn.execute(text('PRAGMA table_info(conversations)'))}
    if 'history_revision' not in cols:
        with engine.begin() as conn:
            conn.execute(text(
                'ALTER TABLE conversations ADD COLUMN history_revision INTEGER NOT NULL DEFAULT 0'
            ))


def _normalize_legacy_efforts(engine) -> None:
    """幂等迁移：按客户端别名表将旧档位（含 ultra）改写为当前档位。"""
    with engine.begin() as conn:
        for old, new in LEGACY_EFFORT_ALIASES.items():
            conn.execute(
                text('UPDATE conversations SET effort = :new WHERE effort = :old'),
                {'new': new, 'old': old},
            )


def _mark_legacy_usage_incomplete(engine) -> None:
    """轻量迁移：把缺 `total_cost` 的旧 usage 明确标成「费用不完整」。

    **不反推**旧数据的缺失费用：旧记录没有逐轮模型与单价快照，按会话当前模型
    估算出来的金额是编造的；而直接补 0 又等于宣称这些调用免费。因此只做两件事：

    1. `total_cost` 置 0（表示**已知**费用合计为 0，不是「总费用为 0」）；
    2. `cost_complete=False` + `unknown_cost_attempts` 记录有多少轮费用不可知，
       前端据此展示「¥0.0000 + 未知（n 次）」。
    """
    with engine.connect() as conn:
        rows = conn.execute(text(
            'SELECT id, usage FROM conversations WHERE usage IS NOT NULL'
        )).fetchall()
    changed = []
    for cid, raw in rows:
        try:
            usage = json.loads(raw) if raw else None
        except (TypeError, ValueError):
            usage = None
        # 空 usage（从未产生调用）不是「旧数据缺费用」，跳过
        if not isinstance(usage, dict) or not usage or 'total_cost' in usage:
            continue
        history = usage.get('history') if isinstance(usage.get('history'), list) else []
        unknown = sum(1 for item in history if not isinstance(item, dict) or item.get('cost') is None)
        usage['total_cost'] = 0.0
        usage['cost_complete'] = False
        usage['unknown_cost_attempts'] = max(1, unknown)
        changed.append((cid, json.dumps(usage, ensure_ascii=False)))
    if changed:
        with engine.begin() as conn:
            for cid, raw in changed:
                conn.execute(
                    text('UPDATE conversations SET usage = :usage WHERE id = :id'),
                    {'usage': raw, 'id': cid},
                )


@contextmanager
def _usage_result(cid, invocation_id, scope):
    """包住事务（含提前 return）；提交失败只报事务故障，不误报成功。"""
    result = {'status': 'missing'}
    yield result
    status = result['status']
    fields = dict(cid=cid, invocation_id=invocation_id, kind=scope, status=status)
    if status == 'duplicate':
        storage_event('storage.usage.deduplicated', **fields)
    elif status == 'serialization_failed':
        storage_event('storage.usage.serialization_failed', level='ERROR', **fields)
    elif status == 'missing':
        storage_event('storage.usage.skipped', level='WARNING', **fields)
    else:
        storage_event('storage.usage.written', **fields)


class ConversationStore:
    """历史会话存储（SQLite 持久化，线程安全）。

    对外接口以 dict 形式返回会话记录（与旧版 JSON 存储一致）：
        {
            'id': str, 'title': str, 'role': str,
            'model': str, 'effort': str, 'thinking': bool, 'history_revision': int,
            'created_at': float, 'updated_at': float,
            'messages': [ {role, content, reasoning_content, tool_calls, tool_call_id, tool_results}, ... ]
        }
    """

    _SETTING_FIELDS = frozenset({'title', 'model', 'effort', 'thinking', 'cwd'})
    _SAMPLING_FIELDS = frozenset({'temperature', 'top_p', 'service_tier', 'reasoning_deadline'})

    @storage_init('conversations')
    def __init__(self, path: str | os.PathLike | None = None) -> None:
        """创建存储。

        Args:
            path: SQLite 数据库文件路径；None 时使用默认位置
                （`server/conversations.db`，与本模块同目录）。
        """
        self._path = Path(path) if path else Path(__file__).resolve().parent / 'conversations.db'
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._engine = create_engine(
            f'sqlite:///{self._path}',
            connect_args={'check_same_thread': False},
        )
        # 每个连接都启用外键与忙等待（WAL 下并发写不会立刻报错）
        @listens_for(self._engine, 'connect')
        def _set_sqlite_pragma(dbapi_conn, _record):  # noqa: ANN001
            cur = dbapi_conn.cursor()
            try:
                cur.execute('PRAGMA foreign_keys=ON')
                cur.execute('PRAGMA busy_timeout=5000')
                # WAL 下 NORMAL 不会损坏数据库，仅断电 / 系统崩溃时可能丢失最后
                # 几笔已提交事务；换来每次提交不再 fsync，落库与计费写回更快。
                cur.execute('PRAGMA synchronous=NORMAL')
                # 默认页缓存仅 2 MB：内存映射让各连接共享 OS 页缓存，
                # 列表 / 搜索 / 读取长会话不必反复走 read() 系统调用。
                cur.execute('PRAGMA mmap_size=268435456')
                cur.execute('PRAGMA cache_size=-16384')
            finally:
                cur.close()

        with self._engine.begin() as conn:
            # WAL：读写不互斥；该模式持久化在数据库文件中
            conn.execute(text('PRAGMA journal_mode=WAL'))
        db.metadata.create_all(self._engine)
        _ensure_usage_column(self._engine)
        _ensure_cwd_column(self._engine)
        _ensure_group_column(self._engine)
        _ensure_message_columns(self._engine)
        _ensure_message_indexes(self._engine)
        _ensure_sampling_columns(self._engine)
        _ensure_history_revision_column(self._engine)
        _normalize_legacy_efforts(self._engine)
        _mark_legacy_usage_incomplete(self._engine)
        self._Session = sessionmaker(bind=self._engine, expire_on_commit=False)
        self._seed_recent_cwds()

    # ---------- 内部 ----------

    def _seed_recent_cwds(self) -> None:
        """首次升级时从已有会话补齐最近目录，保留旧数据的可选性。"""
        with self._Session() as s:
            if s.execute(select(func.count(RecentCwd.cwd))).scalar_one():
                return
            rows = s.execute(
                select(Conversation.cwd, Conversation.updated_at)
                .where(Conversation.cwd != '')
                .order_by(Conversation.updated_at.desc(), Conversation.id.desc())
            ).all()
            seen: set[str] = set()
            for cwd, updated_at in rows:
                cwd = (cwd or '').strip()
                if not cwd or cwd in seen:
                    continue
                seen.add(cwd)
                s.add(RecentCwd(cwd=cwd, last_used_at=updated_at))
                if len(seen) >= RECENT_CWD_LIMIT:
                    break
            if seen:
                s.commit()

    @staticmethod
    def _touch_recent_cwd(s, cwd: str, now: float) -> None:
        """在当前事务内将目录写入最近列表，并裁剪超出上限的旧记录。"""
        cwd = (cwd or '').strip()
        if not cwd:
            return
        row = s.get(RecentCwd, cwd)
        if row is None:
            s.add(RecentCwd(cwd=cwd, last_used_at=now))
        else:
            row.last_used_at = now
        # flush 使新插入行参与后续排序与裁剪；整个过程仍在同一事务中。
        s.flush()
        overflow = s.execute(
            select(RecentCwd)
            .order_by(RecentCwd.last_used_at.desc(), RecentCwd.cwd.asc())
            .offset(RECENT_CWD_LIMIT)
        ).scalars().all()
        for item in overflow:
            s.delete(item)

    # ---------- 内部 ----------

    @staticmethod
    def _auto_title(messages: list[dict]) -> str:
        """默认标题取第一条非空用户消息，超长时截断。"""
        for m in messages:
            if m.get('role') == 'user' and m.get('content'):
                text = str(m['content']).strip().replace('\n', ' ')
                if not text:
                    continue
                return text[:TITLE_MAX] + ('…' if len(text) > TITLE_MAX else '')
        return ''

    @staticmethod
    def _conv_to_dict(conv: Conversation) -> dict[str, Any]:
        """会话元数据 → dict（不含消息，与旧版 create 返回结构一致）。"""
        usage = _loads(conv.usage)
        if usage is not None:
            # 旧数据兜底：只补「计量不完整」标记，绝不反推缺失费用
            #（正常路径由启动迁移 _mark_legacy_usage_incomplete 处理）
            usage = _normalize_usage(usage)
        return {
            'id': conv.id,
            'title': conv.title or '',
            'cwd': conv.cwd or '',
            'group_id': conv.group_id or None,
            'role': conv.role,
            'read_only': conv.role in RETIRED_ROLES,
            'run_status': 'idle',
            'model': conv.model,
            'effort': conv.effort,
            'thinking': bool(conv.thinking),
            'temperature': conv.temperature,
            'top_p': conv.top_p,
            'service_tier': conv.service_tier,
            'reasoning_deadline': conv.reasoning_deadline,
            'history_revision': conv.history_revision,
            'created_at': conv.created_at,
            'updated_at': conv.updated_at,
            'usage': usage,
            'messages': [],
        }

    @staticmethod
    def _msg_to_dict(m: Message, public: bool = False, *, content: str | None = None) -> dict[str, Any]:
        """消息行 → dict（与 MessageSeq.to_list() 兼容）。

        ``public=True`` 为下发前端的视图：不含仅供服务端回传模型的 ``response_items``。
        ``content`` 允许分页查询直接给出 SQLite 截取后的正文，避免重读原列。
        """
        d: dict[str, Any] = {'role': m.role, 'content': m.content if content is None else content}
        if m.reasoning_content:
            d['reasoning_content'] = m.reasoning_content
        if m.reasoning_summary:
            d['reasoning_summary'] = json.loads(m.reasoning_summary)
        if m.tool_call_id:
            d['tool_call_id'] = m.tool_call_id
        if m.tool_calls:
            d['tool_calls'] = json.loads(m.tool_calls)
        if m.tool_results:
            d['tool_results'] = json.loads(m.tool_results)
        if m.image_inputs:
            d['image_inputs'] = json.loads(m.image_inputs)
        if m.image_outputs:
            d['image_outputs'] = json.loads(m.image_outputs)
        if not public and m.response_items:
            d['response_items'] = json.loads(m.response_items)
        if not public and m.response_origin:
            d['response_origin'] = json.loads(m.response_origin)
        if m.timing:
            d['timing'] = json.loads(m.timing)
        if m.user_meta and m.role == 'user':
            d['user_meta'] = json.loads(m.user_meta)
        return d

    def _summary(self, conv: Conversation, count: int, last_content: str | None) -> dict[str, Any]:
        """列表条目（不含完整消息，只带预览）。"""
        preview = ''
        if last_content:
            preview = str(last_content).replace('\n', ' ').strip()
            if len(preview) > PREVIEW_MAX:
                preview = preview[:PREVIEW_MAX] + '…'
        return {
            'id': conv.id,
            'title': conv.title or '新对话',
            'cwd': conv.cwd or '',
            'group_id': conv.group_id or None,
            'role': conv.role,
            'read_only': conv.role in RETIRED_ROLES,
            'run_status': 'idle',
            'model': conv.model,
            'effort': conv.effort,
            'thinking': bool(conv.thinking),
            'reasoning_deadline': conv.reasoning_deadline,
            'history_revision': conv.history_revision,
            'created_at': conv.created_at,
            'updated_at': conv.updated_at,
            'message_count': count,
            'last_message': preview,
        }

    # ---------- 查询 ----------

    @staticmethod
    def _group_filter(group: str | None):
        """分组过滤条件；None / 'all' 不过滤，'none' 取未分组，其余按分组 id。"""
        if group is None or group == GROUP_ALL:
            return None
        if group == GROUP_NONE:
            return Conversation.group_id.is_(None)
        return Conversation.group_id == group

    def list(
        self,
        page: int = 1,
        page_size: int = 50,
        group: str | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """会话的列表条目，按最近更新倒序（分页）。

        Args:
            page:     页码（从 1 开始；小于 1 按 1 处理）。
            page_size: 每页条数（1 ~ 200，越界自动收敛）。
            group:    分组过滤：None / 'all' 为全部会话，'none' 仅未分组，
                      其余值视为分组 id（分组不存在时结果为空）。

        Returns:
            (items, has_more)：items 为当前页的列表条目；
            has_more 表示按此排序是否还有下一页（多取一条探测）。
        """
        page = max(1, int(page))
        page_size = int(page_size)
        page_size = 50 if page_size <= 0 else min(page_size, 200)
        count_sq = (
            select(func.count(Message.id))
            .where(Message.conversation_id == Conversation.id)
            .correlate(Conversation)
            .scalar_subquery()
        )
        last_sq = (
            select(Message.content)
            .where(
                Message.conversation_id == Conversation.id,
                Message.content != '',
            )
            .order_by(Message.seq.desc())
            .limit(1)
            .correlate(Conversation)
            .scalar_subquery()
        )
        stmt = select(Conversation, count_sq, last_sq)
        group_cond = self._group_filter(group)
        if group_cond is not None:
            stmt = stmt.where(group_cond)
        with StorageTransaction('list'), self._Session() as s:
            rows = s.execute(
                stmt
                .order_by(Conversation.updated_at.desc(), Conversation.id.desc())
                .limit(page_size + 1)
                .offset((page - 1) * page_size)
            ).all()
            has_more = len(rows) > page_size
            rows = rows[:page_size]
            return [self._summary(c, cnt, last) for c, cnt, last in rows], has_more

    def search(
        self,
        query: str,
        limit: int = 50,
        group: str | None = None,
    ) -> list[dict[str, Any]]:
        """按标题 / 消息内容搜索会话，按最近更新倒序（最晚修改在前）。

        匹配 `conversations.title` 或 `messages.content`（LIKE 模糊匹配，
        `%` / `_` / `\\` 已转义，避免通配符注入）；返回与 `list()` 相同的
        列表条目结构。空查询返回空列表。

        Args:
            group: 与 :meth:`list` 同义的分组过滤（None / 'all' / 'none' / 分组 id），
                用于「进入分组后搜索只在该组内命中」。
        """
        query = (query or '').strip()
        if not query:
            return []
        escaped = query.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        pattern = f'%{escaped}%'

        count_sq = (
            select(func.count(Message.id))
            .where(Message.conversation_id == Conversation.id)
            .correlate(Conversation)
            .scalar_subquery()
        )
        last_sq = (
            select(Message.content)
            .where(
                Message.conversation_id == Conversation.id,
                Message.content != '',
            )
            .order_by(Message.seq.desc())
            .limit(1)
            .correlate(Conversation)
            .scalar_subquery()
        )
        msg_hit = (
            select(Message.id)
            .where(
                Message.conversation_id == Conversation.id,
                Message.content.like(pattern, escape='\\'),
            )
            .limit(1)
            .correlate(Conversation)
            .exists()
        )
        stmt = (
            select(Conversation, count_sq, last_sq)
            .where(or_(Conversation.title.like(pattern, escape='\\'), msg_hit))
        )
        group_cond = self._group_filter(group)
        if group_cond is not None:
            stmt = stmt.where(group_cond)
        with StorageTransaction('search'), self._Session() as s:
            rows = s.execute(
                stmt
                .order_by(Conversation.updated_at.desc())
                .limit(limit)
            ).all()
            return [self._summary(c, cnt, last) for c, cnt, last in rows]

    def get(self, cid: str, *, public: bool = False) -> dict[str, Any] | None:
        """完整会话记录（含消息）；不存在返回 None。

        ``public=True`` 返回下发前端的视图：不读取、不返回 ``response_items``
        （Responses 内部推理状态，可能含密文，长会话可达数 MB）。
        """
        with StorageTransaction('get', cid), self._Session() as s:
            # pysqlite 默认不会为 SELECT 隐式 BEGIN；两个查询必须共用 WAL 快照。
            s.execute(text('BEGIN'))
            conv = s.get(Conversation, cid)
            if conv is None:
                return None
            stmt = select(Message).where(Message.conversation_id == cid).order_by(Message.seq, Message.id)
            if public:
                stmt = stmt.options(defer(Message.response_items), defer(Message.response_origin))
            msgs = s.execute(stmt).scalars().all()
            data = self._conv_to_dict(conv)
            data['messages'] = [self._msg_to_dict(m, public) for m in msgs]
            return data

    @staticmethod
    def _history_page_start(s, cid: str, end: int, total: int) -> int:
        """从 end 倒扫至多一页的角色，优先在第 5 个用户回合边界起页。"""
        roles = s.scalars(
            select(Message.role).where(Message.conversation_id == cid)
            .order_by(Message.seq.desc(), Message.id.desc())
            .offset(total - end).limit(min(end, HISTORY_PAGE_MAX))
        ) if end else ()
        turns = 0
        for distance, role in enumerate(roles, 1):
            if role == 'user':
                turns += 1
                if turns == HISTORY_PAGE_TURNS:
                    return end - distance
        # 一轮内也可能有大量工具消息：保留硬上限，下一页再补齐被切开的回合。
        return max(0, end - HISTORY_PAGE_MAX)

    @staticmethod
    def _history_delta_start(s, cid: str, revision: int, total: int,
                             since_revision: int | None, loaded_start: int | None) -> int | None:
        """返回可替换 suffix 的绝对起点；None 表示必须重取最近一页。"""
        if since_revision is None or loaded_start is None or not 0 <= since_revision <= revision:
            return None
        if since_revision == revision:
            return total if 0 <= loaded_start <= total else None
        if revision - since_revision > HISTORY_JOURNAL_LIMIT:
            return None
        changes = s.execute(
            select(HistoryChange.start_ordinal, HistoryChange.previous_total)
            .where(HistoryChange.conversation_id == cid, HistoryChange.revision > since_revision,
                   HistoryChange.revision <= revision)
            .order_by(HistoryChange.revision)
        ).all()
        # 旧版本创建的 revision 没有日志；日志不连续时不能猜增量边界。
        if len(changes) != revision - since_revision or not 0 <= loaded_start <= changes[0].previous_total:
            return None
        start = min(change.start_ordinal for change in changes)
        if not loaded_start <= start <= total or total - start > HISTORY_DELTA_MAX:
            return None
        return start

    @staticmethod
    def _page_subagent_resume(s, cid: str, record: dict, reply_id: int) -> bool:
        """复用完整历史的配对约束，在同一快照校验紧随卡片的原始工具结果及检查点。"""
        resume_id, sub_id, result = record.get('resume_id'), record.get('id'), record.get('result')
        if (record.get('aborted') is not True or not isinstance(resume_id, str)
                or not isinstance(sub_id, str) or not isinstance(result, str)):
            return False
        reply_call_id = s.scalar(select(Message.tool_call_id).where(
            Message.id == reply_id, Message.role == 'tool', Message.content == result,
        ))
        if not reply_call_id:
            return False
        checkpoint = _loads(s.scalar(select(ConversationState.value).where(
            ConversationState.conversation_id == cid,
            ConversationState.namespace == SUBAGENT_RESUME_NAMESPACE,
            ConversationState.key == resume_id,
        )))
        return isinstance(checkpoint, dict) and (checkpoint.get('id'), checkpoint.get('parent_call_id')) == (
            sub_id, reply_call_id,
        )

    def get_history_page(
        self, cid: str, *, before: int | None = None, revision: int | None = None,
        delta: bool = False, since_revision: int | None = None, loaded_start: int | None = None,
        include_resumes: bool = False,
    ) -> dict[str, Any] | None:
        """同一 WAL 快照返回分页、可原子替换的尾部增量或最近页重置。"""
        with StorageTransaction('history_page', cid, expected=(HistoryConflict, IndexError)), self._Session() as s:
            s.execute(text('BEGIN'))
            conv = s.get(Conversation, cid)
            if conv is None:
                return None
            if before is not None and revision != conv.history_revision:
                raise HistoryConflict(conv.history_revision)
            total = s.scalar(select(func.count()).select_from(Message).where(Message.conversation_id == cid))
            end, mode = total, 'page'
            if delta:
                start = self._history_delta_start(s, cid, conv.history_revision, total, since_revision, loaded_start)
                if start is None:
                    mode = 'reset'
                    start = self._history_page_start(s, cid, end, total)
                else:
                    mode = 'delta'
            else:
                if before is not None:
                    if not 0 <= before <= total:
                        raise IndexError('历史分页位置越界')
                    end = before
                start = self._history_page_start(s, cid, end, total)
            data = self._conv_to_dict(conv)
            data.update(history_start=start, history_total=total, history_mode=mode, subagent_resumes={})
            if start == end:
                return data

            # 工具正文最多读取小段；无需为普通工具解码整个原始 JSON。
            content = case(
                (Message.role == 'tool', func.substr(Message.content, 1, _HISTORY_TOOL_APP_BLOCK_MAX + 1)),
                else_=Message.content,
            )
            rows = s.execute(
                select(Message, content).where(Message.conversation_id == cid)
                .options(defer(Message.content, raiseload=True), defer(Message.response_items), defer(Message.response_origin))
                .order_by(Message.seq, Message.id).offset(start).limit(end - start)
            ).all()
            for offset, (message, raw) in enumerate(rows):
                public = self._msg_to_dict(message, public=True, content=raw)
                if message.role == 'tool':
                    ack = _app_block_ack(raw)
                    friendly = public.pop('tool_results', None)
                    preview_results = _tool_results_preview(friendly)
                    if preview_results:
                        public['tool_results'] = preview_results
                    if ack is None:
                        public['content'] = _preview(raw)
                    elif ack != _loads(raw):
                        public['content'] = _dumps(ack)
                    if ack is None or public['content'] != raw or preview_results != friendly:
                        public['detail_deferred'] = True
                elif message.role == 'subagent':
                    record = _loads(raw)
                    public['detail_deferred'] = True
                    if isinstance(record, dict) and isinstance(record.get('events'), list):
                        public['content'] = _dumps(_subagent_summary(record))
                        if include_resumes and not data['read_only'] and record.get('aborted') is True:
                            if offset + 1 < len(rows):
                                reply_id = rows[offset + 1][0].id
                            elif end < total:
                                # 分页恰好切在卡片与其工具回复之间时，仍可校验续跑资格。
                                reply_id = s.scalar(select(Message.id).where(Message.conversation_id == cid)
                                                    .order_by(Message.seq, Message.id).offset(end).limit(1))
                            else:
                                reply_id = None
                            if reply_id is not None and self._page_subagent_resume(s, cid, record, reply_id):
                                data['subagent_resumes'][record['id']] = record['resume_id']
                    else:
                        public['content'] = _preview(raw)
                data['messages'].append(public)
            return data

    def get_history_message(self, cid: str, index: int, revision: int) -> dict[str, Any] | None:
        """按绝对位置读取单条公开详情，先在同一快照校验版本；越界抛 IndexError。"""
        with StorageTransaction('history_message', cid, expected=(HistoryConflict, IndexError)), self._Session() as s:
            s.execute(text('BEGIN'))
            conv = s.get(Conversation, cid)
            if conv is None:
                return None
            if revision != conv.history_revision:
                raise HistoryConflict(conv.history_revision)
            if not 0 <= index < 2**63:
                raise IndexError('消息序号越界')
            message = s.scalar(select(Message).where(Message.conversation_id == cid)
                               .options(defer(Message.response_items), defer(Message.response_origin))
                               .order_by(Message.seq, Message.id).offset(index).limit(1))
            if message is None:
                raise IndexError('消息序号越界')
            return self._msg_to_dict(message, public=True)
    def get_history_head(self, cid: str, message_index: int | None = None) -> dict[str, Any] | None:
        """单次查询读取运行设置、历史版本及可选的零基位置角色，不读取消息正文。"""
        target_role = null()
        if message_index is not None and 0 <= message_index < 2**63:
            # 与 get() 的消息顺序一致；按位置读取，兼容旧数据中可能存在的 seq 断档。
            target_role = (
                select(Message.role)
                .where(Message.conversation_id == Conversation.id)
                .order_by(Message.seq, Message.id)
                .limit(1)
                .offset(message_index)
                .correlate(Conversation)
                .scalar_subquery()
            )
        stmt = select(
            Conversation.id, Conversation.role, Conversation.model, Conversation.effort,
            Conversation.thinking, Conversation.cwd, Conversation.temperature,
            Conversation.top_p, Conversation.service_tier, Conversation.reasoning_deadline,
            Conversation.history_revision, target_role.label('target_role'),
        ).where(Conversation.id == cid)
        with StorageTransaction('history_head', cid), self._Session() as s:
            row = s.execute(stmt).mappings().one_or_none()
            if row is None:
                return None
            return {**row, 'cwd': row['cwd'] or ''}

    def contains(self, cid: str) -> bool:
        with StorageTransaction('contains', cid), self._Session() as s:
            return s.get(Conversation, cid) is not None

    def get_sampling(self, cid: str) -> dict[str, float | str | None]:
        """逐轮读取主对话的采样参数和推理时限；会话不存在时各项返回 None。"""
        with StorageTransaction('get_sampling', cid), self._Session() as s:
            conv = s.get(Conversation, cid)
            return {key: getattr(conv, key) if conv is not None else None for key in self._SAMPLING_FIELDS}

    def list_recent_cwds(self, limit: int = RECENT_CWD_LIMIT) -> list[str]:
        """返回存在的最近工作目录，按最近使用倒序。

        已被移动或删除的目录不会暴露给前端，并在本次读取中清理，避免无效
        记录长期占用有限的最近目录配额。
        """
        limit = max(1, min(int(limit), RECENT_CWD_LIMIT))
        with StorageTransaction('recent_cwds') as tx, self._Session() as s:
            rows = s.execute(
                select(RecentCwd)
                .order_by(RecentCwd.last_used_at.desc(), RecentCwd.cwd.asc())
            ).scalars().all()
            valid: list[str] = []
            stale: list[RecentCwd] = []
            for row in rows:
                if os.path.isdir(row.cwd):
                    valid.append(row.cwd)
                else:
                    stale.append(row)
            for row in stale:
                s.delete(row)
            if stale:
                tx.commit(s)
            return valid[:limit]

    # ---------- 会话分组 ----------

    @staticmethod
    def _group_to_dict(group: ConversationGroup, count: int = 0) -> dict[str, Any]:
        """分组行 → dict（conversation_count 由调用方的子查询提供）。"""
        return {
            'id': group.id,
            'name': group.name or '',
            'created_at': group.created_at,
            'updated_at': group.updated_at,
            'conversation_count': int(count or 0),
        }

    def list_groups(self) -> list[dict[str, Any]]:
        """全部分组（按创建时间升序，先建的在前），附带组内会话数。"""
        count_sq = (
            select(func.count(Conversation.id))
            .where(Conversation.group_id == ConversationGroup.id)
            .correlate(ConversationGroup)
            .scalar_subquery()
        )
        with StorageTransaction('list_groups'), self._Session() as s:
            rows = s.execute(
                select(ConversationGroup, count_sq)
                .order_by(ConversationGroup.created_at.asc(), ConversationGroup.id.asc())
            ).all()
            return [self._group_to_dict(g, cnt) for g, cnt in rows]

    def ungrouped_count(self) -> int:
        """未分组会话数量（前端「全部 / 未分组」入口的计数）。"""
        with StorageTransaction('ungrouped_count'), self._Session() as s:
            return int(s.execute(
                select(func.count(Conversation.id)).where(Conversation.group_id.is_(None))
            ).scalar_one() or 0)

    def contains_group(self, gid: str) -> bool:
        with StorageTransaction('contains_group'), self._Session() as s:
            return s.get(ConversationGroup, gid) is not None

    def get_group(self, gid: str) -> dict[str, Any] | None:
        """单个分组（含会话数）；不存在返回 None。"""
        with StorageTransaction('get_group'), self._Session() as s:
            group = s.get(ConversationGroup, gid)
            if group is None:
                return None
            count = s.execute(
                select(func.count(Conversation.id)).where(Conversation.group_id == gid)
            ).scalar_one()
            return self._group_to_dict(group, count)

    def create_group(self, name: str) -> dict[str, Any]:
        """新建分组（同名不去重，由用户自行区分）。"""
        now = time.time()
        group = ConversationGroup(
            id=uuid.uuid4().hex,
            name=(name or '').strip()[:GROUP_NAME_MAX],
            created_at=now,
            updated_at=now,
        )
        with StorageTransaction('create_group') as tx, self._Session() as s:
            s.add(group)
            tx.commit(s)
            return self._group_to_dict(group, 0)

    def rename_group(self, gid: str, name: str) -> dict[str, Any] | None:
        """重命名分组；不存在返回 None，名称无变化不写库。"""
        clean = (name or '').strip()[:GROUP_NAME_MAX]
        with StorageTransaction('rename_group') as tx, self._Session() as s:
            group = s.get(ConversationGroup, gid)
            if group is None:
                return None
            if clean and group.name != clean:
                group.name = clean
                group.updated_at = time.time()
                tx.commit(s)
            count = s.execute(
                select(func.count(Conversation.id)).where(Conversation.group_id == gid)
            ).scalar_one()
            return self._group_to_dict(group, count)

    def delete_group(self, gid: str, cascade: bool = False) -> dict[str, Any] | None:
        """删除分组。

        Args:
            gid:     分组 id。
            cascade: False（默认）时组内会话移回「未分组」并保留；
                     True 时连同组内会话（及其消息 / 状态）一并删除。

        Returns:
            {'id': str, 'name': str, 'moved': int, 'deleted_conversation_ids': [str, ...]}；
            分组不存在返回 None。调用方需要用 deleted_conversation_ids 清理
            进程内的会话附属资源（如计划任务）。
        """
        with StorageTransaction('delete_group') as tx, self._Session() as s:
            group = s.get(ConversationGroup, gid)
            if group is None:
                return None
            cids = list(s.execute(
                select(Conversation.id).where(Conversation.group_id == gid)
            ).scalars().all())
            deleted: list[str] = []
            moved = 0
            if cascade and cids:
                s.execute(delete(Message).where(Message.conversation_id.in_(cids)))
                s.execute(delete(ConversationState).where(
                    ConversationState.conversation_id.in_(cids)
                ))
                s.execute(delete(Conversation).where(Conversation.id.in_(cids)))
                deleted = cids
            elif cids:
                s.execute(
                    Conversation.__table__.update()
                    .where(Conversation.group_id == gid)
                    .values(group_id=None)
                )
                moved = len(cids)
            s.delete(group)
            tx.commit(s)
            return {
                'id': gid,
                'name': group.name or '',
                'moved': moved,
                'deleted_conversation_ids': deleted,
            }

    def set_group(self, cids: list[str], group_id: str | None) -> int:
        """把若干会话移入分组（group_id=None 表示移出到「未分组」）。

        不改写会话 updated_at：分组归属属于组织方式，不应把会话顶到列表最前。
        目标分组不存在时返回 0（不写库）；返回实际发生变化的会话数。
        """
        ids = [c for c in (cids or []) if isinstance(c, str) and c]
        if not ids:
            return 0
        with StorageTransaction('set_group') as tx, self._Session() as s:
            if group_id is not None and s.get(ConversationGroup, group_id) is None:
                return 0
            convs = s.execute(
                select(Conversation).where(Conversation.id.in_(ids))
            ).scalars().all()
            changed = 0
            for conv in convs:
                if (conv.group_id or None) == (group_id or None):
                    continue
                conv.group_id = group_id or None
                changed += 1
            if changed:
                if group_id is not None:
                    group = s.get(ConversationGroup, group_id)
                    if group is not None:
                        group.updated_at = time.time()
                tx.commit(s)
            return changed

    # ---------- 写操作 ----------

    def create(
        self,
        role: str,
        model: str,
        effort: str,
        thinking: bool,
        title: str = '',
        cwd: str = '',
        group_id: str | None = None,
        temperature: float | None = None,
        top_p: float | None = None,
        service_tier: str | None = None,
        reasoning_deadline: str | None = None,
    ) -> dict[str, Any]:
        """新建一个空会话。

        Args:
            temperature / top_p: 采样参数；None = 默认（不下发）。
            service_tier: priority 开启 Fast；None = 默认（不下发）。
            reasoning_deadline: 推理时限；未设置时为 24h。
            cwd: 会话工作目录（工具默认执行目录）；空字符串表示未设置，
                引擎回退为进程当前目录 os.getcwd()。
            group_id: 所属分组 id；None / 空串 / 不存在的分组均落入「未分组」。
        """
        now = time.time()
        conv = Conversation(
            id=uuid.uuid4().hex,
            title=title or '',
            title_state='manual' if title else 'new',
            cwd=cwd or '',
            group_id=group_id or None,
            role=role,
            model=model,
            effort=effort,
            thinking=bool(thinking),
            temperature=temperature,
            top_p=top_p,
            service_tier=service_tier,
            reasoning_deadline=reasoning_deadline or DEFAULT_REASONING_DEADLINE,
            created_at=now,
            updated_at=now,
        )
        with StorageTransaction('create', conv.id) as tx, self._Session() as s:
            if conv.group_id and s.get(ConversationGroup, conv.group_id) is None:
                conv.group_id = None   # 分组已被删除：安静落入「未分组」
            s.add(conv)
            self._touch_recent_cwd(s, conv.cwd, now)
            tx.commit(s)
            return self._conv_to_dict(conv)

    def update(
        self, cid: str, *, expected_history_revision: int | None = None, **fields: Any,
    ) -> dict[str, Any] | None:
        """更新会话的设置字段；会话不存在或指定的历史版本不匹配时不写库。

        未知字段忽略；无实际变化不写会话记录。携带非空 ``cwd`` 时即使值未变化，
        也会刷新其最近使用时间。
        """
        with StorageTransaction('update', cid) as tx, self._Session() as s:
            if expected_history_revision is not None:
                # 在校验前取得写锁，防止消息写入穿过校验与设置提交之间的窗口。
                tx.begin_immediate(s)
            conv = s.get(Conversation, cid)
            if conv is None or (
                expected_history_revision is not None and conv.history_revision != expected_history_revision
            ):
                return None
            changed = False
            # 即使重命名为同一个标题，也必须阻断已在后台飞行中的标题请求。
            if 'title' in fields and fields['title'] is not None:
                conv.title_state = 'manual'
                changed = True
            for key, value in fields.items():
                if key in self._SAMPLING_FIELDS:
                    # 采样参数允许显式恢复默认，其余字段 None 表示不修改。
                    if key == 'reasoning_deadline':
                        value = value or DEFAULT_REASONING_DEADLINE
                    if getattr(conv, key) != value:
                        setattr(conv, key, value)
                        changed = True
                elif key in self._SETTING_FIELDS and value is not None and getattr(conv, key) != value:
                    setattr(conv, key, value)
                    changed = True
            recent_cwd = fields.get('cwd') if isinstance(fields.get('cwd'), str) else ''
            if changed:
                conv.updated_at = time.time()
            if recent_cwd.strip():
                self._touch_recent_cwd(s, recent_cwd, time.time())
            if changed or recent_cwd.strip():
                tx.commit(s)
            return self._conv_to_dict(conv)

    def branch(
        self, cid: str, through_seq: int, *, public: bool = False, window: bool = False,
        expected_history_revision: int | None = None,
    ) -> dict[str, Any] | None:
        """从源会话开头复制到指定消息（含）并创建独立分支。

        新会话继承标题、角色、模型参数、工作目录与所属分组；累计 usage 和
        conversation_state 不复制，避免把源分支费用或运行状态重复计入。
        消息及其结构化字段在同一事务内逐行复制，源会话保持不变。

        Args:
            cid: 源会话 id。
            through_seq: 最后一条需复制的消息的零基绝对位置（包含该条，不是存储 seq）。
            public: 旧式完整返回是否使用公开视图。
            window: 返回公开的最近历史页，而非完整历史。
            expected_history_revision: 指定时在复制事务内校验源历史版本。

        Returns:
            新会话的完整历史或最近页；源会话不存在时返回 None。

        Raises:
            IndexError: through_seq 越界或源会话在该位置没有消息。
            HistoryConflict: 指定的源历史版本已过期。
        """
        if isinstance(through_seq, bool) or not isinstance(through_seq, int) or not 0 <= through_seq < 2**63 - 1:
            raise IndexError('消息序号越界')

        now = time.time()
        with self._immediate_session('branch', cid, expected=(HistoryConflict, IndexError)) as s:
            source = s.get(Conversation, cid)
            if source is None:
                return None
            if expected_history_revision is not None and source.history_revision != expected_history_revision:
                raise HistoryConflict(source.history_revision)
            source_msgs = s.execute(
                select(Message)
                .where(Message.conversation_id == cid)
                .order_by(Message.seq, Message.id).limit(through_seq + 1)
            ).scalars().all()
            if len(source_msgs) != through_seq + 1:
                raise IndexError('消息序号越界')

            suffix = '（分支）'
            base_title = source.title or '新对话'
            title = (
                base_title[:120]
                if base_title.endswith(suffix)
                else base_title[:120 - len(suffix)] + suffix
            )
            branch_conv = Conversation(
                id=uuid.uuid4().hex,
                title=title,
                title_state='manual',
                cwd=source.cwd or '',
                group_id=source.group_id or None,   # 分支留在源会话所属分组
                role=source.role,
                model=source.model,
                effort=source.effort,
                thinking=bool(source.thinking),
                temperature=source.temperature,
                top_p=source.top_p,
                service_tier=source.service_tier,
                reasoning_deadline=source.reasoning_deadline,
                created_at=now,
                updated_at=now,
            )
            s.add(branch_conv)
            for m in source_msgs:
                s.add(Message(
                    conversation_id=branch_conv.id,
                    seq=m.seq,
                    role=m.role,
                    content=m.content,
                    reasoning_content=m.reasoning_content,
                    reasoning_summary=m.reasoning_summary,
                    tool_calls=m.tool_calls,
                    tool_call_id=m.tool_call_id,
                    tool_results=m.tool_results,
                    image_inputs=m.image_inputs,
                    image_outputs=m.image_outputs,
                    response_items=m.response_items,
                    response_origin=m.response_origin,
                    timing=m.timing,
                    user_meta=m.user_meta,
                ))
            # 分支只继承工具策略与已复制消息实际引用的附件授权，不复制运行状态/费用。
            aids = {f.get('id') for m in source_msgs for f in ((_loads(m.user_meta) or {}).get('files') or [])
                    if isinstance(f, dict) and f.get('id')}
            s.flush()
            states = s.execute(select(ConversationState).where(
                ConversationState.conversation_id == cid,
                ConversationState.namespace.in_(['tool_policy', 'attachments']),
            )).scalars().all()
            for state in states:
                if state.namespace == 'tool_policy' or state.key in aids:
                    s.add(ConversationState(conversation_id=branch_conv.id, namespace=state.namespace,
                                            key=state.key, value=state.value, updated_at=now))

            if not window:
                data = self._conv_to_dict(branch_conv)
                data['messages'] = [self._msg_to_dict(m, public) for m in source_msgs]
                return data
            branch_id = branch_conv.id
        return self.get_history_page(branch_id)

    def save_messages(self, cid: str, messages: list[dict]) -> dict[str, Any] | None:
        """覆盖会话消息历史（服务端 seq 是完整真相），结果与整段重写等价。

        写入是增量的：与已落库消息逐行比对，只删除首个差异处及之后的旧行、
        写入新行。工具轮通常只追加消息，每轮写入量因此与新增消息成正比而非与
        整段历史成正比；编辑 / 截断 / 旧消息被改写时同样从差异处起重写。

        标题为空时取第一条非空用户消息作为默认标题，同时刷新 updated_at。
        """
        if not isinstance(messages, list):
            return None
        msgs = [dict(m) for m in messages]
        rows = [_message_row(m) for m in msgs]
        # BEGIN IMMEDIATE 内「读已落库行 → 比对 → 只写差异」，
        # 比对基准不会被并发写者改动，最终内容恒等于 msgs。
        with self._immediate_session('save_messages', cid) as s:
            conv = s.get(Conversation, cid)
            if conv is None:
                return None
            stored = s.execute(
                select(Message.seq, Message.id, *(getattr(Message, name) for name in _MESSAGE_FIELDS))
                .where(Message.conversation_id == cid)
                .order_by(Message.seq, Message.id)
            ).all()
            keep = 0
            for row, new in zip(stored, rows):
                if tuple(row)[2:] != new:
                    break
                keep += 1
            if keep < len(stored):
                first = stored[keep]
                s.execute(delete(Message).where(Message.conversation_id == cid, or_(
                    Message.seq > first.seq, (Message.seq == first.seq) & (Message.id >= first.id),
                )))
            next_seq = stored[keep - 1].seq + 1 if keep else 0
            for i in range(keep, len(rows)):
                seq = min(next_seq + i - keep, 2**63 - 1)
                s.add(Message(conversation_id=cid, seq=seq, **dict(zip(_MESSAGE_FIELDS, rows[i]))))
            if keep < len(stored) or keep < len(rows):
                conv.history_revision += 1
                s.add(HistoryChange(conversation_id=cid, revision=conv.history_revision,
                                    start_ordinal=keep, previous_total=len(stored)))
                s.execute(delete(HistoryChange).where(
                    HistoryChange.conversation_id == cid,
                    HistoryChange.revision <= conv.history_revision - HISTORY_JOURNAL_LIMIT,
                ))
            if not conv.title:
                conv.title = self._auto_title(msgs)
            conv.updated_at = time.time()
            data = self._conv_to_dict(conv)
        data['messages'] = [dict(m) for m in msgs]
        # 回调只能在事务退出之后执行；失败不影响已接收消息。
        callback = getattr(self, 'title_generator', None)
        if callback is not None and any(m.get('role') == 'user' for m in msgs):
            try:
                callback(cid, msgs)
            except Exception as exc:
                storage_event('storage.title.submit.failed', level='WARNING', cid=cid, exc=exc)
        return data

    def claim_title(self, cid: str) -> bool:
        with self._immediate_session('claim_title', cid) as s:
            result = s.execute(Conversation.__table__.update().where(
                Conversation.id == cid, Conversation.title_state == 'new',
            ).values(title_state='pending'))
            return result.rowcount == 1

    def finish_title(self, cid: str, title: str | None) -> bool:
        # Compare-and-set：手动重命名/删除发生后，后台结果永远不能覆盖或复活。
        values = {'title_state': 'generated'}
        if title:
            values['title'] = title[:120]
            values['updated_at'] = time.time()
        with self._immediate_session('finish_title', cid) as s:
            result = s.execute(Conversation.__table__.update().where(
                Conversation.id == cid, Conversation.title_state == 'pending',
            ).values(**values))
            return result.rowcount == 1

    @contextmanager
    def _immediate_session(self, operation='write', cid=None, *, invocation_id=None, expected=()):
        """以 `BEGIN IMMEDIATE` 开启的写事务（串行化「读 JSON → 改 → 写回」）。

        SQLite/WAL 是**单写者**模型：默认的 deferred 事务先拿读锁，两个并发
        的 read-modify-write 会同时读到同一份 usage，后提交者覆盖前者 ——
        这正是「子代理并发计费丢更新」的根因。`BEGIN IMMEDIATE` 在事务开始
        就取得写锁，第二个写者阻塞到 busy_timeout（见连接 PRAGMA）后再读，
        因此读到的一定是已提交的最新值。读事务不受影响（WAL 读写不互斥）。
        """
        observe = StorageTransaction(operation, cid, invocation_id=invocation_id, expected=expected)
        with observe as tx, self._Session() as s:
            # pysqlite 只在 DML 前隐式 BEGIN；此处显式声明后它不会再重复开启事务。
            tx.begin_immediate(s)
            try:
                yield s
                tx.commit(s)
            except BaseException:
                s.rollback()
                raise

    def save_usage(
        self,
        cid: str,
        usage: dict,
        model: str | None = None,
        *,
        label: str = '',
        context_limit: int | None = None,
        update_context: bool = True,
        scope: str = SCOPE_MAIN,
        scope_id: str | None = None,
        invocation_id: str | None = None,
        unknown: bool = False,
        unknown_reason: str = '',
    ) -> dict | None:
        """增量写回会话 Token 摘要、逐轮明细与累计开销。

        usage 形如：
            {'tokens': int, 'hit': int, 'miss': int, 'completion': int, 'write': int,
             'total_hit': int, 'total_miss': int, 'total_completion': int, 'total_write': int}
        tokens / hit / miss / completion / write 为最新一轮的统计（覆盖）；
        total_* 为本轮增量，与历史累计合并。本轮开销按「实际使用的模型」
        单价（model 参数优先，缺省取会话当前 model）计算增量，累计到
        total_cost（元，真实计费：切换模型不影响历史金额）。

        每次调用同时向 history 追加一条逐模型轮次记录，供前端展示本会话
        每一轮的 hit / miss / out / write / cost；label 是该轮回复摘要，
        context_limit 固化该轮模型的上下文上限，避免切换模型后比例失真。
        ``update_context=False`` 用于不参与主对话上下文的独立辅助请求：累计费用与
        history 正常增加，但不覆盖主对话当前上下文水位。
        旧会话没有 history 时不反推历史，避免伪造逐轮数据。

        Args:
            scope: ``'main'`` | ``'subagent'``。子代理用量单独统计（scopes/subagents），
                **不并入主对话 total_\\*、也不覆盖主上下文水位**，但其已知费用计入
                会话总费用 ``total_cost``。
            scope_id: 子代理 ID（scope='subagent' 时用于按子任务累计 task_cost）。
            invocation_id: **一次真实上游 HTTP 请求**的身份。同一 ID 只记一次
                （重复到达的 usage 不会双计）；每次真实重试都必须使用新 ID。
            unknown: 本次调用费用不可知（断流没拿到 usage、或模型未登记单价）。
                记为 ``cost=None`` 的账本行并累加 ``unknown_cost_attempts``，
                绝不按 0 元当作免费。

        Returns:
            合并后的 usage dict（含 total_cost / history / scopes / subagents），
            供引擎注入流式 usage 段；参数非法 / 会话不存在返回 None。
        """
        if not isinstance(usage, dict):
            return None
        clean = {k: int(v) for k, v in usage.items() if k in _USAGE_INPUT_KEYS}
        if not clean and not unknown:
            return None
        # 旧调用者没有 cache_known，沿用原口径；整次无 usage 与缺少缓存细分不同。
        cache_known = usage.get('cache_known') is not False and not unknown
        if not cache_known and not unknown:
            clean['total_cache_unknown_tokens'] = clean.get('cache_unknown_tokens', 0)
        scope = SCOPE_SUBAGENT if scope == SCOPE_SUBAGENT else SCOPE_MAIN
        # 子代理上下文与主对话上下文互不相干，绝不允许覆盖主水位
        if scope == SCOPE_SUBAGENT:
            update_context = False
        with (_usage_result(cid, invocation_id, scope) as result,
              self._immediate_session('save_usage', cid, invocation_id=invocation_id) as s):
            conv = s.get(Conversation, cid)
            if conv is None:
                return None
            merged = _normalize_usage(_loads(conv.usage))
            # 幂等：同一次真实请求的 usage 可能重复到达（流内重复、恢复重放），
            # 只认第一条；真实的新请求一定带新的 invocation_id。
            if invocation_id and any(
                isinstance(item, dict) and item.get('invocation_id') == invocation_id
                for item in merged['history']
            ):
                result['status'] = 'duplicate'
                return merged

            actual_model = model or conv.model
            turn_cost = None if unknown else compute_cost_known(
                clean.get('total_hit', 0),
                clean.get('total_miss', 0) + clean.get('total_cache_unknown_tokens', 0),
                clean.get('total_completion', 0),
                model=actual_model,
                write=clean.get('total_write', 0),
            )
            cost_known = turn_cost is not None
            compact_label = ' '.join(str(label or '').split())[:180]
            turn_entry: dict[str, Any] = {
                'index': len(merged['history']) + 1,
                'label': compact_label,
                'model': actual_model,
                'context_limit': max(0, int(context_limit or 0)),
                'tokens': clean.get('tokens', 0),
                'hit': clean.get('hit', 0),
                'miss': clean.get('miss', 0),
                'cache_known': cache_known,
                'cache_unknown_tokens': clean.get('cache_unknown_tokens', 0),
                'completion': clean.get('completion', 0),
                'write': clean.get('write', 0),
                'cost': turn_cost,          # None = 费用未知（未定价 / 无 usage）
                'cost_known': cost_known,
                'scope': scope,
                'scope_id': scope_id,
                'invocation_id': invocation_id,
            }
            if unknown:
                # tokens 一律留 0 并显式标记「未计量」，不伪造用量数字
                turn_entry['unknown'] = True
                turn_entry['tokens_known'] = False
                if unknown_reason:
                    turn_entry['reason'] = ' '.join(str(unknown_reason).split())[:200]

            if update_context:
                if not unknown:
                    merged['cache_known'] = cache_known
                    merged['cache_unknown_tokens'] = clean.get('cache_unknown_tokens', 0)
                for key in _USAGE_TURN_KEYS:
                    if key in clean:
                        merged[key] = clean[key]
            if scope == SCOPE_MAIN:
                for key in _USAGE_TOTAL_KEYS:
                    merged[key] += clean.get(key, 0)

            stats = merged['scopes'][scope]
            for key in _USAGE_TOTAL_KEYS:
                stats[key] += clean.get(key, 0)
            stats['invocations'] += 1
            stats['total_cost'] = round(stats['total_cost'] + (turn_cost or 0.0), 6)
            if not cost_known:
                stats['unknown_cost_attempts'] += 1
                stats['cost_complete'] = False

            if scope == SCOPE_SUBAGENT and scope_id:
                sub = {**_empty_subagent_stats(actual_model),
                       **(merged['subagents'].get(scope_id) or {})}
                if actual_model:
                    sub['model'] = actual_model
                for key in _USAGE_TOTAL_KEYS:
                    sub[key] = sub.get(key, 0) + clean.get(key, 0)
                # 与 subagent done 段的 tokens 口径一致：各轮 total_tokens 之和
                sub['tokens'] += clean.get('tokens', 0)
                sub['invocations'] += 1
                sub['cost'] = round(sub['cost'] + (turn_cost or 0.0), 6)
                if not cost_known:
                    sub['unknown_cost_attempts'] += 1
                    sub['cost_complete'] = False
                merged['subagents'][scope_id] = sub

            # 会话总费用 = 全部作用域的**已知**费用合计；未知部分单独计数
            merged['total_cost'] = round(merged['total_cost'] + (turn_cost or 0.0), 6)
            if not cost_known:
                merged['unknown_cost_attempts'] += 1
                merged['cost_complete'] = False
            merged['history'] = [*merged['history'], turn_entry]

            conv.usage = _dumps(merged)
            conv.updated_at = time.time()
            result['status'] = 'unknown' if unknown else ('known' if cost_known else 'unpriced')
            if conv.usage is None:
                result['status'] = 'serialization_failed'
            return merged

    def save_unknown_usage(
        self,
        cid: str,
        *,
        model: str | None = None,
        label: str = '',
        context_limit: int | None = None,
        scope: str = SCOPE_MAIN,
        scope_id: str | None = None,
        invocation_id: str | None = None,
        reason: str = '',
    ) -> dict | None:
        """登记一次「确实发生、但用量不可知」的上游请求。

        典型场景：流在返回 usage 之前断掉、上游根本不报 usage、模型未登记单价。
        这些调用**已经花了钱**，不能当免费：记一条 cost=None 的账本行，
        并把会话计量标记为不完整（cost_complete=false）。
        """
        return self.save_usage(
            cid,
            {key: 0 for key in _USAGE_INPUT_KEYS},
            model,
            label=label,
            context_limit=context_limit,
            update_context=False,
            scope=scope,
            scope_id=scope_id,
            invocation_id=invocation_id,
            unknown=True,
            unknown_reason=reason,
        )

    # ---------- 会话级 KV 状态（通用状态存储，namespace 隔离语义） ----------

    def get_state(self, cid: str, namespace: str, key: str = '') -> Any | None:
        """读取一条状态值（反序列化后的 JSON）；不存在返回 None。"""
        with StorageTransaction('get_state', cid), self._Session() as s:
            row = s.execute(
                select(ConversationState).where(
                    ConversationState.conversation_id == cid,
                    ConversationState.namespace == namespace,
                    ConversationState.key == key,
                )
            ).scalar_one_or_none()
            return _loads(row.value) if row is not None else None

    def set_state(self, cid: str, namespace: str, key: str, value: Any) -> None:
        """写入 / 覆盖一条状态值（自动序列化为 JSON 文本，行级事务）。"""
        raw = _dumps(value)
        if raw is None:
            return
        # 首次写入也串行化，防止并发开关/快照产生相同唯一键的双 INSERT。
        with self._immediate_session('set_state', cid) as s:
            row = s.execute(
                select(ConversationState).where(
                    ConversationState.conversation_id == cid,
                    ConversationState.namespace == namespace,
                    ConversationState.key == key,
                )
            ).scalar_one_or_none()
            now = time.time()
            if row is None:
                s.add(ConversationState(
                    conversation_id=cid,
                    namespace=namespace,
                    key=key,
                    value=raw,
                    updated_at=now,
                ))
            else:
                row.value = raw
                row.updated_at = now

    def delete_state(self, cid: str, namespace: str, key: str = '') -> bool:
        """原子删除一条状态；只有实际删除的一方返回 True。"""
        with self._immediate_session('delete_state', cid) as s:
            result = s.execute(delete(ConversationState).where(
                ConversationState.conversation_id == cid,
                ConversationState.namespace == namespace,
                ConversationState.key == key,
            ))
            return result.rowcount == 1

    def clear_namespace(self, cid: str, namespace: str) -> int:
        """清空某会话某 namespace 下的全部状态；返回删除行数。"""
        with StorageTransaction('clear_namespace', cid) as tx, self._Session() as s:
            result = s.execute(
                delete(ConversationState).where(
                    ConversationState.conversation_id == cid,
                    ConversationState.namespace == namespace,
                )
            )
            tx.commit(s)
            return result.rowcount or 0

    def get_namespace(self, cid: str, namespace: str) -> list[dict[str, Any]]:
        """读取某会话某 namespace 下的全部状态行。

        Returns:
            [{'key': str, 'value': Any, 'updated_at': float}, ...]
            按行插入顺序（自增 id 升序）排列，即创建顺序。
        """
        with StorageTransaction('get_namespace', cid), self._Session() as s:
            rows = s.execute(
                select(ConversationState)
                .where(
                    ConversationState.conversation_id == cid,
                    ConversationState.namespace == namespace,
                )
                .order_by(ConversationState.id)
            ).scalars().all()
            return [
                {'key': r.key, 'value': _loads(r.value), 'updated_at': r.updated_at}
                for r in rows
            ]

    def delete(self, cid: str) -> bool:
        """删除会话（级联删除消息与状态）；不存在返回 False。"""
        with StorageTransaction('delete', cid) as tx, self._Session() as s:
            conv = s.get(Conversation, cid)
            if conv is None:
                return False
            s.execute(delete(Message).where(Message.conversation_id == cid))
            s.execute(delete(ConversationState).where(ConversationState.conversation_id == cid))
            s.delete(conv)
            tx.commit(s)
            return True
