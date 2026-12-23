"""RunManager：把 Agent 回合的执行生命周期从 HTTP 请求上摘下来。

设计要点（档位 2）：

1. **执行在后台线程**。`submit()` 接受一个「在 worker 线程内构造引擎生成器」
   的工厂，worker 负责 drain 该生成器，并把每个事件追加进会话事件缓冲。
   HTTP 请求只负责提交命令与订阅事件；客户端断开只结束订阅，不再关闭引擎。
2. **会话级单调事件序号**。`seq` 在同一 conversation 内跨回合连续递增，
   前端只需维护一个游标即可重连补播。
3. **同一会话至多一个活跃 Run**。冲突时立即返回错误而不是排队阻塞，
   避免两个浏览器各拿一份旧历史先后覆盖。
4. **挂起不占线程**。引擎遇到 question/confirm 时本就会保存 pending 状态并
   结束生成器，因此 worker 直接退出、Run 进入 `waiting_input`；用户回答后
   由 `/answer` 提交一个新的 resume 段，事件继续写入同一会话序列。
5. **协作取消**。worker 是生成器的唯一驱动者，置位 cancel 后在下一次事件
   到达时 break 并 `gen.close()`，触发与「浏览器断开」完全相同的收尾路径
   （关闭模型流、部分内容落库），因此引擎本身无需改造。

内存缓冲按会话 LRU 保留；被挤出或服务重启后，订阅端会收到 `reset` 段，
前端据此回落到 `GET /run?replay=1` 的根回合快照。

6. **根回合恢复快照（recovery）**。原始事件环形缓冲只保证「短时间内按游标
   续读」；一旦逐 token 的 delta 把缓冲挤满，早期事件就再也回放不出来。
   因此每个**根回合**（一次用户发言引发的整段执行，含其后的全部挂起恢复段）
   额外维护一份 `_RootSnapshot`：
   - `messages`：本根回合开始时提交给引擎的消息前缀（含本轮最新用户消息），
     只保留公开字段，绝不外泄 `response_items` 等内部状态；
   - `events`：同一批公开事件的**无损压缩**副本——同来源（主回合 / 各子代理）
     的相邻同类增量段合并（seq 取最新），结构 / 轮次 / 授权 / 计费边界绝不合并，
     同来源内顺序保持原样（并行子代理交错到达时仍可压缩，见 `_RootSnapshot`）；
   - `cursor`：快照覆盖到的最后一个 seq，前端据此 `GET /events?since=cursor`
     无缝接续。
   快照不受事件环形缓冲淘汰影响，也不保存原始逐 token delta。
"""

from __future__ import annotations

import copy
import queue
import threading
import time
import uuid
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from typing import Any, Callable, ContextManager, Generator, Iterable, Iterator

from message import MessageSeq
from message_format import freeze_user_meta
from observability import bind, emit, snapshot

from ..activity import conversation_activity
from ..model_retry import RetryControl, use_retry_control
from .children import ChildRegistry, use_children

# worker 内构造的引擎事件生成器（run_agent / resume_agent）
EventGen = Generator[dict, None, Any]
Factory = Callable[['Run'], EventGen]

_current_run: ContextVar[tuple[RunManager, Run] | None] = ContextVar('current_run', default=None)


def apply_run_user_messages(
    seq: MessageSeq, conversation_id: str | None, cancel_event: threading.Event | None,
    *, ending: bool, persist: Callable[[MessageSeq], bool],
) -> bool:
    """Expose the root inbox only to the engine running in its owning worker."""
    current = _current_run.get()
    if current is None:
        return False
    manager, run = current
    if run.conversation_id != conversation_id or run.cancel is not cancel_event:
        return False
    return manager._apply_user_messages(run, seq, ending=ending, persist=persist)

ACTIVE_STATUS = ('queued', 'running')
BUSY_STATUS = ('queued', 'running', 'waiting_input')

# 仅用于流控/边界标记，不是引擎产出的对话内容
CONTROL_TYPES = ('run_start', 'run_end', 'run_wait', 'reset', 'ping')
# 让订阅迭代结束的边界事件
TERMINAL_TYPES = ('run_end',)

DEFAULT_BUFFER_EVENTS = 4000      # 每会话保留的事件条数
DEFAULT_QUEUE_SIZE = 2000         # 单个订阅者的积压上限（超出即断订阅让其重连）
DEFAULT_MAX_CONVERSATIONS = 64    # 保留事件缓冲的会话数（LRU）
DEFAULT_MAX_WORKERS = 16
SUBSCRIBE_PING_SECONDS = 10.0

# 根回合快照的事件条数上限（压缩后；纯防御，正常回合远达不到）
DEFAULT_RECOVERY_MAX_EVENTS = 20000

# 允许做「相邻同类增量合并」的事件类型。
# 其余类型（round_start / retry / tool_result / question / confirm /
# question_answered / usage / finish / error / image / state / run_* …）
# 都是结构、轮次、授权或计费边界，合并会丢掉语义，必须原样保留。
MERGEABLE_TYPES = ('content', 'reasoning', 'reasoning_summary', 'tool')

# recovery.messages 只保留这些公开字段：response_items（Responses 内部推理
# 状态，可能含 encrypted_content）与任何下划线前缀内部字段一律不外泄。
PUBLIC_MESSAGE_FIELDS = (
    'role', 'content', 'reasoning_content', 'reasoning_summary',
    'tool_calls', 'tool_call_id', 'tool_results',
    'image_inputs', 'image_outputs',
)


def _public_message(message: dict) -> dict:
    """消息 → 只含公开字段的深拷贝（供 recovery.messages 回放前缀）。"""
    out: dict[str, Any] = {}
    for key in PUBLIC_MESSAGE_FIELDS:
        if key in message:
            out[key] = copy.deepcopy(message[key])
    out.setdefault('role', 'user')
    out.setdefault('content', '')
    return out


