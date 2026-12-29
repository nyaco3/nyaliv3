"""历史会话数据库模型（Flask-SQLAlchemy 风格，未绑定 Flask app）。

表结构：
    conversation_groups —— 会话分组（id / 名称 / 时间戳）
    conversations —— 会话元数据（id / 标题 / 场景 / 模型参数 / 时间戳 / 所属分组）
    messages      —— 会话消息（外键 conversation_id，seq 保序）

结构化字段（tool_calls / tool_results / image_inputs）以 JSON 文本存储，
序列化 / 反序列化由 server/conversations.py 负责。

存储位置：server/conversations.db（SQLite，WAL 模式 + 行级事务）。
"""

from __future__ import annotations

from contextlib import contextmanager
import re
from time import monotonic_ns

from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import text

from observability import bind, emit

db = SQLAlchemy()
DEFAULT_REASONING_DEADLINE = '24h'


def storage_event(event: str, *, cid=None, invocation_id=None, **fields) -> None:
    """只关联本项目生成的 UUID hex；路由参数、旧 ID 不作为自由文本输出。"""
    try:
        ids = {key: value for key, value in (
            ('conversation_id', cid), ('invocation_id', invocation_id),
        ) if isinstance(value, str) and re.fullmatch(r'[0-9a-f]{32}', value)}
        with bind(**ids):
            emit(event, **fields)
    except Exception:
        # 日志故障不能改变已提交的写操作或遮蔽原始异常。
        pass