def _history_start_index(messages: list[dict]) -> int:
    """本根回合「新消息」在 messages 中的起始下标。

    正常回合的最后一条就是本轮用户消息，返回 ``len - 1``；
    其余情况（计划任务已把触发说明并入前缀、或前缀为空）返回 ``len``，
    表示前缀整体属于历史。
    """
    if messages and messages[-1].get('role') == 'user':
        return len(messages) - 1
    return len(messages)


def _identity(event: dict, skip: tuple[str, ...]) -> dict:
    """事件的「身份字段」：除增量内容与 seq 外的全部字段。"""
    return {k: v for k, v in event.items() if k not in skip}


def _merge_delta(prev: dict, event: dict) -> dict | None:
    """相邻同类增量段的无损合并；不可合并返回 None。

    合并只发生在**完全同源**的相邻段之间（同类型、同作用域、同 id/轮次
    标识），内容按序拼接、``seq`` 取最新。``new=True`` 永远是新块边界，
    绝不与上一段粘连；结构 / 轮次 / 授权边界类型根本不参与合并。
    """
    etype = event.get('type')
    if not etype or etype != prev.get('type'):
        return None

    if etype == 'subagent':
        # 子代理过程段：包装层字段必须一致，内层 sub 自身可合并才合并
        prev_sub, sub = prev.get('sub'), event.get('sub')
        if not isinstance(prev_sub, dict) or not isinstance(sub, dict):
            return None
        if _identity(prev, ('sub', 'seq')) != _identity(event, ('sub', 'seq')):
            return None
        merged_sub = _merge_delta(prev_sub, sub)
        if merged_sub is None:
            return None
        merged = dict(prev)
        merged['sub'] = merged_sub
        if 'seq' in event:
            merged['seq'] = event['seq']
        return merged

    if etype not in MERGEABLE_TYPES:
        return None
    if etype in ('reasoning_summary', 'tool') and event.get('new'):
        return None
    if etype == 'tool' and (prev.get('replace') or event.get('replace')):
        return None
    prev_text, text = prev.get('content', ''), event.get('content', '')
    if not isinstance(prev_text, str) or not isinstance(text, str):
        return None
    skip = ('content', 'seq') if etype in ('content', 'reasoning') else ('content', 'seq', 'new')
    if _identity(prev, skip) != _identity(event, skip):
        return None
    merged = dict(prev)
    merged['content'] = prev_text + text
    if 'seq' in event:
        merged['seq'] = event['seq']
    return merged


def _event_source(event: dict) -> tuple:
    """事件来源：子代理过程段按子代理 id 区分，其余事件都属于主回合。"""
    if event.get('type') == 'subagent':
        return ('subagent', event.get('id'))
    return ('main',)


class _RootSnapshot:
    """一个根回合的可靠恢复快照（消息前缀 + 压缩事件流）。

    所有方法都必须在 :class:`RunManager` 的锁内调用：写入与导出都在同一把锁
    下完成，导出时深拷贝，调用方拿到的结构与后续 delta 完全隔离。

    压缩按**来源**进行（主回合 / 每个子代理各一个来源）：新事件只与同来源的
    最后一条事件尝试合并。并行的 read 子代理会让多路增量段交错到达
    （A、B、A、B…），若只看全局上一条就几乎无法合并，长时间运行会顶到条数上限
    并截掉最早的事件。同来源的相对顺序保持不变；不同来源各自渲染进独立的
    子代理卡片，跨来源的先后在回放中没有语义（结构事件本身从不合并，位置不变）。
    回放只按列表顺序派发、续读只看 ``cursor``，不依赖单条事件 seq 的单调性。
    """

    def __init__(self, root_run_id: str, start_seq: int, max_events: int) -> None:
        self.root_run_id = root_run_id
        self.client_turn_id: str | None = None
        self.start_seq = start_seq            # 根回合开始前的水位（replay_since）
        self.messages: list[dict] | None = None
        self.history_start_index = 0
        self.events: list[dict] = []
        self.cursor = start_seq
        self.truncated = False
        self.max_events = max_events
        self.accepting_user_messages = True
        self.applying_user_messages = False
        self.pending_user_messages: deque[tuple[str, str, dict]] = deque()
        self.user_message_ids: dict[str, str] = {}
        # 每个来源最后一条事件在 events 中的下标（见类文档）
        self._tails: dict[tuple, int] = {}

    def set_messages(self, messages: Iterable[dict] | None) -> None:
        if messages is None:
            return
        clean = [_public_message(m) for m in messages if isinstance(m, dict)]
        self.messages = clean
        self.history_start_index = _history_start_index(clean)

    def append(self, event: dict) -> None:
        """追加一个已编号的公开事件（就地无损压缩）。"""
        seq = event.get('seq')
        if isinstance(seq, int) and seq > self.cursor:
            self.cursor = seq
        if event.get('type') == 'ping':
            return
        frozen = copy.deepcopy(event)     # 冻结：引擎/订阅端后续改动都影响不到快照
        source = _event_source(frozen)
        tail = self._tails.get(source)
        if tail is not None:
            merged = _merge_delta(self.events[tail], frozen)
            if merged is not None:
                self.events[tail] = merged
                return
        if len(self.events) >= self.max_events:
            # 纯防御：压缩后仍超限时丢最旧一条并标记，宁可如实告知不完整
            self.events.pop(0)
            self.truncated = True
            self._tails = {k: i - 1 for k, i in self._tails.items() if i > 0}
        self.events.append(frozen)
        self._tails[source] = len(self.events) - 1

    def export(self, history_window: tuple[int, int] | None = None) -> dict[str, Any] | None:
        """导出快照；消息前缀尚未确定时返回 None（调用方不应下发半截 recovery）。"""
        if self.messages is None:
            return None
        start = 0
        if history_window is not None:
            max_turns, max_messages = history_window
            start = max(0, len(self.messages) - max_messages)
            turns = 0
            for i in range(len(self.messages) - 1, start - 1, -1):
                if self.messages[i].get('role') == 'user':
                    turns += 1
                    if turns == max_turns:
                        start = i
                        break
        return {
            'root_run_id': self.root_run_id,
            **({'history_offset': start} if history_window is not None else {}),
            'messages': copy.deepcopy(self.messages[start:]),
            'history_start_index': self.history_start_index,
            'events': copy.deepcopy(self.events),
            'cursor': self.cursor,
            'replay_since': self.start_seq,
            'truncated': self.truncated,
        }


def _default_pending_probe(qid: str) -> bool:
    """默认挂起探测：延迟导入引擎，避免包导入期形成环。"""
    from ..engine import pending_store
    return pending_store.contains(qid)


def _default_pending_drop(qid: str) -> None:
    from ..engine import cancel_pending
    cancel_pending(qid)


def _log_kind(kind: str) -> str:
    return kind if kind in ('chat', 'answer', 'schedule', 'subagent_resume') else 'other'


class Run:
    """一次后台执行段（一个用户回合，或一次挂起恢复）。"""

    def __init__(
        self,
        conversation_id: str,
        kind: str = 'chat',
        client_turn_id: str | None = None,
        root: _RootSnapshot | None = None,
    ) -> None:
        self.id = uuid.uuid4().hex
        self.conversation_id = conversation_id
        self.kind = kind                      # chat | answer | schedule | subagent_resume
        self.client_turn_id = client_turn_id  # 幂等键（前端生成）
        self.status = 'queued'
        self.error: str | None = None
        self.pending_qid: str | None = None
        self.resume_qid: str | None = None
        # 本根回合的恢复快照：chat/schedule 段新建，answer 段继承同一份，
        # 因此挂起恢复不会丢掉之前的轮次、子代理 start 与授权状态。
        self.root: _RootSnapshot | None = root
        self.first_seq: int | None = None
        self.last_seq: int | None = None
        self.pending_question: dict[str, Any] | None = None
        self.cancel = threading.Event()
        self.retry_control = RetryControl()
        self.children = ChildRegistry()
        self.created_at = time.time()
        self.finished_at: float | None = None
        # 仅作诊断，不进入 snapshot / 事件；不要将请求上下文整体交给池线程。
        context = snapshot()
        self._request_id = context.get('request_id')
        self._task_id = context.get('task_id')
        self._submitted = time.monotonic()
        self._engine_error = False

    def _log_ids(self) -> dict:
        ids = dict(conversation_id=self.conversation_id, root_run_id=self.root_run_id, run_id=self.id)
        if self._task_id:
            ids['task_id'] = self._task_id
        return ids

    @property
    def active(self) -> bool:
        return self.status in ACTIVE_STATUS

    @property
    def busy(self) -> bool:
        return self.status in BUSY_STATUS

    @property
    def root_run_id(self) -> str:
        """根回合 id：answer 段与被恢复的那一段共享同一个值。"""
        return self.root.root_run_id if self.root is not None else self.id

    def snapshot(self) -> dict[str, Any]:
        return {
            'run_id': self.id,
            'root_run_id': self.root_run_id,
            'conversation_id': self.conversation_id,
            'kind': self.kind,
            'client_turn_id': self.client_turn_id,
            'status': self.status,
            'error': self.error,
            # first_seq 保持旧语义：**本执行段**开始前的水位（不是第一个事件 seq）
            'first_seq': self.first_seq,
            # replay_since 是整个根回合开始前的水位，供跨挂起恢复整体回放
            'replay_since': self.root.start_seq if self.root is not None else self.first_seq,
            'last_seq': self.last_seq,
            'pending': dict(self.pending_question) if self.pending_question else None,
            'created_at': self.created_at,
            'finished_at': self.finished_at,
        }


class _Subscriber:
    """单个订阅者：有界队列，积压超限即标记溢出并停止投递。"""

    def __init__(self, maxsize: int) -> None:
        self.q: queue.Queue = queue.Queue(maxsize=maxsize)
        self.overflow = False
        self._request_id = snapshot().get('request_id')

    def offer(self, event: dict) -> None:
        if self.overflow:
            return
        try:
            self.q.put_nowait(event)
        except queue.Full:
            # 慢订阅者绝不能阻塞 worker：断开它，让前端按游标重连补播。
            self.overflow = True
            # 慢客户端可能不再拉取；在首次溢出时记录订阅请求和投递线程的 Run。
            emit('run.subscription_overflow', level='WARNING', request_id=self._request_id)


class _Buffer:
    """单个会话的事件缓冲（环形）与订阅者集合。"""

    def __init__(self, maxlen: int) -> None:
        self.events: deque[dict] = deque(maxlen=maxlen)
        self.next_seq = 1
        self.subs: set[_Subscriber] = set()

    @property
    def base_seq(self) -> int:
        """缓冲中仍可回放的最小 seq。"""
        return self.events[0]['seq'] if self.events else self.next_seq

    @property
    def last_seq(self) -> int:
        return self.next_seq - 1

    def append(self, event: dict) -> dict:
        wrapped = {**event, 'seq': self.next_seq}
        self.next_seq += 1
        self.events.append(wrapped)
        return wrapped

    def replay(self, since: int) -> tuple[list[dict], bool]:
        """返回 seq > since 的事件；since 早于缓冲起点时第二项为 False。"""
        if since < 0:
            since = 0
        complete = since + 1 >= self.base_seq or not self.events
        return [e for e in self.events if e['seq'] > since], complete