@contextmanager
def storage_init(kind: str):
    started = monotonic_ns()
    try:
        yield
    except Exception as exc:
        storage_event('storage.init.failed', level='ERROR', kind=kind, exc=exc,
                      elapsed_ms=(monotonic_ns() - started) // 1_000_000)
        raise
    storage_event('storage.initialized', kind=kind, elapsed_ms=(monotonic_ns() - started) // 1_000_000)


class StorageTransaction:
    """只观察原事务边界；退出 Session、释放锁后至多发一条慢/失败事件。"""

    def __init__(self, operation, cid=None, *, invocation_id=None, expected=()):
        self.operation = operation
        self.cid = cid
        self.invocation_id = invocation_id
        self.expected = expected
        self.phase = 'transaction'
        self.wait_ms = 0

    def __enter__(self):
        self.started = monotonic_ns()
        return self

    def begin_immediate(self, session):
        self.phase = 'begin'
        started = monotonic_ns()
        try:
            session.execute(text('BEGIN IMMEDIATE'))
        finally:
            self.wait_ms = (monotonic_ns() - started) // 1_000_000
        self.phase = 'transaction'

    def commit(self, session):
        self.phase = 'commit'
        session.commit()
        self.phase = 'transaction'

    def __exit__(self, exc_type, exc, tb):
        elapsed_ms = (monotonic_ns() - self.started) // 1_000_000
        failed = isinstance(exc, Exception) and not isinstance(exc, self.expected)
        if not failed and self.wait_ms < 250 and elapsed_ms < 1000:
            return
        fields = dict(operation=self.operation, cid=self.cid, invocation_id=self.invocation_id,
                      elapsed_ms=elapsed_ms, wait_ms=self.wait_ms)
        if failed:
            storage_event(f'storage.{self.phase}.failed', level='ERROR', exc=exc, **fields)
        elif elapsed_ms >= 1000:
            storage_event('storage.transaction.slow', level='WARNING', **fields)
        else:
            storage_event('storage.lock.wait', level='WARNING', **fields)


class ConversationGroup(db.Model):
    """会话分组表（用户自建的会话文件夹）。

    分组与会话是一对多关系：``conversations.group_id`` 指向本表，NULL 表示
    「未分组」。删除分组时由 ``ConversationStore.delete_group`` 显式处理组内
    会话（移回未分组或级联删除），不依赖数据库外键行为。
    """

    __tablename__ = 'conversation_groups'

    id = db.Column(db.String(32), primary_key=True)
    name = db.Column(db.String(40), nullable=False, default='')
    created_at = db.Column(db.Float, nullable=False)
    updated_at = db.Column(db.Float, nullable=False, index=True)


class Conversation(db.Model):
    """会话元数据表。"""

    __tablename__ = 'conversations'

    id = db.Column(db.String(32), primary_key=True)
    title = db.Column(db.String(120), default='', nullable=False)
    # new -> pending -> generated；manual 永不被后台标题覆盖。
    title_state = db.Column(db.String(16), default='new', nullable=False)
    # 所属分组；NULL 表示未分组（旧会话升级后的默认状态）。
    # 分组删除时由存储层显式改写本列，不依赖 SQLite 的级联行为。
    group_id = db.Column(
        db.String(32),
        db.ForeignKey('conversation_groups.id', ondelete='SET NULL'),
        nullable=True,
        index=True,
    )
    # 会话工作目录：该会话内工具（shell_exec / glob 等）的默认执行目录。
    # 空字符串表示未设置 → 引擎回退为进程当前目录 os.getcwd()。
    cwd = db.Column(db.String(1024), nullable=False, default='')
    role = db.Column(db.String(64), nullable=False)
    model = db.Column(db.String(64), nullable=False)
    effort = db.Column(db.String(16), nullable=False, default='high')
    thinking = db.Column(db.Boolean, nullable=False, default=True)
    # 采样参数：NULL = 未设置（不下发，沿用上游默认）；仅对主对话生效。
    temperature = db.Column(db.Float, nullable=True)
    top_p = db.Column(db.Float, nullable=True)
    service_tier = db.Column(db.String(16), nullable=True)
    reasoning_deadline = db.Column(db.String(64), nullable=False, server_default=DEFAULT_REASONING_DEADLINE)
    # 只在该会话的已持久化消息变更时递增，不跟随设置或计费变更。
    history_revision = db.Column(db.Integer, nullable=False, server_default=text('0'))
    created_at = db.Column(db.Float, nullable=False)
    updated_at = db.Column(db.Float, nullable=False, index=True)
    # Token 用量摘要（JSON 文本）：{prompt, hit, miss, completion,
    # total_hit, total_miss, total_completion}，由引擎每轮结束时写回，
    # 供前端恢复会话时还原「上下文占用 + 累计开销」。
    usage = db.Column(db.Text, nullable=True)


class HistoryChange(db.Model):
    """有限的历史修订日志：记录变更前的条数及稳定前缀长度。"""

    __tablename__ = 'conversation_history_changes'

    conversation_id = db.Column(
        db.String(32), db.ForeignKey('conversations.id', ondelete='CASCADE'), primary_key=True,
    )
    revision = db.Column(db.Integer, primary_key=True)
    start_ordinal = db.Column(db.Integer, nullable=False)
    previous_total = db.Column(db.Integer, nullable=False)


class Message(db.Model):
    """会话消息表（同一会话内按 seq 升序排列）。"""

    __tablename__ = 'messages'
    __table_args__ = (
        # 读取 / 列表预览 / 增量落库都按 seq 访问同一会话的消息；
        # 前缀 conversation_id 同时服务按会话过滤与外键级联删除。
        db.Index('ix_messages_conversation_seq', 'conversation_id', 'seq'),
    )

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    conversation_id = db.Column(
        db.String(32),
        db.ForeignKey('conversations.id', ondelete='CASCADE'),
        nullable=False,
    )
    seq = db.Column(db.Integer, nullable=False)
    role = db.Column(db.String(16), nullable=False)
    content = db.Column(db.Text, nullable=False, default='')
    user_meta = db.Column(db.Text, nullable=True)  # version=1，服务端冻结的时间/Skill/附件
    reasoning_content = db.Column(db.Text, nullable=True)
    # 隐式 CoT 可见摘要（JSON 字符串数组），与详细 reasoning_content 分离。
    reasoning_summary = db.Column(db.Text, nullable=True)
    tool_calls = db.Column(db.Text, nullable=True)      # JSON 文本
    tool_call_id = db.Column(db.String(128), nullable=True)
    tool_results = db.Column(db.Text, nullable=True)    # JSON 文本
    # read_image 生成的持久化 Artifact 引用（JSON 数组，不含图片 Base64）。
    image_inputs = db.Column(db.Text, nullable=True)
    # 模型原生图片生成结果引用（JSON 数组，仅保存文件元数据）。
    image_outputs = db.Column(db.Text, nullable=True)
    # Responses API 原始 output items（JSON 文本）：保存 reasoning item（含 GPT
    # encrypted_content）/ function_call / message，跨工具轮原样回传以维持推理状态。
    # 仅服务端使用，不在前端渲染；旧会话为空。
    response_items = db.Column(db.Text, nullable=True)
    # 生成 response_items 时捕获的兼容域快照；仅服务端使用，旧消息为空。
    response_origin = db.Column(db.Text, nullable=True)
    # 本条 assistant 消息对应模型请求的耗时统计（JSON：total_ms / ttft_ms / tps ...）。
    # 仅供前端展示，绝不发送给模型。
    timing = db.Column(db.Text, nullable=True)


class ConversationState(db.Model):
    """会话级 KV 状态表（通用状态存储）。

    按 (conversation_id, namespace, key) 唯一寻址一行，value 为 JSON 文本。
    namespace 隔离不同语义的状态（如 'todo' / 未来的 'affinity' / 'game_state'），
    新增一种状态只需使用新的 namespace，无需建表迁移。
    行级事务：单条变更只重写对应行，互不干扰。

    删除会话时通过外键级联自动清理（需 PRAGMA foreign_keys=ON，已启用）。
    """

    __tablename__ = 'conversation_state'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    conversation_id = db.Column(
        db.String(32),
        db.ForeignKey('conversations.id', ondelete='CASCADE'),
        nullable=False,
        index=True,
    )
    namespace = db.Column(db.String(64), nullable=False)
    key = db.Column(db.String(128), nullable=False, default='')
    value = db.Column(db.Text, nullable=False)          # JSON 文本
    updated_at = db.Column(db.Float, nullable=False)

    __table_args__ = (
        db.UniqueConstraint('conversation_id', 'namespace', 'key', name='uq_state_cid_ns_key'),
    )


class AppSetting(db.Model):
    """应用级（用户级）全局 KV 设置表。

    与 ``ConversationState`` 的区别：后者按会话隔离，本表是**全局唯一**的
    用户偏好，不随会话创建 / 删除变化（如工具权限授予策略、审批模型）。

    按 (namespace, key) 唯一寻址一行，value 为 JSON 文本；新增一类设置只需
    使用新的 namespace，无需建表迁移。行级事务：单条变更只重写对应行。
    """

    __tablename__ = 'app_settings'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    namespace = db.Column(db.String(64), nullable=False)
    key = db.Column(db.String(128), nullable=False, default='')
    value = db.Column(db.Text, nullable=False)          # JSON 文本
    updated_at = db.Column(db.Float, nullable=False)

    __table_args__ = (
        db.UniqueConstraint('namespace', 'key', name='uq_app_setting_ns_key'),
    )


class RecentCwd(db.Model):
    """最近使用的会话工作目录。

    该表不关联会话，避免用户删除历史会话后丢失可复用的工作目录。
    ``cwd`` 作为去重键，``last_used_at`` 用于按最近使用时间排序。
    """

    __tablename__ = 'recent_cwds'

    cwd = db.Column(db.String(1024), primary_key=True)
    last_used_at = db.Column(db.Float, nullable=False, index=True)