class RunManager:
    """进程级 Run 注册表与调度器（每个 Flask app 一个实例）。"""

    def __init__(
        self,
        *,
        max_workers: int = DEFAULT_MAX_WORKERS,
        buffer_events: int = DEFAULT_BUFFER_EVENTS,
        queue_size: int = DEFAULT_QUEUE_SIZE,
        max_conversations: int = DEFAULT_MAX_CONVERSATIONS,
        recovery_max_events: int = DEFAULT_RECOVERY_MAX_EVENTS,
        context_factory: Callable[[], ContextManager] | None = None,
        pending_probe: Callable[[str], bool] | None = None,
        pending_drop: Callable[[str], None] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._runs: OrderedDict[str, Run] = OrderedDict()
        self._buffers: OrderedDict[str, _Buffer] = OrderedDict()
        self._buffer_events = buffer_events
        self._recovery_max_events = recovery_max_events
        self._queue_size = queue_size
        self._max_conversations = max_conversations
        self._context_factory = context_factory
        self._pending_probe = pending_probe or _default_pending_probe
        self._pending_drop = pending_drop or _default_pending_drop
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix='agent-run',
        )
        self._closed = False

    # ---------------------------------------------------------------- 提交

    def submit(
        self,
        conversation_id: str,
        factory: Factory,
        *,
        kind: str = 'chat',
        client_turn_id: str | None = None,
        resume_qid: str | None = None,
        initial_messages: Iterable[dict] | None = None,
        allow_orphan_resume: bool = False,
        resume_question: dict[str, Any] | None = None,
        admit: Callable[[], str | None] | None = None,
    ) -> tuple[Run | None, str | None]:
        """提交一个后台执行段。

        Args:
            initial_messages: 本根回合提交给引擎的**真实消息前缀**（含本轮
                最新用户消息）。只在新建根回合时采用；``resume_qid`` 命中的
                恢复段继承原根快照，绝不用「当前数据库末尾」覆盖它。
            allow_orphan_resume: 仅供已校验 pending 归属和回答的内部 API 使用，
                允许恢复没有 Run 的遗留挂起；不放宽已有 Run 的状态/qid 校验。
            resume_question: API 从可信检查点提取的公开卡片，供 orphan 准备失败
                后重发。不得传入完整 pending（含模型内部状态及存储对象）。
            admit: 在幂等和忙闲判断之后、发布新 Run 前，在同一锁内复核提交前置条件。
                仅做短查询；完整历史由 worker 在会话锁内读取。

        Returns:
            (run, error)。error 非 None 时表示被拒绝（会话忙 / 已关闭）；
            命中幂等键时返回既有 Run 且 error 为 None。
        """
        def reject(reason, error, *, existing=None, exc=None):
            fields = existing._log_ids() if existing else {'conversation_id': conversation_id}
            emit('run.rejected', level='ERROR' if exc is not None else 'WARNING', exc=exc,
                 kind=_log_kind(kind), reason=reason, pending_id=resume_qid, **fields)
            return None, error

        if not conversation_id:
            return reject('missing_conversation', '后台运行需要关联会话（conversation_id）')
        with self._lock:
            if self._closed:
                return reject('closed', '服务正在关闭，暂不接受新的对话请求')
            current = self._runs.get(conversation_id)
            if current is not None and client_turn_id and not resume_qid:
                # 即使根回合已进入回答后的恢复段，也不能再次执行原始提交。
                if current.root is not None and current.root.client_turn_id == client_turn_id:
                    emit('run.deduplicated', status=current.status, **current._log_ids())
                    return current, None
            if resume_qid:
                if current is None:
                    # 只允许显式启用的遗留入口；同一 qid 不能借另一个临时会话键
                    # 绕过既有 Run（包括正在取消/已取消的恢复段）。
                    valid_resume = allow_orphan_resume and not any(
                        resume_qid in (other.pending_qid, other.resume_qid)
                        for other in self._runs.values()
                    )
                else:
                    valid_resume = (
                        current.status == 'waiting_input'
                        and not current.cancel.is_set()
                        and current.pending_qid == resume_qid
                    )
                if not valid_resume or not self._safe_probe(resume_qid):
                    return reject('invalid_resume', '该问题不是本会话当前等待的问题，或已被处理/取消', existing=current)
            if current is not None and current.busy:
                if resume_qid and current.status == 'waiting_input':
                    pass  # qid 与当前等待状态已在同一把锁内严格核验
                elif current.status == 'waiting_input':
                    return reject('waiting_input', '该会话正在等待你回答挂起的问题，请先回答或取消', existing=current)
                else:
                    return reject('busy', '该会话已有正在执行的对话，请等待完成或先取消', existing=current)
            if admit is not None:
                try:
                    error = admit()
                except Exception as exc:
                    emit('run.admission_failed', level='ERROR', exc=exc,
                         conversation_id=conversation_id, kind=_log_kind(kind))
                    raise
                if error is not None:
                    return reject('admission_denied', error)
            buf = self._buffer(conversation_id)
            inherited = None
            if resume_qid and current is not None and current.status == 'waiting_input':
                # 回答挂起问题：同一个根回合的下一段，快照（消息前缀 + 已压缩
                # 事件）整体继承，之前的轮次 / 子代理 start / 授权状态都不丢。
                inherited = current.root
            run = Run(
                conversation_id, kind=kind,
                client_turn_id=client_turn_id, root=inherited,
            )
            run.resume_qid = resume_qid
            if resume_qid and current is not None:
                run.children = current.children
                run._task_id = current._task_id
            if resume_qid:
                # 工厂/上下文/引擎准备失败时仍能恢复原问题，不只留 pending 字典。
                run.pending_qid = resume_qid
                question = current.pending_question if current is not None else resume_question
                run.pending_question = copy.deepcopy(question) if question else {
                    'type': 'question', 'id': resume_qid,
                    'question': '恢复尚未完成，请重新提交原回答，或取消本轮任务。',
                }
                # 卡片标识始终服从本次通过校验的 qid，不接受错卡/旧 seq。
                run.pending_question['id'] = resume_qid
                run.pending_question.pop('seq', None)
            if run.root is None:
                run.root = _RootSnapshot(
                    root_run_id=run.id,
                    start_seq=buf.last_seq,
                    max_events=self._recovery_max_events,
                )
                run.root.client_turn_id = client_turn_id
                run.root.set_messages(initial_messages)
                if kind == 'subagent_resume':
                    run.root.accepting_user_messages = False
            self._runs[conversation_id] = run
            self._runs.move_to_end(conversation_id)
            run.first_seq = buf.last_seq  # 订阅者用 since=first_seq 可拿到本段全部事件
            self._trim_locked()
            try:
                self._executor.submit(self._work, run, factory)
            except Exception as exc:
                if current is not None:
                    self._runs[conversation_id] = current
                elif resume_qid:
                    # orphan 没有旧 Run 可回滚，也要留下可重答的等待态。
                    run.error = f'无法启动后台执行：{type(exc).__name__}: {exc}'
                    self._finalize(run)
                else:
                    self._runs.pop(conversation_id, None)
                return reject('executor_failed', f'无法启动后台执行：{type(exc).__name__}: {exc}',
                              existing=run, exc=exc)
            emit('run.queued', kind=_log_kind(kind), pending_id=resume_qid, **run._log_ids())
            return run, None

    def attach_initial_messages(self, run: Run, messages: Iterable[dict] | None) -> None:
        """在 worker 内补齐 / 校正根回合的消息前缀。

        计划任务的历史必须在会话锁内读取，提交时还拿不到真实前缀；worker
        构造引擎生成器时调用本方法即可让 recovery 与实际执行完全一致。
        """
        with self._lock:
            if run.root is not None:
                run.root.set_messages(messages)

    @contextmanager
    def busy_guard(
        self, conversation_ids: Iterable[str] | Callable[[], Iterable[str]],
    ) -> Iterator[list[str]]:
        """持有运行时锁，产出其中处于 busy 的会话 id。

        块内 :meth:`submit` 会阻塞，因此「检查是否空闲 → 删除会话」可以原子
        完成，不会出现 check 与 delete 之间刚好插入一个新 Run 的竞态。
        ``conversation_ids`` 传可调用对象时，**在锁内**求值——级联删除可以
        把「枚举组内会话」也纳入同一个原子区间。
        块内只应做必要的短事务，不要在里面等待模型或网络。
        """
        with self._lock:
            source = conversation_ids() if callable(conversation_ids) else conversation_ids
            ids = [cid for cid in (source or []) if cid]
            busy = [
                cid for cid in dict.fromkeys(ids)
                if (run := self._runs.get(cid)) is not None and run.busy
            ]
            yield busy

    def enqueue_user_message(
        self, conversation_id: str, root_run_id: str, client_message_id: str, content: str,
    ) -> bool:
        with self._lock:
            run = self._runs.get(conversation_id)
            root = run.root if run is not None else None
            if root is None or root.root_run_id != root_run_id:
                emit('run.message_rejected', conversation_id=conversation_id, reason='root_mismatch')
                return False
            if client_message_id in root.user_message_ids:
                same = root.user_message_ids[client_message_id] == content
                emit('run.message_deduplicated' if same else 'run.message_rejected',
                     reason='duplicate_id', **run._log_ids())
                return same
            if self._closed or not run.busy or run.cancel.is_set() or not root.accepting_user_messages:
                emit('run.message_rejected', reason='inbox_closed', **run._log_ids())
                return False
            root.pending_user_messages.append((client_message_id, content, freeze_user_meta()))
            root.user_message_ids[client_message_id] = content
            emit('run.message_queued', **run._log_ids())
            return True

    def _apply_user_messages(
        self, run: Run, seq: MessageSeq, *, ending: bool, persist: Callable[[MessageSeq], bool],
    ) -> bool:
        with self._lock:
            root = run.root
            if run.cancel.is_set() or not root.accepting_user_messages:
                return False
            if not root.pending_user_messages:
                if ending:
                    # Close the empty inbox atomically: a racing POST cannot be
                    # accepted after the last opportunity to start another round.
                    root.accepting_user_messages = False
                return False
            batch = list(root.pending_user_messages)
            root.applying_user_messages = True
        applied = False
        try:
            # Keep the live history (including any outer finally writeback) clean
            # until the whole batch commits. New appends can queue during the write.
            staged = MessageSeq()
            for _, content, user_meta in batch:
                staged.user(content, user_meta=user_meta)
            if not persist(staged):
                raise RuntimeError('无法保存追加消息：会话历史未写入')
            seq.adopt(staged)
            applied = True
        finally:
            with self._lock:
                root.applying_user_messages = False
                if applied:
                    for client_message_id, content, _ in batch:
                        root.pending_user_messages.popleft()
                        self._emit(run, {
                            'type': 'user_message_appended', 'root_run_id': run.root_run_id,
                            'client_message_id': client_message_id, 'content': content,
                        })
                if not applied or not root.accepting_user_messages:
                    self._discard_user_messages_locked(run)
        return True

    def _discard_user_messages_locked(self, run: Run) -> None:
        root = run.root
        if root is None:
            return
        root.accepting_user_messages = False
        if root.applying_user_messages:
            # Shutdown can close the inbox during I/O, but only the worker knows
            # the outcome of the in-flight batch.
            return
        if root.pending_user_messages:
            emit('run.messages_discarded', level='WARNING', **run._log_ids())
        while root.pending_user_messages:
            client_message_id, content, _ = root.pending_user_messages.popleft()
            self._emit(run, {
                'type': 'user_message_unapplied', 'root_run_id': run.root_run_id,
                'client_message_id': client_message_id, 'content': content,
            })

    def cancel(self, conversation_id: str) -> tuple[bool, str | None]:
        """协作取消当前 Run；等待输入态的 Run 直接判定为已取消。"""
        with self._lock:
            run = self._runs.get(conversation_id)
            if run is None or not run.busy:
                emit('run.cancel_rejected', conversation_id=conversation_id, reason='not_busy')
                return False, '当前没有正在执行的对话'
            run.cancel.set()
            emit('run.cancel_requested', status=run.status, pending_id=run.pending_qid, **run._log_ids())
            waiting = run.status == 'waiting_input'
            if waiting:
                # 与 submit(answer) 同锁线性化：保存子进展后再公开 cancelled，
                # 不留「新恢复段已提交、旧取消才删除检查点」的竞态窗口。
                # 等待态没有 worker；沿用本次取消请求的 request_id。
                with bind(**run._log_ids()):
                    self._finalize(run)
                if run.status != 'cancelled':
                    return False, run.error or '取消保存失败，请重试'
        return True, None

    def retry_now(self, conversation_id: str, retry_id: str) -> bool:
        """仅提前唤醒当前等待，不排队、不提交新的 Run。"""
        with self._lock:
            run = self._runs.get(conversation_id)
            accepted = bool(run and run.status == 'running' and not run.cancel.is_set()
                            and run.retry_control.wake(retry_id))
            emit('run.retry_requested', status='accepted' if accepted else 'rejected',
                 **(run._log_ids() if run else {'conversation_id': conversation_id}))
            return accepted

    def control_child(self, conversation_id, sid, action, *, model=None, effort=None,
                      resolve=None):
        """Same root lock as cancel/resume: no stale child can control another run.

        resolve validates the target model/effort using local configuration only
        (no network) and returns the engine settings before accepting the command.
        """
        with self._lock:
            run = self._runs.get(conversation_id)
            if run is None or not run.active or run.cancel.is_set():
                emit('run.child_control_rejected', reason='inactive', conversation_id=conversation_id)
                return None, '会话当前没有可控制的活跃运行（可能挂起、结束或已取消）'
            child = run.children.get(sid)
            if child is None:
                emit('run.child_control_rejected', reason='child_missing', **run._log_ids())
                return None, '当前运行没有该子代理；历史或其他会话的子代理不可控制'
            if action == 'switch_model':
                try:
                    effort, thinking = resolve(model, effort or child.effort,
                                               True if effort else child.thinking)
                except Exception as exc:
                    emit('run.child_control_rejected', reason='invalid_target', exc=exc,
                         level='WARNING', **run._log_ids())
                    return None, f'目标模型/推理强度不可用：{exc}'
                result = child.request(action, model, effort, thinking)
            else:
                result = child.request(action)
            emit('run.child_control', kind=action if action in ('switch_model', 'stop') else 'other',
                 status='rejected' if result[1] else 'accepted', **run._log_ids())
            return result

    # ---------------------------------------------------------------- 查询

    def active_statuses(self) -> dict[str, str]:
        """锁内获取所有 busy 根 Run 的轻量快照，不导出消息、子任务或检查点。"""
        with self._lock:
            return {cid: run.status for cid, run in self._runs.items() if run.busy}

    def status(
        self, conversation_id: str, *, include_recovery: bool = False,
        history_window: tuple[int, int] | None = None,
    ) -> dict[str, Any]:
        """会话的 Run 状态快照。

        Args:
            include_recovery: 是否附带根回合恢复快照（``run.recovery``）。
                默认 False——轮询忙闲的调用方不必搬运整段历史；
                只有 ``GET /run?replay=1`` 这类重连恢复入口才需要。
                消息前缀尚未确定时不会下发半截 recovery（键直接缺席）。
        """
        with self._lock:
            run = self._runs.get(conversation_id)
            buf = self._buffers.get(conversation_id)
            data = run.snapshot() if run else None
            if data is not None and include_recovery and run.root is not None:
                recovery = run.root.export(history_window)  # 同锁内深拷贝，与后续 delta 隔离
                if recovery is not None:
                    data['recovery'] = recovery
            return {
                'conversation_id': conversation_id,
                'run': data,
                'status': run.status if run else 'idle',
                'last_seq': buf.last_seq if buf else 0,
                'base_seq': buf.base_seq if buf else 0,
            }

    def conversation_for_pending(self, question_id: str) -> str | None:
        """定位 legacy 挂起所属 Run；恢复中/取消后的重复回答仍回到原键校验。

        Persistent clients already supply conversation_id. Legacy no-cid requests
        use an internal key so their engine is still independent of HTTP lifetime.
        """
        with self._lock:
            return next((cid for cid, run in self._runs.items()
                         if question_id in (run.pending_qid, run.resume_qid)), None)

    def is_busy(self, conversation_id: str) -> bool:
        with self._lock:
            run = self._runs.get(conversation_id)
            return bool(run and run.busy)

    # ---------------------------------------------------------------- 订阅

    def subscribe(
        self,
        conversation_id: str,
        since: int = 0,
        *,
        include_control: bool = True,
        stop_on_waiting: bool = False,
        ping: bool = True,
        access_check: Callable[[], dict | None] | None = None,
    ) -> Iterator[dict]:
        """订阅会话事件：先补播 seq > since 的缓冲事件，再实时推送。

        Args:
            include_control: 是否产出控制段（run_start/run_end/run_wait/ping）。
                旧 NDJSON 客户端传 False，只看到与改造前一致的引擎事件。
            stop_on_waiting: Run 进入 `waiting_input` 时是否结束迭代。
                兼容桥（/chat、/answer）传 True——旧前端要等流结束才提交回答；
                长期订阅（/events）传 False，回答后的恢复段继续推给同一订阅。

        终态判定只认**当前根回合**：补播段里可能混着上一轮的 run_end，
        它绝不能让这次订阅提前收场（否则重连会直接丢掉正在跑的整段）。
        """
        with self._lock:
            buf = self._buffer(conversation_id)
            backlog, complete = buf.replay(since)
            sub = _Subscriber(self._queue_size)
            buf.subs.add(sub)
            run = self._runs.get(conversation_id)
            live = self._streaming(run, stop_on_waiting)
            root_id = run.root_run_id if run is not None else None
            # 游标只增不减：ping 携带它，绝不能把前端已消费的位置往回拨
            cursor = max(since, buf.last_seq)
        # Access checks belong to this subscriber, never to the shared buffer or
        # worker. In particular ping=False must not disable idle revocation.
        wait_seconds = min(SUBSCRIBE_PING_SECONDS, 1.0) if access_check else SUBSCRIBE_PING_SECONDS
        next_ping = time.monotonic() + SUBSCRIBE_PING_SECONDS
        ids = {'conversation_id': conversation_id, 'root_run_id': root_id}
        started = time.monotonic()

        def checked():
            result = access_check()
            if result is not None:
                emit('run.subscription_revoked', level='WARNING', **ids)
            return result

        try:
            if access_check and (failure := checked()) is not None:
                yield failure
                return
            if not complete:
                emit('run.subscription_reset', level='WARNING', reason='buffer_gap', **ids)
                yield {
                    'type': 'reset',
                    'seq': backlog[0]['seq'] - 1 if backlog else since,
                    'base_seq': buf.base_seq,
                    'last_seq': buf.last_seq,
                    'root_run_id': root_id,
                }
            for event in backlog:
                if access_check and (failure := checked()) is not None:
                    yield failure
                    return
                if include_control or event.get('type') not in CONTROL_TYPES:
                    yield event
                if isinstance(event.get('seq'), int) and event['seq'] > cursor:
                    cursor = event['seq']
                if self._is_stop_event(event, stop_on_waiting, root_id):
                    live = False
            if not live:
                return
            while True:
                if access_check and (failure := checked()) is not None:
                    yield failure
                    return
                try:
                    event = sub.q.get(timeout=wait_seconds)
                except queue.Empty:
                    if access_check and (failure := checked()) is not None:
                        yield failure
                        return
                    with self._lock:
                        run = self._runs.get(conversation_id)
                        if not self._streaming(run, stop_on_waiting):
                            return
                    if ping and time.monotonic() >= next_ping:
                        yield {'type': 'ping', 'seq': cursor}
                        next_ping = time.monotonic() + SUBSCRIBE_PING_SECONDS
                    continue
                if sub.overflow:
                    return
                if event['seq'] <= cursor:
                    continue
                if access_check and (failure := checked()) is not None:
                    yield failure
                    return
                cursor = event['seq']
                if include_control or event.get('type') not in CONTROL_TYPES:
                    yield event
                if self._is_stop_event(event, stop_on_waiting, root_id):
                    return
        except GeneratorExit:
            emit('run.subscription_closed', reason='consumer_closed', **ids,
                 elapsed_ms=int((time.monotonic() - started) * 1000))
            raise
        except Exception as exc:
            emit('run.subscription_failed', level='ERROR', exc=exc, **ids)
            raise
        finally:
            with self._lock:
                buf.subs.discard(sub)

    @staticmethod
    def _streaming(run: Run | None, stop_on_waiting: bool) -> bool:
        if run is None:
            return False
        return run.active if stop_on_waiting else run.busy

    @staticmethod
    def _is_stop_event(
        event: dict, stop_on_waiting: bool, root_id: str | None = None,
    ) -> bool:
        """事件是否应当结束本次订阅。

        只有**当前根回合**的终态才算数：补播段里属于历史回合的 run_end
        必须被忽略，否则重连订阅会在旧终态处直接结束，前端就丢掉了正在
        执行的子代理过程与后续全部输出。
        """
        etype = event.get('type')
        if etype not in TERMINAL_TYPES and not (stop_on_waiting and etype == 'run_wait'):
            return False
        event_root = event.get('root_run_id')
        if root_id is not None and event_root is not None and event_root != root_id:
            return False
        return True

    # ---------------------------------------------------------------- 内部

    def _buffer(self, conversation_id: str) -> _Buffer:
        buf = self._buffers.get(conversation_id)
        if buf is None:
            buf = _Buffer(self._buffer_events)
            self._buffers[conversation_id] = buf
        self._buffers.move_to_end(conversation_id)
        return buf

    def _trim_locked(self) -> None:
        """LRU 收缩：只丢弃没有活跃 Run 且无订阅者的会话缓冲。"""
        while len(self._buffers) > self._max_conversations:
            for cid in list(self._buffers.keys()):
                run = self._runs.get(cid)
                buf = self._buffers[cid]
                if (run is None or not run.busy) and not buf.subs:
                    self._buffers.pop(cid, None)
                    self._runs.pop(cid, None)
                    break
            else:
                return

    def _emit(self, run: Run, event: dict) -> dict:
        with self._lock:
            buf = self._buffer(run.conversation_id)
            wrapped = buf.append(event)
            run.last_seq = wrapped['seq']
            if run.root is not None:
                # 与环形缓冲同一把锁、同一时刻写入：recovery.cursor 与
                # last_seq 永远一致，前端据此接续不会漏读或重读。
                run.root.append(wrapped)
            subs = list(buf.subs)
        for sub in subs:
            sub.offer(wrapped)
        return wrapped

    def _work(self, run: Run, factory: Factory) -> None:
        with bind(request_id=run._request_id, **run._log_ids()):
            self._drive(run, factory)

    def _drive(self, run: Run, factory: Factory) -> None:
        wait_ms = int((time.monotonic() - run._submitted) * 1000)
        token = _current_run.set((self, run))
        try:
            ctx = self._context_factory() if self._context_factory else nullcontext()
            with ctx, use_children(run.children), use_retry_control(run.retry_control):
                # 同一会话的执行严格串行（与旧 HTTP / cron 路径共用同一把锁）
                with conversation_activity.hold(run.conversation_id):
                    with self._lock:
                        run.status = 'running'
                    emit('run.started', kind=_log_kind(run.kind), wait_ms=wait_ms)
                    self._emit(run, {
                        'type': 'run_start',
                        'run_id': run.id,
                        'root_run_id': run.root_run_id,
                        'kind': run.kind,
                        'client_turn_id': run.client_turn_id,
                    })
                    gen = None
                    try:
                        gen = factory(run)
                        for item in gen:
                            if not isinstance(item, dict):
                                continue
                            self._emit(run, item)
                            if item.get('type') == 'error' and not run._engine_error:
                                run._engine_error = True
                                emit('run.engine_error', level='ERROR', kind=_log_kind(run.kind))
                            if item.get('type') in ('question', 'confirm') and item.get('id'):
                                run.pending_qid = item['id']
                                # 保存完整事件：前端刷新后据此原样重建问题/确认卡片
                                # （options、multiple、cmd、danger 等字段都不能丢）。
                                run.pending_question = dict(item)
                            if run.cancel.is_set():
                                # 与浏览器断开同路径：gen.close() 注入 GeneratorExit，
                                # 引擎关闭模型流并把已产出内容写回会话库。
                                break
                    finally:
                        # 工厂通常返回引擎生成器；close() 触发 GeneratorExit 收尾链。
                        # 也允许返回普通迭代器（测试/桩），此时无需关闭。
                        close = getattr(gen, 'close', None)
                        if callable(close):
                            close()
        except BaseException as exc:  # worker 线程绝不能静默死亡
            if run.cancel.is_set() or type(exc).__name__ == 'RunCancelled':
                # 取消优先：引擎抛出的取消信号不是失败，既不产出 error 段，
                # 也不会被降级成「一次普通失败」——更不重跑 factory 重试模型。
                run.cancel.set()
                if type(exc).__name__ != 'RunCancelled':
                    emit('run.worker_exception', level='WARNING', reason='during_cancel', exc=exc)
            else:
                emit('run.worker_exception', level='ERROR', exc=exc)
                run.error = f'{type(exc).__name__}: {exc}'
                try:
                    self._emit(run, {'type': 'error', 'content': run.error})
                except Exception as publish_exc:
                    emit('run.publish_failed', level='ERROR', exc=publish_exc)
        finally:
            _current_run.reset(token)
            self._finalize(run)

    def _finalize(self, run: Run) -> None:
        try:
            self._finalize_locked(run)
        except BaseException as exc:
            emit('run.finalize_failed', level='ERROR', exc=exc, **run._log_ids())
            raise

    def _finalize_locked(self, run: Run) -> None:
        with self._lock:
            if run.status in ('done', 'failed', 'cancelled'):
                return
            cancel_failed = False
            if run.cancel.is_set():
                for qid in {run.pending_qid, run.resume_qid} - {None}:
                    try:
                        self._pending_drop(qid)
                    except Exception as exc:
                        emit('run.cancel_failed', level='ERROR', exc=exc, pending_id=qid, **run._log_ids())
                        cancel_failed = True
                        run.error = f'取消时保存挂起进展失败：{type(exc).__name__}: {exc}'
                if cancel_failed:
                    # 取消没有完成；不能宣告成功，也不能让置位的 cancel 阻止重答。
                    run.cancel.clear()
                else:
                    run.error = None
                    run.status = 'cancelled'
                    run.pending_qid = None
                    run.pending_question = None
            if run.status == 'cancelled':
                pass
            elif run.pending_qid and self._safe_probe(run.pending_qid):
                # 仅未消费的准备阶段允许回到 waiting；执行阶段旧 qid 已删除。
                run.status = 'waiting_input'
            elif run.error:
                run.status = 'failed'
                run.pending_qid = None
                run.pending_question = None
            else:
                run.status = 'done'
                run.pending_qid = None
                run.pending_question = None
            waiting = run.status == 'waiting_input'
            if not waiting:
                self._discard_user_messages_locked(run)
                run.finished_at = time.time()
                run.children.finalize(run.status)
            status = run.status
            pending = dict(run.pending_question) if run.pending_question else None
            # 状态转换与边界事件同锁发布：不能在下一次 answer 已消费 qid 后
            # 才补发上一段的旧卡/等待事件。_emit 使用可重入锁且不阻塞订阅者。
            if cancel_failed:
                self._emit(run, {'type': 'error', 'content': run.error})
            if waiting:
                if pending and (run.resume_qid == run.pending_qid or cancel_failed):
                    # /answer 已发 question_answered：补发原卡使实时端也能再次回答。
                    self._emit(run, pending)
                # waiting 不写 run_end；兼容桥看到 run_wait 即结束本次 HTTP 流。
                self._emit(run, {
                    'type': 'run_wait',
                    'run_id': run.id,
                    'root_run_id': run.root_run_id,
                    'pending': pending,
                })
                emit('run.waiting', status=status, pending_id=run.pending_qid,
                     elapsed_ms=int((time.monotonic() - run._submitted) * 1000), **run._log_ids())
                return
            self._emit(run, {
                'type': 'run_end',
                'run_id': run.id,
                'root_run_id': run.root_run_id,
                'status': status,
                'error': run.error,
            })
            # error 段不改变原协议的 run_end.status，但不能计入日志中的正常完成。
            outcome = 'engine_error' if status == 'done' and run._engine_error else status
            emit('run.finished', level='ERROR' if outcome in ('failed', 'engine_error') else 'INFO',
                 status=outcome, kind=_log_kind(run.kind),
                 elapsed_ms=int((time.monotonic() - run._submitted) * 1000), **run._log_ids())

    def _safe_probe(self, qid: str) -> bool:
        try:
            return bool(self._pending_probe(qid))
        except Exception as exc:
            emit('run.pending_probe_failed', level='ERROR', pending_id=qid, exc=exc)
            return False

    # ---------------------------------------------------------------- 生命周期

    def shutdown(self, wait: bool = False) -> None:
        emit('runtime.shutdown_started', kind='wait' if wait else 'no_wait')
        with self._lock:
            self._closed = True
            for run in self._runs.values():
                if run.busy:
                    emit('run.shutdown_pending', level='WARNING', status=run.status, **run._log_ids())
                self._discard_user_messages_locked(run)
        self._executor.shutdown(wait=wait, cancel_futures=True)
        emit('runtime.shutdown_finished', kind='wait' if wait else 'no_wait')
