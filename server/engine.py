"""Agent 引擎：在服务端完整复刻 cli_test.py 的对话循环。



流程与 cli_test.py 一致：

1. 构造 MessageSeq（system + 历史消息）

2. 调用 client.stream_completions 流式请求模型

3. 透传 stream_completions 的每个 yield 段（reasoning / content / tool / finish）

4. 收到 finish=tool_calls 时，执行本地工具并把结果按调用顺序写回 seq，然后再次请求模型。
   同轮调用按顺序分段：相邻的可并发调用（``parallel_safe`` 工具与允许并行的
   子代理）组成并行组同时执行，其余调用是屏障、按原顺序串行（见 ``_execute_calls``；
   环境变量 ``NYALIV3_PARALLEL_TOOLS`` 设组内并发上限，<=1 退回全串行）

5. 收到 finish=stop 时结束



对外输出的每个段与 client.stream_completions 的 yield 格式**完全一致**：

    {'type': 'reasoning', 'content': str}  # 可见详细 CoT

    {'type': 'reasoning_summary', 'content': str, 'item_id': str,
     'summary_index': int, 'new': bool}    # 隐式 CoT 摘要

    {'type': 'content',   'content': str}

    {'type': 'tool', 'id': str, 'index': int, 'name': str, 'content': str, 'new': bool}

    {'type': 'finish',    'content': 'stop' | 'tool_calls'}



工具执行时（finish=tool_calls 之后）额外产出友好提示段：

    {'type': 'tool_result', 'content': str, 'ok': bool}



Web 挂起式交互工具（web_interactive=True，如 simple_question 的 Web 版）不会同步执行，

而是产出以下段并**挂起**对话（本生成器正常结束，HTTP 流正常关闭）：

    {'type': 'question', 'id': str, 'question': str, 'tool': str,
     'options'?: list[str], 'multiple'?: bool}

不含 options 时前端展示自由输入；含 options 时展示单选/多选，并固定提供自定义回答入口。
用户回答后 POST /api/answer，由 resume_agent 恢复并继续输出。

确认类工具（confirm_interactive=True，如 shell_exec 的 Web 确认版）额外产出：

    {'type': 'confirm', 'id': str, 'question': str, 'tool': str}

前端渲染专用「允许 / 拒绝」确认卡片，用户点击后 answer 为「允许」或「拒绝」，
由工具覆写的 resume_execute 自行判断放行或拒绝。

confirm 段可通过工具的 confirm_payload(t_args) 携带附加信息（浅合并进顶层）：
命中危险黑名单的命令会带 `danger: True` 与 `danger_reason`，前端据此渲染危险提示。

权限授予机制（全局设置，见 server/settings.py）决定 confirm 类工具是否真的挂起：

    ask（默认）      —— 产出 confirm 段并挂起，等待人工「允许 / 拒绝」；
    allow_all（放行）—— 不挂起，引擎替用户合成「允许」立即执行；
    auto（自动批准） —— 交由用户指定的审批模型结构化裁决（server/approval.py），
                        审批失败一律降级为 ask。

后两种模式下 confirm 段额外携带只读结论，前端据此渲染禁用状态的决策卡片：

    'auto': {'mode': 'allow_all' | 'auto', 'decision': 'allow' | 'deny',
             'reason': str, 'note': str, 'model'?: str}

结论写入仅供展示和审计的 tool_results，保证刷新后仍可追溯；
工具结果正文不附带审批来源。

模型请求边界的临时故障（网络中断 / 429 / 可恢复 5xx / 流未正常结束）不再直接
终止对话：每个逻辑模型轮最多自动重试 5 次（1/2/4/8/16 秒 + 抖动，尊重有上限的
Retry-After），并产出以下过程段：

    {'type': 'round_start', 'round': int}         # 每个逻辑模型轮开始（主/子一致）
    {'type': 'retry', 'attempt': int, 'max_retries': 5, 'delay': float,
     'partial': bool, 'content': str, 'round': int, 'phase': str, 'code': str}

已经产出部分正文后不做「原样重发」：部分正文先保存进同一条 MessageSeq，再发起
一次**全新请求**续写（不是供应商断点续传）；未完成的 tool_calls 与 response_items
一律丢弃，绝不执行或重放任何工具副作用；已成功执行的工具结果全部保留。
"""
from __future__ import annotations
import contextvars
import json
import os
import queue
import re
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Generator
from client import (
    ModelStreamIncomplete,
    model_config,
    model_context,
    normalize_chat_usage,
    resolve_effort_thinking,
    stream_completions,
)
import compaction
from media_files import video_enabled
from message import MessageSeq, has_response_reasoning
from observability import bind, emit, watch_tool
from prompt.base_prompt import ScenarioPrompt
from reasoning_state import compatible as reasoning_compatible
from tools import (
    CONTEXT_FOLD_SYSTEM_GUIDE,
    FOLD_CONTEXT_TOOL,
    VISUALIZATION_SYSTEM_GUIDE,
    VISUALIZE_TOOL,
    to_web_tool,
)
from .skills import LoadSkillTool, SkillCatalog
from . import model_retry
from .approval import ApprovalError, review_permission
from .conversations import (
    SCOPE_MAIN,
    SCOPE_SUBAGENT,
    ConversationStore,
    session_usage_summary,
)
from .isolated_tools import execute_isolated, supports
from .model_retry import MAX_RETRIES, ModelRetryExhausted, ModelRetryPending, RunCancelled
from .pending import PendingQuestionStore
from .runtime.children import CHILD_STOP_ERROR, ChildStopped, register_child, finish_child
from .runtime.manager import apply_run_user_messages
from .pricing import compute_cost_known
from .settings import MODE_ALLOW_ALL, MODE_AUTO, current_permission
from .tool_output import resolve_threshold, spill_if_oversized
from .subagent import (
    SUB_MAX_ROUNDS,
    SUBAGENT_RESUME_NAMESPACE,
    SUBAGENT_TYPE_FORK,
    SUBAGENT_TYPE_READ,
    SUBAGENT_TYPE_WORK,
    SubagentCallError,
    clear_subagent_state,
    create_fork_seq,
    create_subagent_seq,
    extract_subagent_result,
    interrupted_subagent_records,
    is_fork_directive,
    load_subagent_models,
    make_fork_prompt,
    make_subagent_prompt,
    render_subagent_guide,
    resolve_subagent_call,
    scoped_state_store,
    state_namespaces,
    summarize_subagent_progress,
)
# 挂起问题存储（模块级单例：chat 挂起时写入，answer 恢复时读取）
pending_store = PendingQuestionStore()



# 用户取消时写回父工具调用的原因（与「子代理自身失败」区分：取消不继续父循环）
CANCELLED_SUB_ERROR = '用户取消了本次运行，子代理在完成任务前被中止'

# 生成器被上层关闭（浏览器断开 / RunManager 取消后 gen.close()）时写回父工具
# 调用的原因。与取消同样是「外部中断」，但连 RunCancelled 都不会抛：
# GeneratorExit 直接注入在 yield 点上，必须单独兜住，否则子代理已有进展丢失、
# 父 assistant 的 tool_calls 永远悬空。
CLOSED_SUB_ERROR = '本次运行被中断（连接关闭或已停止），子代理在完成任务前被中止'
SUBAGENT_RESUME_MARK = '【系统：子代理继续任务】'

# 本地时间只在**真实用户消息**提交时冻结一次，随历史一起持久化，此后永不改写。
# 任何「请求时临时改写、请求后还原」的做法都会让上一轮请求的历史尾部与下一轮
# 不一致，供应商（尤其 Claude）的 prompt cache 断点就写在这条被改写的消息上，
# 下一轮必然落空：实测同一前缀命中率会从 99.9% 跌到 49.8%（只剩 system 块）。
# 因此工具结果、assistant 续轮一律不注入时间。
ROUND_TIME_MARKER = '【本轮本地时间】'

# 上游最终确认的 Prompt Cache 路由键保存到现有会话级 KV。该 namespace
# 仅供后端路由亲和使用，不改变 conversations 表结构或公共会话契约。
PROMPT_CACHE_STATE_NAMESPACE = 'affinity'
PROMPT_CACHE_STATE_KEY = 'prompt_cache_key'


def _freeze_round_time(seq: MessageSeq) -> None:
    """最新 user 缺少元数据时冻结一次时间；永不改写用户原始 content。

    HTTP 入口已按 timezone_offset 冻结；这里为 schedule/子代理/直接引擎调用兜底。
    tool、assistant 续轮和 fork 指令不注入时间。
    """
    from message_format import freeze_user_meta
    messages = getattr(seq, '_msgs', None)
    if not messages:
        return
    latest = messages[-1]
    if latest.role != 'user' or latest.user_meta is not None or is_fork_directive(latest.content):
        return
    latest.user_meta = freeze_user_meta()


def _cache_state_key(scope: str, scope_id: str | None) -> str:
    """Prompt Cache 路由键在 ``conversation_state`` 中的存储键。

    子代理必须与主对话隔离：两者是**不同的消息前缀**，共用一个存储键会让
    子代理的路由键覆盖父会话的亲和状态，把主对话钉到完全不相干的缓存上。
    """
    if scope == SCOPE_SUBAGENT and scope_id:
        return f'{PROMPT_CACHE_STATE_KEY}:sub:{scope_id}'
    return PROMPT_CACHE_STATE_KEY


def _event(event: str, *, level: str = 'INFO', **fields) -> None:
    """日志不可影响业务。传固定分类与标识，不传异常正文、参数、结果或缓存键。"""
    try:
        emit(event, level=level, **fields)
    except Exception:
        pass


@contextmanager
def _observe(factory, *args, **fields):
    """隔离观测器初始化/清理故障；绝不捕获业务异常，也不允许 __exit__ 吞取消。"""
    stack = ExitStack()
    try:
        stack.enter_context(factory(*args, **fields))
    except Exception:
        pass
    try:
        yield
    finally:
        try:
            stack.close()
        except Exception:
            pass


def _elapsed_ms(start: float) -> int:
    return max(0, round((time.monotonic() - start) * 1000))


def _identifier(value):
    # 工具名、调用 ID 等来自模型；未知工具甚至可能是一段提示或 URL。
    return value if isinstance(value, str) and re.fullmatch(r'[\w.:-]{1,160}', value) else None


def _tool_fields(seq, call, conversation_id) -> dict:
    sid = getattr(seq, '_subagent_id', None)
    return dict(conversation_id=conversation_id, tool_call_id=_identifier(call.get('id')),
                tool=_identifier((call.get('function') or {}).get('name')), scope_id=sid,
                scope=SCOPE_SUBAGENT if sid else SCOPE_MAIN)


def _resolve_prompt_cache_key(
    seq: MessageSeq,
    conversation_id: str | None,
    explicit: str | None,
    conversation_store: ConversationStore | None = None,
    state_key: str = PROMPT_CACHE_STATE_KEY,
) -> str:
    """为一次 Agent 会话解析并复用 Prompt Cache 路由键。

    优先级：子代理显式键 → Web 会话已保存的上游键 → MessageSeq 内存键 →
    会话 UUID → 新 UUID。上游后续若回传不同键，运行循环会立即覆盖内存值，
    并在 Web 会话中写入 ``conversation_state``，供下一次 HTTP 请求恢复。
    """
    candidate = explicit
    if candidate is None and conversation_store is not None and conversation_id:
        saved = conversation_store.get_state(
            conversation_id, PROMPT_CACHE_STATE_NAMESPACE, state_key,
        )
        if isinstance(saved, str) and saved.strip():
            candidate = saved.strip()
    if not candidate:
        candidate = getattr(seq, '_prompt_cache_key', None) or conversation_id
    if not candidate:
        candidate = uuid.uuid4().hex
    candidate = str(candidate)
    try:
        candidate = str(uuid.UUID(candidate))
    except (ValueError, AttributeError):
        # 上游可回传非 UUID 键；保持原值才能维持供应商路由亲和。
        pass
    setattr(seq, '_prompt_cache_key', candidate)
    return candidate


# ── 模型轮：计费记账 ────────────────────────────────────────────────

# 不完整流的可辨识阶段标识（进 retry / error 段的 phase 字段）
PHASE_BEFORE_OUTPUT = 'before_output'
PHASE_PARTIAL_REASONING = 'partial_reasoning'
PHASE_PARTIAL_CONTENT = 'partial_content'
PHASE_PARTIAL_TOOL_CALLS = 'partial_tool_calls'
PHASE_AFTER_FINISH = 'after_finish'

# 续写提示：明确告诉模型这是一次**全新请求**，不是供应商断点续传
CONTINUATION_PROMPT = (
    '【上一条回复被网络/算力波动截断 · 续写】\n'
    '上面那条 assistant 消息是**已经发送给用户的部分正文**，不是完整回复；'
    '它的工具调用（如果有）没有完成，已被丢弃，不会被执行。\n'
    '本次是一次全新的模型请求（**不是供应商的断点续传**，你看不到被截断时的内部状态）：'
    '请紧接着已输出的正文继续写完，不要重复已输出的内容，不要重新开场或道歉；'
    '如果需要调用工具，请在本次请求中重新发起完整调用。'
    '若上文其实已经表达完整，直接给出收尾即可。'
)


def new_billing(model: str | None = None) -> dict[str, Any]:
    """子代理级计费累计器（随挂起状态一起保存，跨 /api/answer 恢复继续累加）。"""
    return {
        'model': model or '',
        'cost': 0.0,
        'cost_complete': True,
        'unknown_cost_attempts': 0,
        'tokens': 0,
        'invocations': 0,
    }


class _UsageRecorder:
    """把「一次真实上游 HTTP 请求」的用量落库，并生成下发前端的 usage 段。

    - ``invocation_id`` 是真实请求身份：同一 ID 重复到达只记一次，
      每次真正重发的请求都会换新 ID（重试不会被当成重复而漏记）。
    - 子代理用 ``scope='subagent'``：费用计入会话总额，但**不覆盖主上下文水位、
      不并入主 total_\\***，并按 ``scope_id`` 单独累计 task_cost。
    - 拿不到 usage（断流 / 上游不报）或模型未登记单价时走 ``record_unknown``：
      如实记为「费用未知」，绝不当作免费。
    """

    def __init__(
        self,
        store: ConversationStore | None,
        conversation_id: str | None,
        model: str | None,
        *,
        scope: str = SCOPE_MAIN,
        scope_id: str | None = None,
        billing: dict | None = None,
        update_context: bool = True,
    ) -> None:
        self.store = store
        self.conversation_id = conversation_id
        self.model = model
        self.scope = SCOPE_SUBAGENT if scope == SCOPE_SUBAGENT else SCOPE_MAIN
        self.scope_id = scope_id
        self.billing = billing
        self.update_context = update_context and self.scope == SCOPE_MAIN
        self._counted: set[str] = set()

    @property
    def context_limit(self) -> int:
        try:
            return int(model_context(self.model))
        except Exception:
            return 0

    def record(self, raw: dict, *, invocation_id: str, label: str) -> dict:
        """记录一次成功拿到 usage 的请求，返回下发前端的 usage 负载。"""
        # 有些上游（千问 compatible-mode 等）只在 prompt_tokens_details.cached_tokens
        # 上报命中，顶层没有任何缓存细分。先归一化再取值：client 主链已经归一化过，
        # 这里是幂等的第二道防线，覆盖绕过 client 直接提交 raw usage 的调用点。
        u = normalize_chat_usage(dict(raw or {}))
        hit = int(u.get('prompt_cache_hit_tokens') or 0)
        miss = int(u.get('prompt_cache_miss_tokens') or 0)
        comp = int(u.get('completion_tokens') or 0)
        write = int(u.get('prompt_cache_write_tokens') or 0)
        # 未披露缓存细分的输入只在估算费用时按未命中价算，不参与命中率。
        unclassified = u['cache_unknown_tokens']
        tokens = int(u.get('total_tokens') or 0)
        payload = {
            **u,
            'prompt_cache_hit_tokens': hit,
            'prompt_cache_miss_tokens': miss,
            'prompt_cache_write_tokens': write,
            'completion_tokens': comp,
        }
        merged = None
        if self.store is not None and self.conversation_id:
            merged = self.store.save_usage(self.conversation_id, {
                'tokens': tokens, 'hit': hit, 'miss': miss,
                'cache_known': u['cache_known'], 'cache_unknown_tokens': unclassified,
                'completion': comp, 'write': write,
                'total_hit': hit, 'total_miss': miss,
                'total_completion': comp, 'total_write': write,
            }, model=self.model, label=label, context_limit=self.context_limit,
               update_context=self.update_context, scope=self.scope,
               scope_id=self.scope_id, invocation_id=invocation_id)
        turn_cost = compute_cost_known(hit, miss + unclassified, comp, self.model, write=write)
        self._count(invocation_id, turn_cost, tokens)
        return self._decorate(
            payload, merged, invocation_id=invocation_id, label=label,
            turn_cost=turn_cost,
        )

    def record_unknown(self, *, invocation_id: str, label: str, reason: str) -> dict:
        """记录一次「确实发生、但用量不可知」的请求（断流 / 上游不报 usage）。

        **不伪造 tokens**：负载里没有任何 token 字段，只有 unknown 标记与
        会话计量完整性，前端据此展示「+ 未知（n 次）」。
        """
        merged = None
        if self.store is not None and self.conversation_id:
            merged = self.store.save_unknown_usage(
                self.conversation_id, model=self.model, label=label,
                context_limit=self.context_limit, scope=self.scope,
                scope_id=self.scope_id, invocation_id=invocation_id, reason=reason,
            )
        self._count(invocation_id, None, 0)
        payload = {'unknown': True, 'unknown_reason': reason}
        return self._decorate(
            payload, merged, invocation_id=invocation_id, label=label, turn_cost=None,
        )

    # ---- 内部 ----

    def _count(self, invocation_id: str, turn_cost: float | None, tokens: int) -> None:
        """更新子任务级累计（同一 invocation 只计一次）。"""
        if self.billing is None:
            return
        if invocation_id and invocation_id in self._counted:
            return
        if invocation_id:
            self._counted.add(invocation_id)
        self.billing['invocations'] = int(self.billing.get('invocations', 0)) + 1
        self.billing['tokens'] = int(self.billing.get('tokens', 0)) + max(0, int(tokens))
        if self.model:
            self.billing['model'] = self.model
        per_model = self.billing.setdefault('by_model', {}).setdefault(self.model or '', {
            'cost': 0.0, 'tokens': 0, 'invocations': 0,
            'unknown_cost_attempts': 0, 'cost_complete': True,
        })
        per_model['invocations'] += 1
        per_model['tokens'] += max(0, int(tokens))
        if turn_cost is None:
            per_model['unknown_cost_attempts'] += 1
            per_model['cost_complete'] = False
        else:
            per_model['cost'] = round(per_model['cost'] + turn_cost, 6)
        if turn_cost is None:
            self.billing['unknown_cost_attempts'] = int(
                self.billing.get('unknown_cost_attempts', 0)) + 1
            self.billing['cost_complete'] = False
        else:
            self.billing['cost'] = round(float(self.billing.get('cost', 0.0)) + turn_cost, 6)

    def _entry_of(self, merged: dict | None, invocation_id: str) -> dict | None:
        if not merged:
            return None
        for item in reversed(merged.get('history') or []):
            if isinstance(item, dict) and item.get('invocation_id') == invocation_id:
                return item
        return None

    def _decorate(
        self,
        payload: dict,
        merged: dict | None,
        *,
        invocation_id: str,
        label: str,
        turn_cost: float | None,
    ) -> dict:
        entry = self._entry_of(merged, invocation_id)
        payload.update({
            'scope': self.scope,
            'scope_id': self.scope_id,
            'invocation_id': invocation_id,
            'model': self.model,
            'context_limit': (entry or {}).get('context_limit') or self.context_limit,
            'turn_label': (entry or {}).get('label') or label,
            'turn_index': (entry or {}).get('index'),
            'turn_cost': entry['cost'] if entry else turn_cost,
        })
        if merged:
            payload['total_cost'] = merged.get('total_cost', 0.0)
            # 权威会话摘要（不含 history，避免事件随对话线性膨胀）
            payload['session_usage'] = session_usage_summary(merged)
        if self.scope == SCOPE_SUBAGENT:
            stats = None
            if merged and self.scope_id:
                stats = (merged.get('subagents') or {}).get(self.scope_id)
            source = stats or self.billing or {}
            payload['task_cost'] = source.get('cost', 0.0)
            payload['cost_complete'] = bool(source.get('cost_complete', True))
            payload['unknown_cost_attempts'] = int(source.get('unknown_cost_attempts', 0))
        elif merged:
            payload['cost_complete'] = bool(merged.get('cost_complete', True))
            payload['unknown_cost_attempts'] = int(merged.get('unknown_cost_attempts', 0))
        else:
            payload['cost_complete'] = turn_cost is not None
            payload['unknown_cost_attempts'] = 0 if turn_cost is not None else 1
        return payload


# ── 模型轮：单轮状态与重试 ──────────────────────────────────────────


class _RoundOutcome:
    """一个**逻辑模型轮**的累计状态（可能跨多次真实 HTTP 请求）。

    重试时：已产出的正文/推理保留（用于续写与最终落库），未完成的
    tool_calls 与 response_items 一律丢弃——它们既不能执行，也不能回放。
    """

    def __init__(self) -> None:
        self.content = ''
        self.reasoning = ''
        self.reasoning_summary: dict[str, str] = {}
        self.tool_call: dict[int, dict] = {}
        self.response_items: list[dict] | None = None
        self.continued = False
        self.response_origin: dict | None = None
        # 本逻辑轮内已**完整**结束（带签名/密文）的推理项。与 content 一样跨重试
        # 累积：它们是已经付费、可原样回放的思考，不随 start_attempt 清空。
        self.reasoning_items: list[dict] = []
        self.finish: str | None = None
        self.attempts = 1
        self.committed = False
        # 最终成功那次请求的耗时统计（见 _timing_payload）；随 assistant 消息落库
        self.timing: dict | None = None
        self.manual_retry = False

    def replay_items(self) -> list[dict] | None:
        """中断时可安全回放的 response_items：已完成的推理项 + 已输出的正文。

        只有**同时存在**完整推理项和后续正文时才返回：推理项必须有紧随其后的
        输出项（OpenAI Responses 对孤立 reasoning 项会 400），而被截断在思考
        途中的块没有签名，本就不会出现在 reasoning_items 里。
        """
        if not self.reasoning_items or not self.content:
            return None
        return [
            *self.reasoning_items,
            {'role': 'assistant', 'content': self.content},
        ]

    @property
    def calls(self) -> list[dict]:
        return [call for _, call in sorted(self.tool_call.items())]

    @property
    def has_text(self) -> bool:
        return bool(self.content or self.reasoning or self.reasoning_summary)

    @property
    def summary_list(self) -> list[str] | None:
        return list(self.reasoning_summary.values()) or None

    def start_attempt(self) -> None:
        """开始一次新的真实请求：丢弃上一次的半截工具调用与推理状态。"""
        self.continued = self.continued or bool(self.content)
        self.tool_call = {}
        self.response_items = None
        self.finish = None
        self.timing = None
        # 推理项只在「已有正文可接续」时才跨请求保留；没有正文的失败尝试，
        # 其推理项既无后续输出项可配对，重发后也会被新的推理取代。
        if not self.content:
            self.reasoning_items = []


MODEL_RETRY_TOOL = '__model_retry__'
MODEL_RETRY_ACTIONS = (
    {'value': 'retry', 'label': '继续重试'},
    {'value': 'retry_without_reasoning', 'label': '跳过断点前的推理状态后重试'},
    {'value': 'stop', 'label': '停止本轮任务'},
)


def _has_reasoning_state(seq: MessageSeq, outcome: _RoundOutcome) -> bool:
    if outcome.reasoning_items or has_response_reasoning(outcome.response_items):
        return True
    # 已被断点或折叠屏蔽、或对当前目标不兼容的历史，不会再次触发此选项。
    if getattr(seq, '_context_model_config', {}).get('api_type') != 'responses':
        return False
    target = getattr(seq, '_context_target_origin', None)
    return any(
        m['role'] == 'assistant'
        and has_response_reasoning(m.get('response_items'))
        and reasoning_compatible(m.get('response_origin'), target)
        for m in seq.to_model_list()
    )


def _model_retry_question(seq: MessageSeq, outcome: _RoundOutcome,
                          exc: ModelRetryPending, rounds: int) -> dict:
    return {
        'type': 'question', 'id': uuid.uuid4().hex, 'tool': MODEL_RETRY_TOOL,
        'question': str(exc) + '\n已暂停本轮任务，等待你的选择；不会在后台无限重试。',
        'retry_actions': [dict(a) for a in MODEL_RETRY_ACTIONS
                          if a['value'] != 'retry_without_reasoning'
                          or _has_reasoning_state(seq, outcome)],
        'phase': exc.phase, 'code': exc.code, 'attempts': exc.attempts,
        **({'reauth_profile': exc.cause.reauth_profile} if exc.code == model_retry.CODE_REAUTH else {}),
        'round': rounds,
    }


def validate_pending_answer(data: dict, answer: str) -> str | None:
    """校验当前实际等待的问题；排队兄弟的问题尚不可回答。"""
    target = data.get('subagent') or data
    retry = target.get('model_retry')
    if retry:
        allowed = {a['value'] for a in retry['event']['retry_actions']}
        if answer not in allowed:
            return '模型恢复动作无效，请选择当前问题提供的操作'
    return None


def _resume_outcome(seq: MessageSeq, checkpoint: dict, answer: str) -> _RoundOutcome:
    outcome = checkpoint['outcome']
    outcome.committed = False
    outcome.manual_retry = True
    if answer == 'retry_without_reasoning':
        # 仅屏蔽现有历史及失败请求的内部状态；后续新推理仍可回放。
        seq.cut_reasoning_replay()
        outcome.reasoning_items.clear()
        outcome.response_items = None
    return outcome


def _session_sampling(usage: '_UsageRecorder', effort: str) -> dict | None:
    """采样参数仅主对话使用；继承持续推理的子代理只读取会话时限。

    每次真实请求前实时读取，滑杆改动对下一次请求立即生效，且无需写入挂起状态。
    """
    if usage.scope != SCOPE_MAIN and effort != 'persistent':
        return None
    if usage.store is None or not usage.conversation_id:
        return None
    getter = getattr(usage.store, 'get_sampling', None)
    if getter is None:
        return None
    try:
        values = getter(usage.conversation_id) or {}
    except Exception:       # noqa: BLE001 —— 采样参数读取失败不应中断对话
        _event('model.sampling.failed', level='WARNING', conversation_id=usage.conversation_id)
        return None
    if usage.scope != SCOPE_MAIN:
        values = {'reasoning_deadline': values.get('reasoning_deadline')}
    sampling = {k: v for k, v in values.items() if v is not None}
    if effort != 'persistent':
        sampling.pop('reasoning_deadline', None)
    return sampling or None


def _timing_payload(
    *, started: float, first_token: float | None, ended: float,
    completion_tokens: int | None, attempts: int, round_no: int,
) -> dict:
    """单次请求耗时：总时长、首字延迟、生成速度 TPS（输出 token ÷ 首字后的生成耗时）。"""
    total_ms = max(0, int(round((ended - started) * 1000)))
    ttft_ms = None if first_token is None else max(0, int(round((first_token - started) * 1000)))
    tps = None
    if completion_tokens and ttft_ms is not None:
        gen_seconds = max(0.0, (ended - first_token))
        # 生成耗时过短（< 50ms）时 TPS 没有意义，退化为按总时长计算
        basis = gen_seconds if gen_seconds >= 0.05 else (ended - started)
        if basis > 0:
            tps = round(completion_tokens / basis, 2)
    return {
        'round': round_no,
        'total_ms': total_ms,
        'ttft_ms': ttft_ms,
        'tps': tps,
        'completion_tokens': completion_tokens,
        'attempts': attempts,
    }


def _usage_label(outcome: _RoundOutcome, round_no: int) -> str:
    """逐轮账本的行标签：正文摘要 → 工具名 → 轮次兜底。"""
    label = ' '.join(outcome.content.split())
    if not label and outcome.tool_call:
        names = [
            (call.get('function') or {}).get('name', 'tool')
            for call in outcome.calls
        ]
        label = '调用工具：' + '、'.join(names)
    return label or f'模型调用第 {round_no} 轮'


def _incomplete_phase(outcome: _RoundOutcome, produced: bool) -> str:
    """中断位置的可辨识标识（供前端区分「还没开口」与「说到一半」）。"""
    if outcome.content:
        return PHASE_PARTIAL_CONTENT
    if outcome.tool_call:
        return PHASE_PARTIAL_TOOL_CALLS
    if produced:
        return PHASE_PARTIAL_REASONING
    return PHASE_BEFORE_OUTPUT


def _record_usage(usage: _UsageRecorder, request: dict, label: str, *,
                  raw: dict | None = None, reason: str | None = None, safe: bool = False):
    """只在中断清理/凭据切换的未知用量结算中容错，正常记账失败原样上抛。"""
    try:
        with _observe(bind, **request):
            if reason is None:
                result = usage.record(raw or {}, invocation_id=request['invocation_id'], label=label)
                if type(result) is dict:
                    _event('model.usage.received', input_tokens=result.get('prompt_tokens'),
                           output_tokens=result.get('completion_tokens'), **request)
                return result
            _event('model.usage.unknown', level='WARNING', **request)
            return usage.record_unknown(invocation_id=request['invocation_id'], label=label, reason=reason)
    except Exception:
        _event('model.usage.failed', level='ERROR', usage_received=reason is None, **request)
        if not safe:
            raise
        return None


def _drop_scratch(seq: MessageSeq, scratch: list) -> None:
    """移除为续写临时插入的消息（按对象身份，绝不误删真实历史）。"""
    if not scratch:
        return
    messages = getattr(seq, '_msgs', None)
    if messages is not None:
        messages[:] = [m for m in messages if not any(m is item for item in scratch)]
    scratch.clear()


def _apply_continuation(
    seq: MessageSeq, scratch: list, outcome: _RoundOutcome, decision, code: str,
) -> None:
    """把已收到的部分正文写进同一条 MessageSeq，并请求模型续写。

    这两条消息是**临时**的：本轮结束（成功 / 失败 / 取消 / 断开）时统一移除，
    最终只落库一条合并后的 assistant 消息，历史里不会留下续写脚手架。
    """
    _drop_scratch(seq, scratch)
    seq.assistant(
        outcome.content, response_items=outcome.replay_items(),
        response_origin=outcome.response_origin,
    )
    seq.user(
        CONTINUATION_PROMPT + '\n' + model_retry.error_note_xml(code, decision.reason)
    )
    messages = getattr(seq, '_msgs', None)
    if messages:
        scratch.extend(messages[-2:])


def _stream_model_round(
    seq: MessageSeq,
    prompt: ScenarioPrompt,
    *,
    tools: list[dict] | None,
    model: str,
    effort: str,
    thinking: bool,
    outcome: _RoundOutcome,
    round_no: int,
    cache: dict,
    usage: _UsageRecorder,
    cancel_event: threading.Event | None = None,
    reasoning_deadline: str | None = None,
) -> Generator[dict, None, None]:
    """驱动一个逻辑模型轮，内含最多 ``MAX_RETRIES`` 次自动重试。

    只在**模型请求边界**重试：工具从不在这里重放，已成功的工具结果原样保留。
    关键次序：``finish`` 到达后不立刻收束，而是继续读到流真正结束——Chat
    Completions 的 usage 统计块可能排在 finish 之后，提前 break 会永久漏记费用。

    退出方式：
        正常返回      —— ``outcome.finish`` 已就绪，调用方可以提交本轮；
        ModelRetryPending —— 模型重试耗尽/不可自动重试，外层保存人工恢复检查点；
        RunCancelled  —— 用户取消，调用方负责保存进展且**不得**继续。
    """
    attempt = 0
    stall_count = 0         # 看门狗判停次数（有独立的重试额度）
    scratch: list = []
    request_started = False
    usage_seen = True
    round_start = time.monotonic()
    request = dict(conversation_id=usage.conversation_id, scope=usage.scope,
                   scope_id=usage.scope_id, model=_identifier(model), round=round_no)
    active = received = output_seen = False
    request_start = round_start
    stage = 'before_request'
    round_status = 'failed'
    _event('model.round.started', **request)

    def begin_request(invocation_id: str) -> None:
        nonlocal active, received, output_seen, request_start, stage
        request.update(invocation_id=invocation_id, attempt=attempt + 1)
        # 真实请求可在同一 attempt 内切换凭据；不要继承前一个请求的输出/用量标记。
        active, received, output_seen = True, False, False
        request_start, stage = time.monotonic(), 'stream'
        _event('model.request.started', **request)

    def end_request(status: str, level: str = 'INFO', **fields) -> None:
        nonlocal active
        if not active:
            return
        active = False
        _event('model.request.' + status, level=level, **request, **fields,
               elapsed_ms=_elapsed_ms(request_start), usage_received=received,
               partial=output_seen and status != 'completed')

    def recovered() -> None:
        if attempt or outcome.manual_retry:
            _event('model.retry.recovered', **request, retries=attempt,
                   reason='manual' if outcome.manual_retry else 'automatic', elapsed_ms=_elapsed_ms(round_start))

    try:
        # 人工恢复仍是同一个逻辑轮，但获得新的有限自动重试额度。
        if outcome.content:
            decision = model_retry.RetryDecision(False, 'manual_retry', '用户选择继续本逻辑轮')
            _apply_continuation(seq, scratch, outcome, decision, decision.code)
        while True:
            model_retry.ensure_not_cancelled(cancel_event, '模型请求前')
            invocation_id = uuid.uuid4().hex
            outcome.start_attempt()
            outcome.attempts = attempt + 1
            produced = False        # 本次请求是否产出过公开事件
            request_started = False  # origin 是请求前元数据，不能据此计费
            usage_seen = False
            finish_item: dict | None = None
            first_token_at: float | None = None
            completion_tokens: int | None = None
            stream_kwargs: dict[str, Any] = {}
            sampling = _session_sampling(usage, effort)
            if reasoning_deadline and effort == 'persistent':
                sampling = {'reasoning_deadline': reasoning_deadline}
            if sampling:
                stream_kwargs['sampling'] = sampling
            started_at = time.monotonic()
            seq._context_tools = tools
            seq._context_model_config = model_config(model)
            from reasoning_state import origin_for
            seq._context_target_origin = origin_for(seq._context_model_config)
            seq._context_usage = None
            context_sent = None
            seq._context_usage_consumer = None
            if usage.scope == SCOPE_MAIN and usage.store is not None and usage.conversation_id and hasattr(usage.store, 'set_state'):
                from .context_usage import NAMESPACE, KEY
                seq._context_usage_consumer = lambda value: usage.store.set_state(usage.conversation_id, NAMESPACE, KEY, value)
            begin_request(invocation_id)
            with _observe(bind, **request):
                stream = stream_completions(
                    seq, tools=tools, model=model, effort=effort, thinking=thinking,
                    prompt_cache_key=cache.get('key'),
                    # 即使 fork 继承父会话缓存键，或上游改写键，OAuth 会话仍按本地作用域隔离。
                    oauth_session_id=usage.scope_id if usage.scope == SCOPE_SUBAGENT else usage.conversation_id,
                    cancel_event=cancel_event,
                    **stream_kwargs,
                )

            def _timing_event() -> dict | None:
                """本次请求的耗时事件（仅主对话；子代理不展示）。"""
                if usage.scope != SCOPE_MAIN:
                    return None
                return {'type': 'timing', **_timing_payload(
                    started=started_at, first_token=first_token_at,
                    ended=time.monotonic(), completion_tokens=completion_tokens,
                    attempts=attempt + 1, round_no=round_no,
                )}

            stream_error = False
            try:
                try:
                    iterator = iter(stream)
                    while True:
                        # 只在 next(adapter) 边界把异常识别成模型错误；记账、缓存
                        # 写入等本地 OSError/JSONDecodeError 不能借此伪装为挂起。
                        try:
                            model_retry.ensure_not_cancelled(cancel_event, '模型流安全边界')
                            # 只绑定同步驱动区间：引擎向调用者 yield 时已恢复外层上下文。
                            with _observe(bind, **request):
                                item = next(iterator)
                        except StopIteration:
                            break
                        except Exception:
                            stream_error = True
                            raise
                        kind = item.get('type')
                        context = getattr(seq, '_context_usage', None)
                        if usage.scope == SCOPE_MAIN and context is not None and context is not context_sent:
                            context_sent = context
                            yield {'type': 'context_usage', 'context': context}
                        if kind not in ('_response_origin', '_prompt_cache_reset'):
                            request_started = True
                        if kind == '_response_origin':
                            origin = item.get('origin')
                            if outcome.response_origin != origin:
                                outcome.reasoning_items.clear()
                            outcome.response_origin = origin
                            continue
                        if kind == '_tick':
                            # 适配器在上游静默期间的心跳：不是模型输出。借此
                            # 在「等推理 / 等摘要」的长静默里也能即时响应取消
                            # （否则阻塞读会让取消拖到下一个事件或超时才生效）。
                            model_retry.ensure_not_cancelled(cancel_event, '等待模型响应')
                            continue
                        if kind == '_prompt_cache_reset':
                            end_request('interrupted', 'WARNING', reason='credential_switch')
                            _reset_prompt_cache(seq, cache, item.get('key'))
                            # 凭据已切换：旧凭据签发的推理密文不可再使用
                            outcome.reasoning_items.clear()
                            # 适配器在**同一次** stream_completions 调用内部又发了
                            # 一个真实 HTTP 请求（Claude 凭据切换后的一次性恢复）。
                            # 计费身份必须跟着换：同一个 invocation_id 会被
                            # save_usage 判定为「重复到达」而丢弃第二次的用量。
                            # 换 ID 之前先给已经发生过的那次请求结账——拿不到
                            # usage 就如实记未知，绝不当作免费。
                            settled = _record_usage(
                                usage, request, _usage_label(outcome, round_no), safe=True,
                                reason='上游凭据切换后重发请求，前一次请求的用量未知',
                            ) if not usage_seen else None
                            usage_seen = True
                            if settled is not None:
                                yield {'type': 'usage', 'usage': settled}
                            invocation_id = uuid.uuid4().hex
                            begin_request(invocation_id)
                            usage_seen = False
                            request_started = False
                            continue
                        if kind == '_prompt_cache_key':
                            _commit_prompt_cache(seq, cache, item.get('key'))
                            continue
                        if kind == '_reasoning_item':
                            # 完整推理项：只保存、绝不下发前端
                            outcome.reasoning_items.append(item['item'])
                            continue
                        if kind == '_response_items':
                            # Responses 的内部推理状态：只落库回传，绝不下发前端
                            # completed.output 只覆盖末次请求，续写时不能用它替代
                            # 已累计的正文；从完整 content + 最终 tool_calls 重建。
                            outcome.response_items = (
                                None if outcome.continued else item.get('items') or []
                            )
                            continue
                        if kind == 'usage':
                            usage_seen = received = True
                            completion_tokens = int(
                                (item.get('usage') or {}).get('completion_tokens') or 0
                            ) or completion_tokens
                            yield {'type': 'usage', 'usage': _record_usage(
                                usage, request, _usage_label(outcome, round_no), raw=item.get('usage'),
                            )}
                            continue
                        if kind == 'finish':
                            # 延迟提交：尾部 usage 还没到，流也还没确认结束
                            outcome.finish = item.get('content')
                            finish_item = item
                            continue
                        if first_token_at is None and kind in (
                            'reasoning', 'reasoning_summary', 'content', 'tool',
                        ):
                            first_token_at = time.monotonic()
                            _event('model.response.first_output', level='DEBUG', **request,
                                   first_output_ms=round((first_token_at - request_start) * 1000))
                        if kind == 'tool' and item.get('name'):
                            tool_obj = prompt.get_tool_by_name(item['name'])
                            if tool_obj is not None:
                                item['display_name'] = tool_obj.display_name
                        produced = output_seen = True
                        _accumulate(outcome, item)
                        yield item
                    if finish_item is None:
                        # 适配器没抛异常就把流读完了（mock / 第三方适配器可能
                        # 如此）。没有 finish 就不是一次完整响应：在 try 内抛出
                        # 与真实中断同型的异常，让它走**同一条**错误路径
                        #（记未知用量 → 重试 → 耗尽后 error 段），而不是在外面
                        # 裸 raise 一个既无事件、也无计量、也无重试的失败。
                        stream_error = True
                        raise ModelStreamIncomplete(
                            '模型流结束时没有给出 finish_reason（响应不完整）',
                            phase=_incomplete_phase(outcome, produced),
                        )
                finally:
                    # 客户端断开 / 取消 / 异常：立刻关掉上游连接，停止烧 token
                    with _observe(bind, **request):
                        stream.close()
            except (GeneratorExit, RunCancelled):
                raise
            except Exception as exc:  # noqa: BLE001 —— 统一分类后决定重试
                # 只接管「普通异常」：SystemExit / KeyboardInterrupt 这类
                # BaseException 必须原样穿透，否则进程退出会被降级成一次
                # 可重试的模型失败，甚至触发退避 sleep。
                decision = model_retry.classify_model_error(exc)
                transport = stream_error and model_retry.is_transport_error(exc)
                if not transport:
                    # 本地程序/记账错误必须暴露，不自动重试、不进入人工模型恢复。
                    raise
                http_status = getattr(exc, 'status', None)
                interrupted = output_seen or finish_item is not None or isinstance(exc, ModelStreamIncomplete)
                end_request('interrupted' if interrupted else 'failed',
                            'WARNING' if decision.retryable or finish_item is not None else 'ERROR',
                            error_code=decision.code, retryable=decision.retryable and finish_item is None,
                            http_status=http_status if type(http_status) is int else None,
                            reason='after_finish' if finish_item is not None else _incomplete_phase(outcome, produced))
                if finish_item is not None:
                    # 完整响应后的传输中断不再花钱重发；本地记账错误仍须原样失败。
                    if not usage_seen:
                        usage_seen = True
                        settled = _record_usage(
                            usage, request, _usage_label(outcome, round_no),
                            reason=f'finish 之后连接中断，未收到用量统计：{exc}',
                        )
                        yield {'type': 'usage', 'usage': settled}
                    timing_event = _timing_event()
                    if timing_event is not None:
                        outcome.timing = {k: v for k, v in timing_event.items() if k != 'type'}
                        yield timing_event
                    round_status = 'completed'
                    recovered()
                    yield finish_item
                    return
                phase = getattr(exc, 'phase', None) or _incomplete_phase(outcome, produced)
                if not usage_seen:
                    usage_seen = True
                    # 这次请求已经消耗了上游算力，却拿不到用量：如实记未知，
                    # 不能因为失败就当作免费。
                    settled = _record_usage(
                        usage, request, _usage_label(outcome, round_no),
                        reason=decision.reason,
                    )
                    if settled is not None:
                        yield {'type': 'usage', 'usage': settled}
                stalled = decision.code == model_retry.CODE_STREAM_STALLED
                if stalled:
                    stall_count += 1
                stall_exhausted = stalled and stall_count > model_retry.MAX_STALL_RETRIES
                if not decision.retryable or attempt >= MAX_RETRIES or stall_exhausted:
                    if not decision.retryable:
                        detail = f'模型请求失败（{decision.code}）：{decision.reason}'
                    elif stall_exhausted and attempt < MAX_RETRIES:
                        detail = (
                            f'模型流静默超时已达专用重试上限'
                            f'（{model_retry.MAX_STALL_RETRIES} 次，重试会作废已有思考并重复计费）：'
                            f'{decision.reason}'
                        )
                    else:
                        detail = (
                            f'模型请求连续失败 {attempt + 1} 次，已达自动重试上限'
                            f'（{MAX_RETRIES} 次）：{decision.reason}'
                        )
                    if decision.retryable:
                        _event('model.retry.exhausted', level='ERROR', **request, retries=attempt,
                               error_code=decision.code, reason='stall_limit' if stall_exhausted else 'retry_limit')
                    _event('model.retry.manual_pending', level='WARNING', **request, retries=attempt,
                           error_code=decision.code, retryable=decision.retryable)
                    round_status = 'pending'
                    # 不发送终态 error：外层把逻辑轮保存为人工恢复检查点。
                    raise ModelRetryPending(
                        detail, attempts=attempt + 1, code=decision.code,
                        phase=phase, cause=exc,
                    ) from exc
                attempt += 1
                # 流错误中的提示和常规 HTTP Retry-After 策略分开；后者保留原上限。
                if (isinstance(exc, ModelStreamIncomplete) and exc.protocol == 'responses'
                        and decision.retry_after is not None):
                    delay = decision.retry_after
                else:
                    delay = model_retry.backoff_delay(attempt, decision.retry_after)
                wait_start = time.monotonic()
                stage = 'backoff'
                with model_retry.retry_window(delay, cancel_event, main=usage.scope == SCOPE_MAIN) as wait:
                    _event('model.retry.scheduled', level='WARNING', **request, retries=attempt,
                           retry_id=wait.id, error_code=decision.code,
                           delay_ms=delay * 1000, partial=produced)
                    yield {
                        'type': 'retry',
                        'attempt': attempt,
                        'max_retries': MAX_RETRIES,
                        'delay': delay,
                        'retry_id': wait.id,
                        'retry_at': wait.retry_at,
                        'can_retry_now': wait.manual,
                        'partial': produced,
                        'content': decision.reason,
                        'round': round_no,
                        'phase': phase,
                        'code': decision.code,
                    }
                    model_retry.sleep_for_retry(delay, wait if wait.manual else cancel_event)
                model_retry.ensure_not_cancelled(cancel_event, '重试前')
                _event('model.retry.woken', **request, retry_id=wait.id, retries=attempt, elapsed_ms=_elapsed_ms(wait_start),
                       reason='manual' if wait.wake.is_set() else 'timer')
                stage = 'before_request'
                yield {'type': 'retry_start', 'retry_id': wait.id}
                if outcome.content:
                    # 已经有正文：保存进展并发起**新请求**续写（非断点续传）
                    _apply_continuation(seq, scratch, outcome, decision, decision.code)
                continue
            # 流干净结束，且 finish 已收到（无 finish 的情况已在 try 内抛出）
            if not usage_seen:
                usage_seen = True
                yield {'type': 'usage', 'usage': _record_usage(
                    usage, request, _usage_label(outcome, round_no),
                    reason='上游本次请求没有返回用量统计',
                )}
            end_request('completed')
            round_status = 'completed'
            recovered()
            timing_event = _timing_event()
            if timing_event is not None:
                outcome.timing = {k: v for k, v in timing_event.items() if k != 'type'}
                yield timing_event
            yield finish_item
            return
    except (GeneratorExit, RunCancelled) as exc:
        if round_status != 'completed':
            cancelled = isinstance(exc, RunCancelled) or (cancel_event is not None and cancel_event.is_set())
            round_status = 'cancelled' if cancelled else 'interrupted'
            if stage == 'backoff':
                _event('model.retry.' + round_status, **request, retries=attempt, elapsed_ms=_elapsed_ms(wait_start))
            end_request(round_status, reason='cancelled' if cancelled else 'closed')
        raise
    except Exception:
        end_request('failed', 'ERROR', error_code=model_retry.CODE_INTERNAL)
        raise
    finally:
        _event('model.round.finished', **request, status=round_status, elapsed_ms=_elapsed_ms(round_start),
               retries=attempt, reason=stage)
        # close/RunCancelled 可发生在任意 yield（含重试/usage 边界）。只结算
        # 已观察到请求事件且尚未结账的 invocation；GeneratorExit 绝不 yield。
        if request_started and not usage_seen:
            usage_seen = True
            _record_usage(
                usage, request, _usage_label(outcome, round_no), safe=True,
                reason='模型请求已开始，但取消或中断时尚未收到用量统计',
            )
        # 续写脚手架永远不进历史：无论成功、失败、取消还是客户端断开
        _drop_scratch(seq, scratch)


def _controlled_model_round(seq, prompt, *, child_control=None, **kwargs):
    """Continue a child's exact logical round; tools are never driven by this loop.

    The previous adapter is closed and its usage settled before changing recorder.model.
    Checkpoints retain the entire seq, including completed tools; partial tool arguments
    are discarded. The child lock seals the processing boundary before returning, so an
    HTTP request can never be accepted after the last opportunity to apply it.
    """
    child = child_control
    if child is None:
        yield from _stream_model_round(seq, prompt, **kwargs)
        return kwargs['model'], kwargs['effort'], kwargs['thinking']
    outcome = kwargs['outcome']
    rounds = kwargs['round_no']
    while True:
        command = child.boundary(seq, rounds, outcome)
        if command is None:
            try:
                yield from _stream_model_round(seq, prompt, **kwargs)
            except (RunCancelled, ModelRetryPending):
                command = child.boundary(seq, rounds, outcome, state='pending')
                if command is None:
                    raise
            else:
                command = child.boundary(seq, rounds, outcome, state='processing')
                if command is None:
                    return child.model, child.effort, child.thinking
        action, model, effort, thinking = command
        if action == 'stop':
            raise ChildStopped(CHILD_STOP_ERROR)
        # Do not rewrite any saved history. Client's target-origin compatibility
        # layer filters older response_items; only the in-flight scratch is trimmed.
        from reasoning_state import compatible, origin_for
        target = origin_for(model_config(model))
        if not compatible(outcome.response_origin, target):
            outcome.reasoning_items.clear()
        outcome.tool_call.clear()
        outcome.response_items = None
        outcome.finish = None
        outcome.timing = None
        previous = child.model
        usage = kwargs['usage']
        usage.model = model
        if usage.billing is not None:
            usage.billing['model'] = model
            usage.billing['effort'] = effort
        kwargs.update(model=model, effort=effort, thinking=thinking)
        child.switched(model, effort, thinking)
        _event('subagent.model_changed', conversation_id=usage.conversation_id,
               scope=usage.scope, scope_id=usage.scope_id, model=_identifier(model), round=rounds)
        yield {'type': 'model_changed', 'model': model, 'effort': effort,
               'previous_model': previous, 'state': 'model_changed'}


def _accumulate(outcome: _RoundOutcome, item: dict) -> None:
    """把一个流段累积进本轮状态（与 cli_test.py 的 tool_call 逻辑一致）。"""
    kind = item.get('type')
    text = item.get('content', '') or ''
    if kind == 'reasoning':
        outcome.reasoning += text
    elif kind == 'reasoning_summary':
        key = f"{item.get('item_id', '')}:{item.get('summary_index', 0)}"
        if item.get('new') or key not in outcome.reasoning_summary:
            outcome.reasoning_summary[key] = ''
        outcome.reasoning_summary[key] += text
    elif kind == 'content':
        outcome.content += text
    elif kind == 'tool':
        index = item['index']
        if item.get('new'):
            outcome.tool_call[index] = {
                'id': item['id'],
                'index': index,
                'type': 'function',
                'function': {'name': item['name'], 'arguments': text},
            }
        elif index in outcome.tool_call:
            if item.get('replace'):
                outcome.tool_call[index]['function']['arguments'] = text
            else:
                outcome.tool_call[index]['function']['arguments'] += text


def _reset_prompt_cache(seq: MessageSeq, cache: dict, key) -> None:
    """Claude 凭据切换：清除失效亲和状态，改用新的临时路由键。"""
    fresh = key if isinstance(key, str) and key.strip() else str(uuid.uuid4())
    cache['key'] = fresh.strip()
    setattr(seq, '_prompt_cache_key', cache['key'])
    store, cid = cache.get('store'), cache.get('conversation_id')
    if store is not None and cid:
        store.delete_state(cid, PROMPT_CACHE_STATE_NAMESPACE, cache['state_key'])


def _commit_prompt_cache(seq: MessageSeq, cache: dict, key) -> None:
    """上游确认的路由键：持久化，供下一工具轮与下一次请求沿用成功路由。"""
    if not isinstance(key, str) or not key.strip():
        return
    cache['key'] = key.strip()
    setattr(seq, '_prompt_cache_key', cache['key'])
    store, cid = cache.get('store'), cache.get('conversation_id')
    if store is not None and cid:
        store.set_state(
            cid, PROMPT_CACHE_STATE_NAMESPACE, cache['state_key'], cache['key'],
        )


def _is_interactive_tool(tool) -> bool:
    """是否为 CLI 交互式工具（需要用户在终端等外部环境输入，Web 服务无法同步处理）。"""
    return bool(getattr(tool, 'interactive', False))


def prepare_prompt(
    prompt: ScenarioPrompt,
    model: str | None = None,
    skill_catalog: SkillCatalog | None = None,
) -> ScenarioPrompt:
    """为 Web 服务准备角色实例：翻译交互工具、按角色注入可视化并裁剪模型能力。

    - CliSimpleQuestionTool → WebSimpleQuestionTool（同名，Web 端挂起式提问）
    - 其他无法翻译的 interactive 工具 → 过滤（避免请求阻塞）
    - enable_visualization=True → 注入 visualize 工具与对应 System 指令
    - 当前模型 supports_vision=False → 关闭通用 read_image 工具，避免 system
      prompt 与 function schema 向模型宣称不存在的视觉能力
    - 按需注入 Skill Catalog 与 load_skill 工具

    调用方必须保证传入的是**每请求新建**的实例（registry.get 已保证），
    此处直接改写其 tools 属性不会影响其他请求。
    """
    if getattr(prompt, '_workbench_prepared_frozen', False):
        if model is not None:
            model_config(model)  # 模型删除仍在消费检查点之前报错。
        return prompt
    prepared = []
    for t in prompt.tools:
        # visualize / fold_context 是 Web 运行时能力：先移除旧注入结果，再按角色开关
        # 统一注册，保证重复 prepare_prompt() 时仍严格为零个或一个。
        if t.name in (VISUALIZE_TOOL.name, FOLD_CONTEXT_TOOL.name):
            continue
        if _is_interactive_tool(t):
            web_tool = to_web_tool(t)
            if web_tool is not None:
                prepared.append(web_tool)
        else:
            prepared.append(t)
    if prompt.enable_visualization:
        prepared.append(VISUALIZE_TOOL)
    if getattr(prompt, 'enable_context_fold', False):
        prepared.append(FOLD_CONTEXT_TOOL)
    prompt.tools = prepared

    # 角色开关是可视化 / 上下文折叠能力的唯一来源。移除旧说明后按需放在运行时
    # System 块首位，既保证幂等，也不覆盖调用方预先放入的其他运行时上下文。
    runtime_blocks = [
        block for block in list(getattr(prompt, 'runtime_context_blocks', []))
        if block not in (VISUALIZATION_SYSTEM_GUIDE, CONTEXT_FOLD_SYSTEM_GUIDE)
    ]
    if getattr(prompt, 'enable_context_fold', False):
        runtime_blocks.insert(0, CONTEXT_FOLD_SYSTEM_GUIDE)
    if prompt.enable_visualization:
        runtime_blocks.insert(0, VISUALIZATION_SYSTEM_GUIDE)
    prompt.runtime_context_blocks = runtime_blocks

    # Skill 元数据只写入本次实例的运行时 system 块；完整 SKILL.md 由
    # LoadSkillTool 懒加载，避免所有文档挤占上下文。Skill 索引读取失败不应
    # 静默吞掉，否则模型会看到过期/不完整能力目录而难以排查。
    if skill_catalog is not None:
        catalog_block = skill_catalog.catalog_block()
        if catalog_block:
            prompt.runtime_context_blocks.append(catalog_block)
            if not any(t.name == 'load_skill' for t in prompt.tools):
                prompt.tools.append(LoadSkillTool(skill_catalog))

    # 子代理模型列表：每次准备 Prompt 对用户设置做一次快照，system「# 子代理模型」块
    # 与调用时的 model 校验共用同一份（中途改设置只影响下一次请求）。只对开启子代理
    # 的角色生效；build() 在 enable_subagent=False 时同样不会渲染该块。
    if getattr(prompt, 'enable_subagent', False):
        snapshot = load_subagent_models()
        prompt.subagent_models = tuple(snapshot)
        prompt.subagent_guide = render_subagent_guide(snapshot)
    else:
        prompt.subagent_models = ()
        prompt.subagent_guide = ''
    if model is not None:
        cfg = model_config(model)
        prompt.enable_read_video = video_enabled(cfg)
        if not cfg.get('supports_vision', True):
            prompt.enable_read_image = False
        # 主模型的能力限制不应覆盖角色授予 work 子代理的生图权限。
        if prompt.enable_image_generation and not cfg.get('supports_image_generation', False):
            prompt._image_generation_limited_by_model = True
            prompt.enable_image_generation = False
    return prompt


def run_agent(
    seq: MessageSeq,
    prompt: ScenarioPrompt,
    model: str,
    effort: str = 'high',
    thinking: bool = True,
    max_rounds: int | None = None,
    role: str | None = None,
    conversation_store: ConversationStore | None = None,
    conversation_id: str | None = None,
    start_rounds: int = 0,
    cwd: str | None = None,
    defer_pending: bool = False,
    prompt_cache_key: str | None = None,
    cancel_event: threading.Event | None = None,
    persist_messages: bool = True,
    usage_scope: str = SCOPE_MAIN,
    usage_scope_id: str | None = None,
    billing: dict | None = None,
    cancel_root: bool = True,
    resume_outcome: _RoundOutcome | None = None,
    child_control=None,
    reasoning_deadline: str | None = None,
) -> Generator[dict, None, dict | None]:
    """运行完整的 Agent 循环（含工具调用），逐段产出结果。

    Args:
        max_rounds: 模型请求的最大轮数（每轮 = 一次流式请求）。
            None 表示不限（与 cli_test.py 行为完全一致）。
            设置有限值可防止 HTTP 服务中模型反复请求工具导致死循环。
        role: 角色 key（用于挂起恢复时重建 Prompt；HTTP 接口必须传入）。
        conversation_store / conversation_id: 同时提供时，每轮结束（含客户端
            中断与挂起）把完整消息历史写回会话数据库（含 tool 消息），
            保证历史会话随时可续聊、可回放。
        start_rounds: 起始已完成轮数（挂起恢复时传入）。
            ``round_start`` 段的轮号由它延续，挂起恢复后不会从 1 重新开始。
        cwd: 会话工作目录（工具默认执行目录）；None / 空串表示未设置，
            工具回退为进程当前目录 os.getcwd()。
        defer_pending: 为 True 时，遇到挂起工具不写入全局 pending_store，
            而通过生成器返回值把挂起调用及剩余调用交给外层管理。子代理使用
            该模式，以便把子循环与主循环上下文作为一个整体保存和恢复。
        prompt_cache_key: 上游 Prompt Cache 路由键。主循环优先恢复数据库中
            上游最后确认的键，旧会话以 conversation_id 初始化；子代理传入
            独立键；无会话 ID 时绑定到 seq。
        cancel_event: 协作取消信号（API 传入 ``RunManager`` 的 ``run.cancel``）。
            在模型请求边界、退避等待与工具边界检查；置位后立即停止，
            **不会**被降级成一次普通失败。
        persist_messages: 是否把消息历史写回 ``conversation_id``。子代理必须
            传 False：它有独立上下文，写回会覆盖父会话的消息。
        usage_scope / usage_scope_id: 计费作用域。子代理用
            ``('subagent', sub_id)``：费用计入会话总额并单独统计，不混入主
            累计、不覆盖主上下文水位；Prompt Cache 状态键也随之隔离。
        billing: 子任务级计费累计器（见 ``new_billing``），跨挂起恢复继续累加。
        cancel_root: 本次调用是否是取消的收敛点。主循环为 True（取消时保存进展
            并干净收尾）；子循环必须为 False，让 ``RunCancelled`` 继续向上抛，
            否则父代理会把「用户取消」当成一次普通子失败接着往下跑。

    子代理作用域（``usage_scope='subagent'``）下，工具拿到的会话状态存储是隔离
    视图（``SubagentStateStore``）：todo 等会话级状态工具读写的是子代理自己的
    副本，不会覆盖主代理的数据。
    """
    prompt._workbench_prepared_frozen = True
    seq._prompt_snapshot = prompt
    seq._subagent_id = usage_scope_id if usage_scope == SCOPE_SUBAGENT else None
    # 在首次请求前持久化接收的用户消息；模型失败/挂起不丢快照。
    _freeze_round_time(seq)
    _persist_conversation(seq, conversation_store, conversation_id, persist_messages)
    rounds = start_rounds
    cache_state_key = _cache_state_key(usage_scope, usage_scope_id)
    cache = {
        'key': _resolve_prompt_cache_key(
            seq, conversation_id, prompt_cache_key, conversation_store,
            state_key=cache_state_key,
        ),
        'store': conversation_store,
        'conversation_id': conversation_id,
        'state_key': cache_state_key,
    }
    usage_recorder = _UsageRecorder(
        conversation_store, conversation_id, model,
        scope=usage_scope, scope_id=usage_scope_id, billing=billing,
    )
    # 仅运行时绑定，音频回放必须重新核对本会话附件索引；不把 store 写入历史。
    seq._media_scope = (conversation_store, conversation_id)
    # 工具侧的会话状态存储：子代理拿隔离视图（独立 todo 等），主对话直接用会话库
    tool_store = (
        scoped_state_store(conversation_store, usage_scope_id)
        if usage_scope == SCOPE_SUBAGENT else conversation_store
    )
    # 上下文折叠线：只对主对话生效。子代理有独立 seq 且不落库，不挂载（seq.compaction
    # 保持 None），fold_context 工具据此拒绝在子代理里执行。挂载时校验被折叠前缀的
    # 指纹，历史被编辑 / 截断则本次按原文发送。
    if usage_scope == SCOPE_MAIN:
        compaction.attach_validated(
            seq, conversation_store, conversation_id,
            compaction.non_system(seq.to_list(include_tool_results=True)),
        )
    ended = False
    try:
        while True:
            if resume_outcome is None:
                rounds += 1
            if max_rounds is not None and rounds > max_rounds:
                if not ended:
                    _event('model.round.limit', level='WARNING', conversation_id=conversation_id,
                           scope=usage_scope, scope_id=usage_scope_id, round=rounds)
                    yield {
                        'type': 'error',
                        'content': f'工具调用轮数超过上限（{max_rounds}），已中止本轮对话',
                    }
                return
            # Only a fresh main-model round may consume the root inbox: the whole
            # previous tool batch is closed, and a resumed retry is not a new round.
            applied = rounds > 1 and resume_outcome is None and usage_scope == SCOPE_MAIN and apply_run_user_messages(
                seq, conversation_id, cancel_event, ending=ended,
                persist=lambda staged: _persist_conversation(
                    seq, conversation_store, conversation_id, persist_messages, appended=staged,
                ),
            )
            if ended and not applied:
                return
            ended = False
            tools = prompt.build_tools()
            _freeze_round_time(seq)
            outcome = resume_outcome if resume_outcome is not None else _RoundOutcome()
            if resume_outcome is None:
                yield {'type': 'round_start', 'round': rounds}
            resume_outcome = None
            try:
                model, effort, thinking = yield from _controlled_model_round(
                    seq, prompt, child_control=child_control,
                    tools=tools, model=model, effort=effort, thinking=thinking,
                    outcome=outcome, round_no=rounds, cache=cache,
                    usage=usage_recorder, cancel_event=cancel_event,
                    reasoning_deadline=reasoning_deadline,
                )
            except RunCancelled:
                # 取消：保存已经产出的进展，**不**再发起任何请求。
                # 子循环（cancel_root=False）必须继续上抛，否则父代理会把
                # 「用户取消」当成一次普通子失败接着跑下去。
                _commit_partial_assistant(seq, outcome)
                _persist_conversation(
                    seq, conversation_store, conversation_id, persist_messages,
                )
                if cancel_root:
                    return
                raise
            except ModelRetryPending as exc:
                event = _model_retry_question(seq, outcome, exc, rounds)
                checkpoint = {'outcome': outcome, 'event': event}
                pending = {
                    'pending': True, 'id': event['id'], 'call': None,
                    'remaining_calls': [], 'rounds': rounds, 'model_retry': checkpoint,
                }
                if defer_pending:
                    # 返回纯数据检查点，不保存生成器或占住 worker。
                    try:
                        yield event
                    except (GeneratorExit, RunCancelled):
                        _commit_partial_assistant(seq, outcome)
                        raise
                    return pending
                _save_pending(
                    seq, None, [], role=role, model=model, effort=effort,
                    thinking=thinking, max_rounds=max_rounds, qid=event['id'],
                    conversation_id=conversation_id,
                    rounds=rounds, cwd=cwd, model_retry_checkpoint=checkpoint,
                    conversation_store=conversation_store,
                )
                # DB 可展示已输出正文，pending 保存的 seq 不含这条临时提交，
                # 恢复时仍在同一 outcome 中续写，最终只提交一条合并消息。
                _commit_partial_assistant(seq, outcome)
                yield event
                return
            except ModelRetryExhausted:
                # 重试耗尽 / 永久性错误：错误段已在 _stream_model_round 中产出
                #（带 phase，绝不伪造 finish）。保存进展后如实失败。
                _commit_partial_assistant(seq, outcome)
                _persist_conversation(
                    seq, conversation_store, conversation_id, persist_messages,
                )
                raise
            except GeneratorExit:
                # 客户端断开 / 上层关闭生成器：把已产出的部分内容写回历史，
                # 保证保存的会话不丢失上下文（正常 finish 路径不会走到这里）。
                #
                # tool_calls 只有在**已收到合法完整的 finish=tool_calls** 时才
                # 保留——那种情况下调用参数已经收全，只是还没来得及执行。流被
                # 中途掐断时它们是半截 JSON：写进历史会在下一轮被 repair 补一条
                # 伪造的中断说明，甚至被恢复路径当成「待执行调用」真的跑掉。
                _commit_partial_assistant(
                    seq, outcome, keep_tool_calls=(outcome.finish == 'tool_calls'),
                )
                raise
            except Exception:
                # 本地程序错误仍失败，但不丢已发出的正文。
                _commit_partial_assistant(seq, outcome)
                raise
            # 流已确认完整结束（尾部 usage 也已消费），现在才提交本轮
            if outcome.finish == 'stop':
                seq.assistant(
                    outcome.content, outcome.reasoning,
                    response_items=outcome.response_items,
                    response_origin=outcome.response_origin,
                    reasoning_summary=outcome.summary_list,
                    timing=outcome.timing,
                )
                outcome.committed = True
                ended = True
                continue
            elif outcome.finish == 'tool_calls':
                calls = outcome.calls
                seq.assistant(
                    outcome.content, outcome.reasoning, calls,
                    response_items=outcome.response_items,
                    response_origin=outcome.response_origin,
                    reasoning_summary=outcome.summary_list,
                    timing=outcome.timing,
                )
                outcome.committed = True
                try:
                    # 同轮调用分段执行，相邻的可并发调用同时运行，其余按原序串行。
                    if child_control is not None:
                        child_control.phase('tools')
                    stopped = yield from _execute_calls(
                        seq, prompt, calls,
                        conversation_id=conversation_id,
                        conversation_store=tool_store,
                        cwd=cwd,
                        model=model,
                        effort=effort,
                        thinking=thinking,
                        max_rounds=max_rounds,
                        cancel_event=cancel_event,
                    )
                    if stopped is not None:
                        i, ret = stopped
                        call = calls[i]
                        pending_result = {
                            **ret,
                            'call': ret.get('call') or call,
                            'remaining_calls': ret.get('remaining_calls', calls[i + 1:]),
                            'rounds': ret.get('rounds', rounds),
                        }
                        if defer_pending:
                            return pending_result
                        # 挂起式提问/确认：保存状态，结束本轮（等待回答后恢复）
                        _save_pending(
                            seq, pending_result['call'], pending_result['remaining_calls'],
                            role=role, model=model, effort=effort,
                            thinking=thinking, max_rounds=max_rounds,
                            qid=ret['id'],
                            conversation_id=conversation_id,
                            rounds=rounds,
                            cwd=cwd,
                            subagent=ret.get('subagent'),
                            conversation_store=conversation_store,
                        )
                        return
                except RunCancelled:
                    # 主循环收敛（保存并结束），子循环继续上抛。
                    _persist_conversation(
                        seq, conversation_store, conversation_id, persist_messages,
                    )
                    if cancel_root:
                        return
                    raise
            else:
                # 未知 finish 原因：终止（与 cli_test.py 的 wtf 分支一致）
                _commit_partial_assistant(seq, outcome)
                return
            # 本轮已完整写回 seq（assistant / tool 消息），立即持久化到会话库。
            # 客户端随时中断（如断开连接、引擎阻塞在模型流上无法及时收尾）时，
            # 已完成轮次均已落库，不会出现「中止后整轮丢失」；
            # 外层 finally 仅兜底中断瞬间的部分内容（GeneratorExit 注入路径）。
            _persist_conversation(
                seq, conversation_store, conversation_id, persist_messages,
            )
    finally:
        # 无论正常结束、挂起还是客户端中断，都把最新历史写回会话数据库
        # （usage 已在每轮 usage 段到达时增量写回，无需在此处理）
        _persist_conversation(
            seq, conversation_store, conversation_id, persist_messages,
        )
        seq.clear_image_inputs()
        seq.clear_image_outputs()


def _commit_partial_assistant(
    seq: MessageSeq, outcome: _RoundOutcome, *, keep_tool_calls: bool = False,
) -> bool:
    """把中断时已收到的部分输出写回历史（幂等）。

    默认**丢弃**未完成的 tool_calls 与上游整轮 response_items：半截调用既不能
    执行，也不能作为加密推理状态回传。只有「已收到完整 finish=tool_calls、仅仅
    还没执行」这一种情况才允许 keep_tool_calls=True 保留调用结构，交由
    ``repair_unanswered_tool_calls`` 统一收尾。

    例外：中断前已**完整结束**的推理项（带签名）连同已输出正文，以
    ``replay_items`` 形式保留——输出上限 / 断线截断在正文阶段时，花掉的思考
    不会白费，下一次请求可原样回放。截断在思考途中的块没有签名，无法保留。
    """
    if outcome.committed or not (outcome.has_text or outcome.tool_call):
        return False
    calls = outcome.calls if keep_tool_calls else None
    seq.assistant(
        outcome.content, outcome.reasoning, calls or None,
        response_items=(
            outcome.response_items if keep_tool_calls else outcome.replay_items()
        ),
        response_origin=outcome.response_origin,
        reasoning_summary=outcome.summary_list,
        timing=outcome.timing,
    )
    outcome.committed = True
    return True

def _restore_messages(messages: list[dict]) -> MessageSeq:
    seq = MessageSeq()
    for m in messages:
        seq.append(
            m['role'], m.get('content', ''),
            reasoning=m.get('reasoning_content'), reasoning_summary=m.get('reasoning_summary'),
            tool_calls=m.get('tool_calls'), tool_call_id=m.get('tool_call_id'),
            tool_results=m.get('tool_results'), image_inputs=m.get('image_inputs'),
            image_outputs=m.get('image_outputs'), response_items=m.get('response_items'),
            response_origin=m.get('response_origin'), timing=m.get('timing'),
            user_meta=m.get('user_meta'),
        )
    return seq


def _stop_pending_data(data: dict, store: ConversationStore | None = None) -> None:
    """只保存检查点进展、闭合已启动子任务；绝不恢复工具或模型请求。"""
    store = store or data.get('_store')
    seq = _restore_messages(data['messages'])
    retry = data.get('model_retry')
    if retry:
        retry['outcome'].committed = False
        _commit_partial_assistant(seq, retry['outcome'])
    children = []
    if data.get('subagent'):
        children.append((data['call'], data['subagent']))
    for call in data.get('remaining_calls', []):
        if call.get('_pending_subagent'):
            children.append((call, call['_pending_subagent']['subagent']))
    for call, meta in children:
        _finish_pending_child(
            seq, call, meta, store, data.get('conversation_id'), replace=data.get('subagent_resume'),
        )
    _persist_conversation(seq, store, data.get('conversation_id'))


def _finish_pending_child(seq: MessageSeq, call: dict, meta: dict,
                          store, conversation_id, error: str = CANCELLED_SUB_ERROR,
                          *, replace: tuple[int, int] | None = None) -> None:
    if replace is None and _has_tool_reply(seq, call['id']):
        return
    child = _restore_messages(meta.get('messages', []))
    if meta.get('model_retry'):
        outcome = meta['model_retry']['outcome']
        outcome.committed = False
        _commit_partial_assistant(child, outcome)
    _finish_subagent(
        seq, call, child, meta['id'], meta.get('task', ''),
        meta.get('tokens', 0), meta.get('events', []), error=error,
        billing=meta.get('billing'), result_start=meta.get('fork_base', 0),
        agent_type=meta.get('agent_type', SUBAGENT_TYPE_WORK), ui_group=meta.get('ui_group'),
        notes=meta.get('notes', []), conversation_store=store,
        conversation_id=conversation_id, namespaces=set(meta.get('namespaces', [])),
        resume_config=meta, replace=replace, conclusion_start=meta.get('conclusion_start'),
    )


def _close_queued_children(seq: MessageSeq, calls: list[dict], store, conversation_id) -> None:
    for call in calls:
        pending = call.get('_pending_subagent')
        if pending and pending.get('subagent'):
            _finish_pending_child(seq, call, pending['subagent'], store, conversation_id)


def cancel_pending(qid: str, conversation_store: ConversationStore | None = None) -> None:
    claimed = pending_store.claim(qid)
    if claimed is None:
        if pending_store.contains(qid):
            raise RuntimeError('挂起检查点正在恢复或保存，请稍后重试')
        return
    token, data = claimed
    try:
        _stop_pending_data(data, conversation_store)
        pending_store.commit(qid, token)
        _event('pending.cancelled', conversation_id=data.get('conversation_id'), pending_id=_identifier(qid))
    finally:
        pending_store.release(qid, token)


def _validate_resume_data(data: dict, *, child: bool = False) -> None:
    """在消费前检查整个检查点树；任何已启动的兄弟都不能因坏数据丢失。"""
    if not isinstance(data, dict):
        raise ValueError('挂起检查点必须为字典')
    for key in (('id', 'messages') if child else
                ('messages', 'role', 'model', 'effort', 'thinking', 'max_rounds')):
        if key not in data:
            raise ValueError(f'挂起检查点缺少 {key}')
    rounds = data.get('rounds', 0)
    if type(rounds) is not int or rounds < 0:
        raise ValueError('挂起检查点轮数无效')
    limit = data.get('max_rounds')
    if limit is not None and type(limit) is not int:
        raise ValueError('挂起检查点轮数上限无效')
    if child and (not isinstance(data['id'], str) or not data['id']):
        raise ValueError('挂起子代理 id 无效')
    if not child and (not isinstance(data['model'], str) or not data['model']):
        raise ValueError('挂起检查点模型无效')
    messages = data['messages']
    if not isinstance(messages, list) or not messages or any(
        not isinstance(m, dict) or not isinstance(m.get('role'), str) for m in messages
    ) or messages[0]['role'] != 'system':
        raise ValueError('挂起检查点消息结构无效')
    retry = data.get('model_retry')
    if retry is not None and (not isinstance(retry, dict)
                             or not isinstance(retry.get('outcome'), _RoundOutcome)
                             or not isinstance(retry.get('event'), dict)):
        raise ValueError('模型重试检查点结构无效')
    remaining = data.get('remaining_calls', [])
    if not isinstance(remaining, list):
        raise ValueError('挂起检查点 remaining_calls 必须为列表')
    calls = list(remaining)
    if data.get('call') is not None:
        calls.append(data['call'])
    elif not retry:
        raise ValueError('挂起检查点缺少待恢复调用')
    for call in calls:
        if (not isinstance(call, dict) or not call.get('id')
                or not isinstance(call.get('function'), dict)
                or not call['function'].get('name')):
            raise ValueError('挂起工具调用结构无效')
        if call.get('_pending_subagent') is not None:
            pending = call['_pending_subagent']
            if not isinstance(pending, dict) or not isinstance(call.get('_pending_event'), dict):
                raise ValueError('排队子代理检查点结构无效')
            _validate_resume_data(pending.get('subagent'), child=True)
    if data.get('subagent') is not None:
        _validate_resume_data(data['subagent'], child=True)

def _restore_reasoning_replay_cutoff(seq: MessageSeq, checkpoint: dict) -> None:
    if 'reasoning_replay_cutoff' in checkpoint:
        seq.reasoning_replay_cutoff = checkpoint['reasoning_replay_cutoff']
    elif checkpoint.get('reasoning_replay_disabled'):
        # 旧的中断子任务只保存了布尔值，原断点无法还原；屏蔽已有历史即可。
        seq.cut_reasoning_replay()


def _prepare_child_resume(data: dict, meta: dict, parent_prompt, store):
    """仅准备子上下文；不调用模型、不执行工具、不改写检查点。"""
    agent_type = meta.get('agent_type') or SUBAGENT_TYPE_WORK
    cwd = meta.get('cwd') or data.get('cwd') or None
    # 子工具能力裁剪会吞掉 model_config 错误；这里必须明确校验模型仍存在。
    model_config(meta.get('model') or data['model'])
    int(meta.get('fork_base') or 0)
    int(meta.get('tokens') or 0)
    dict(meta.get('billing') or {})
    list(meta.get('events') or [])
    list(meta.get('notes') or [])
    if agent_type == SUBAGENT_TYPE_FORK:
        prompt = make_fork_prompt(parent_prompt, cwd)
    else:
        # 仍经过准备/校验边界，使用已冻结子 Prompt 为基底，不重读工作目录文件。
        prompt = make_subagent_prompt(
            meta.get('prompt_snapshot') or parent_prompt, meta.get('task') or '', meta.get('system'), cwd,
            allow_pending=agent_type != SUBAGENT_TYPE_READ,
            agent_type=agent_type, model=meta.get('model') or data['model'],
        )
    prompt = meta.get('prompt_snapshot') or prompt
    seq = _restore_messages(meta['messages'])
    seq._prompt_snapshot = prompt
    seq._subagent_id = meta['id']
    if agent_type == SUBAGENT_TYPE_FORK:
        compaction.attach_validated(
            seq, store, data.get('conversation_id'),
            compaction.non_system(seq.to_list(include_tool_results=True)),
        )
    _restore_reasoning_replay_cutoff(seq, meta)
    seq._prompt_cache_key = meta.get('prompt_cache_key') or meta['id']
    state_namespaces(prompt)
    prompt.build_tools()
    return prompt, seq


def _prepare_pending_resume(data, reg, store, skill_catalog):
    _validate_resume_data(data)
    role_prompt = reg.get(data['role']) if data.get('role') else None
    if role_prompt is None:
        raise ValueError(f'挂起的问题关联的角色不存在（{data.get("role")!r}），无法恢复')
    prompt = prepare_prompt(data.get('prompt_snapshot') or role_prompt, data['model'], skill_catalog=skill_catalog)
    prompt.build_tools()
    prompt.build()  # 验证构建能力；真正恢复仍使用冻结的 system 原文。
    if data.get('cwd'):
        prompt.cwd = data['cwd']
    # 恢复沿用服务端检查点中的完整 system，不因 cwd 文件/skills/设置变化而漂移。
    seq = _restore_messages(data['messages'])
    seq._prompt_snapshot = prompt
    _restore_reasoning_replay_cutoff(seq, data)
    key = data.get('prompt_cache_key')
    if isinstance(key, str) and key.strip():
        seq._prompt_cache_key = key.strip()
    compaction.attach_validated(
        seq, store, data.get('conversation_id'),
        compaction.non_system(seq.to_list(include_tool_results=True)),
    )
    child = None
    if data.get('subagent'):
        child = _prepare_child_resume(data, data['subagent'], prompt, store)
    for call in data.get('remaining_calls', []):
        if call.get('_pending_subagent'):
            _prepare_child_resume(data, call['_pending_subagent']['subagent'], prompt, store)
    return prompt, seq, child


def resume_agent(
    qid: str,
    answer: str,
    reg,
    conversation_store: ConversationStore | None = None,
    skill_catalog: SkillCatalog | None = None,
    cancel_event: threading.Event | None = None,
) -> Generator[dict, None, None]:
    """恢复被挂起的对话：把用户回答写回历史，继续运行 Agent 循环。

    Args:
        reg: 角色注册表，用于按挂起时保存的 role key 重建 Prompt 实例。
        conversation_store: 会话数据库；挂起时若关联了会话，恢复结束
            （含中断）会把完整历史写回该会话。
        cancel_event: 协作取消信号（API 传入 ``RunManager`` 的 ``run.cancel``），
            与 ``run_agent`` 同义：贯通到子代理、工具边界与重试退避。
    """
    try:
        claimed = pending_store.claim(qid, lambda value: validate_pending_answer(value, answer))
    except ValueError as exc:
        yield {'type': 'error', 'content': str(exc)}
        return
    if claimed is None:
        yield {'type': 'error', 'content': '挂起的问题不存在或正在被处理，请稍后重试'}
        return
    token, data = claimed
    stopping = False
    try:
        target_retry = (data.get('subagent') or data).get('model_retry')
        stopping = bool((target_retry and answer == 'stop')
                        or (cancel_event is not None and cancel_event.is_set()))
        if stopping:
            _stop_pending_data(data, conversation_store)
        else:
            prompt, seq, prepared_child = _prepare_pending_resume(
                data, reg, conversation_store, skill_catalog,
            )
            if cancel_event is not None and cancel_event.is_set():
                _stop_pending_data(data, conversation_store)
                stopping = True
        # 严格执行边界：此后任何程序异常都不得重新开放旧 qid，避免重放工具。
        pending_store.commit(qid, token)
        _event('pending.cancelled' if stopping else 'pending.resumed',
               conversation_id=data.get('conversation_id'), pending_id=_identifier(qid))
        if target_retry:
            target = data.get('subagent') or data
            _event('model.retry.manual', conversation_id=data.get('conversation_id'), pending_id=_identifier(qid),
                   scope=SCOPE_SUBAGENT if data.get('subagent') else SCOPE_MAIN,
                   scope_id=target.get('id') if data.get('subagent') else None,
                   round=target.get('rounds'), model=_identifier(target.get('model')),
                   reason='stop' if stopping else ('skip_reasoning' if answer == 'retry_without_reasoning' else 'retry'))
    except Exception:
        _event('pending.resume_failed', level='ERROR', conversation_id=data.get('conversation_id'),
               pending_id=_identifier(qid))
        raise
    finally:
        # 准备/取消保存失败可重试；已经 commit 则为空操作。
        pending_store.release(qid, token)
    if stopping:
        if cancel_event is not None:
            cancel_event.set()
        yield {'type': 'tool_result', 'content': '已停止本轮任务，已保存中断前的进展。', 'ok': True}
        return
    session_cwd = data.get('cwd') or None

    if data.get('model_retry'):
        outcome = _resume_outcome(seq, data['model_retry'], answer)
        yield from run_agent(
            seq, prompt, data['model'], effort=data['effort'], thinking=data['thinking'],
            max_rounds=data['max_rounds'], role=data['role'],
            conversation_store=conversation_store, conversation_id=data.get('conversation_id'),
            start_rounds=data.get('rounds', 0),
            cwd=session_cwd, cancel_event=cancel_event, resume_outcome=outcome,
        )
        return

    # 子代理触发的挂起工具：先恢复子循环；子任务完成并写回主工具调用后，
    # 再执行主轮剩余调用并恢复主 Agent 循环。
    if data.get('subagent'):
        try:
            yield from _resume_subagent_pending(
                data, answer, seq, prompt, conversation_store,
                cancel_event=cancel_event, prepared=prepared_child,
            )
        except (RunCancelled, GeneratorExit) as exc:
            _close_queued_children(
                seq, data.get('remaining_calls', []), conversation_store, data.get('conversation_id'),
            )
            if isinstance(exc, GeneratorExit):
                raise
            return
        finally:
            _persist_conversation(seq, conversation_store, data.get('conversation_id'))
        return

    # 用户回答作为该次工具调用的结果写回历史；确认类工具会在此执行
    # resume_execute，普通提问则把回答原样作为 tool 结果。
    # fold_context 所需折叠线已在消费检查点之前完成挂载。
    for ev in _apply_pending_answer(
        seq, prompt, data['call'], answer, session_cwd,
        conversation_store=conversation_store,
        conversation_id=data.get('conversation_id'), cancel_event=cancel_event,
    ):
        yield ev
    try:
        # 继续执行同一轮中剩余未执行的调用（若模型一次性请求了多个工具），
        # 与 run_agent 同一套分段执行（相邻只读调用并发）
        remaining = data.get('remaining_calls', [])
        stopped = yield from _execute_calls(
            seq, prompt, remaining,
            conversation_id=data.get('conversation_id'),
            conversation_store=conversation_store,
            cwd=session_cwd,
            model=data['model'],
            effort=data['effort'],
            thinking=data['thinking'],
            max_rounds=data['max_rounds'],
            cancel_event=cancel_event,
        )
        if stopped is not None:
            i, ret = stopped
            _save_pending(
                seq, ret.get('call') or remaining[i], ret.get('remaining_calls', remaining[i + 1:]),
                role=data['role'], model=data['model'], effort=data['effort'],
                thinking=data['thinking'], max_rounds=data['max_rounds'],
                qid=ret['id'],
                conversation_id=data.get('conversation_id'),
                rounds=data.get('rounds', 0),
                cwd=session_cwd,
                subagent=ret.get('subagent'),
                conversation_store=conversation_store,
            )
            return
        # 继续 Agent 主循环（模型会看到工具结果，继续生成后续内容）
        yield from run_agent(
            seq,
            prompt,
            data['model'],
            effort=data['effort'],
            thinking=data['thinking'],
            max_rounds=data['max_rounds'],
            role=data['role'],
            conversation_store=conversation_store,
            conversation_id=data.get('conversation_id'),
            start_rounds=data.get('rounds', 0),
            cwd=session_cwd,
            cancel_event=cancel_event,
        )
    except RunCancelled:
        # 取消在恢复路径同样是终止信号，不降级成失败继续跑
        return
    finally:
        # 恢复结束（含中断）也把最新历史写回会话数据库
        _persist_conversation(seq, conversation_store, data.get('conversation_id'))


def _save_tool_output(text, tool, name, call_id, cwd, fields, cancel_event):
    if not isinstance(text, str) or getattr(tool, 'spill_exempt', False) or len(text) <= resolve_threshold(tool):
        return text
    # Spilling is a separate write in the owner process, never kill it mid-write.
    with _observe(bind, **fields, phase='spill'), _observe(watch_tool, cancel_event):
        return spill_if_oversized(text, tool=tool, tool_name=name, call_id=call_id, cwd=cwd)


def _apply_pending_answer(
    seq: MessageSeq,
    prompt: ScenarioPrompt,
    call: dict,
    answer: str,
    cwd: str | None,
    decision_note: str | None = None,
    decision_ok: bool = True,
    conversation_store: ConversationStore | None = None,
    conversation_id: str | None = None,
    cancel_event: Any = None,
) -> list[dict]:
    """把挂起工具的用户回答写回 seq，并返回待下发的 tool_result 段。

    conversation_store / conversation_id：主对话传入，作为 ``__state_store__`` /
    ``__conversation_id__`` 注入 ``resume_execute``（需要读写会话状态的确认类工具，
    如 fold_context）；子代理不传。``__message_seq__`` 始终是本次写回的 seq。

    decision_note / decision_ok 仅用于展示与审计：作为第一条 tool_result 事件下发，
    并保存到独立的 tool_results 中，不混入工具结果正文或落盘文件。
    """
    from .tool_policy import is_disabled, blocked_result
    fields = _tool_fields(seq, call, conversation_id)
    fields['kind'] = 'resume'
    if is_disabled(conversation_store, conversation_id, call['function']['name']):
        _event('tool.rejected', **fields, reason='disabled')
        return [blocked_result(seq, call)]
    tool = prompt.get_tool_by_name(call['function']['name']) if prompt else None
    if tool is None or not getattr(tool, 'web_interactive', False):
        seq.tool(answer, call['id'])
        _event('tool.completed', **fields, reason='answer_only')
        return []

    try:
        t_args = json.loads(call['function'].get('arguments') or '{}')
    except Exception:
        t_args = {}
    events: list[dict] = []

    def consumer(msg: str, ok: bool = True) -> None:
        events.append({'msg': msg, 'ok': ok})

    started = time.monotonic()
    _event('tool.started', **fields)
    denied = getattr(tool, 'confirm_interactive', False) and isinstance(answer, str) and answer.strip() != '允许'
    try:
        with _observe(bind, **fields), _observe(watch_tool, cancel_event):
            ref = tool.resume_execute(
                answer, result_consumer=consumer, __cwd__=cwd,
                __message_seq__=seq,
                __state_store__=conversation_store,
                __conversation_id__=conversation_id,
                __subagent_id__=getattr(seq, '_subagent_id', None),
                **t_args,
            )
    except RunCancelled:
        _event('tool.cancelled', **fields, elapsed_ms=_elapsed_ms(started))
        raise
    except NotImplementedError:
        ref = answer
    except Exception as e:
        ref = f'恢复执行工具 {call["function"]["name"]} 发生异常： {str(e)}'
        events.append({'msg': f'恢复执行工具 {call["function"]["name"]} 发生异常：{e}', 'ok': False})
    failed = (isinstance(ref, dict) and ref.get('ok') is False) or any(not ev['ok'] for ev in events)
    if isinstance(ref, dict):
        ref = json.dumps(ref, ensure_ascii=False)
    # 超大结果落盘 + 重定向（写入历史与前端 raw_json 均为重定向后的版本）
    raw_result = _save_tool_output(str(ref), tool, call['function']['name'], call['id'],
                                   cwd, fields, cancel_event)
    # 普通提问默认没有 result_consumer 提示，也必须产出稳定的 tool_result，
    # 让实时工具卡立即拿到 tool_call_id 与原始结果；不能只依赖流结束后的历史回放补齐。
    if not events:
        events.append({'msg': '已提交回答', 'ok': True})
    if decision_note:
        events.insert(0, {'msg': decision_note, 'ok': decision_ok})
    seq.tool(
        raw_result,
        call['id'],
        tool_results=[
            {'content': ev['msg'], 'ok': ev['ok']} for ev in events
        ],
    )
    if denied:
        _event('tool.rejected', **fields, reason='denied', elapsed_ms=_elapsed_ms(started))
    else:
        _event('tool.failed' if failed else 'tool.completed', **fields,
               level='WARNING' if failed else 'INFO', elapsed_ms=_elapsed_ms(started))
    return [
        {
            'type': 'tool_result',
            'content': ev['msg'],
            'ok': ev['ok'],
            'tool_call_id': call['id'],
            'raw_json': raw_result,
        }
        for ev in events
    ]


def resume_interrupted_subagent(
    conv, store, reg, skill_catalog, resume_id, meta, max_rounds, cancel_event,
):
    """Run only this child from committed history, never the old approval or tool batch."""
    from .tool_policy import is_disabled

    cid, role = conv['id'], conv['role']
    sid, call_id, model = meta['id'], meta['parent_call_id'], meta['model']
    records = [
        (index, record) for index, record, tool_id in interrupted_subagent_records(conv['messages'])
        if (record['id'], record['resume_id'], tool_id) == (sid, resume_id, call_id)
    ]
    if len(records) != 1:
        raise ValueError('子代理的中断记录已不在当前会话中')
    role_prompt = reg.get(role)
    if conv.get('read_only') or role_prompt is None or is_disabled(store, cid, 'subagent'):
        raise ValueError('当前会话不能运行子代理')
    parent_prompt = prepare_prompt(role_prompt, model, skill_catalog=skill_catalog)
    if not getattr(parent_prompt.get_tool_by_name('subagent'), 'streaming', False):
        raise ValueError('当前角色不能运行子代理')
    parent_prompt.cwd = conv.get('cwd') or parent_prompt.cwd
    parent_seq = _restore_messages([{'role': 'system', 'content': parent_prompt.build()}, *conv['messages']])
    index, record = records[0]
    rounds = meta['rounds']
    meta = {**meta, 'events': record['events']}
    limit = _subagent_max_rounds(max_rounds)
    data = {
        'conversation_id': cid, 'role': role, 'cwd': conv.get('cwd'),
        'model': model, 'effort': meta['effort'], 'thinking': meta['thinking'],
        'max_rounds': rounds + limit if limit is not None else None,
        'subagent': meta, 'subagent_resume': (index + 1, index + 2),
        'call': {'id': call_id, 'function': {'name': 'subagent'}},
    }
    sub_prompt, sub_seq = _prepare_child_resume(data, meta, parent_prompt, store)
    sub_seq.repair_unanswered_tool_calls(
        '（此调用在任务中断时未得到结果，不会自动重放；它的外部效果未知。）',
    )
    sub_seq.user(SUBAGENT_RESUME_MARK + '\n根据已有进展继续原任务，不要重复已完成的操作。'
                 '未取得结果的调用可能已产生外部效果，先核验，不能假定成功或未执行。')
    meta['conclusion_start'] = len(sub_seq.to_list())
    if cancel_event.is_set():
        return
    # Every interruption gets a new token. Atomically claim this generation only after
    # all preparation succeeded; no consumed checkpoint can start the child again.
    if not store.delete_state(cid, SUBAGENT_RESUME_NAMESPACE, resume_id):
        raise ValueError('子代理的中断检查点已被处理')
    parent_seq._prompt_snapshot = parent_prompt
    try:
        yield from _resume_subagent_pending(
            data, None, parent_seq, parent_prompt, store, cancel_event,
            prepared=(sub_prompt, sub_seq),
        )
    finally:
        _persist_conversation(parent_seq, store, cid)


def _resume_subagent_pending(
    data: dict,
    answer: str | None,
    parent_seq: MessageSeq,
    parent_prompt: ScenarioPrompt,
    conversation_store: ConversationStore | None,
    cancel_event: threading.Event | None = None,
    prepared: tuple | None = None,
) -> Generator[dict, None, None]:
    """继续子循环：处理新回答，或从已保存进展开始一次手动继续。

    子任务的累计费用（``billing``）随挂起状态一起保存：跨越任意多次
    「提问 → 回答」后，子代理卡片上的金额仍是同一个任务的连续累计，
    而不是每次恢复从零开始。

    恢复段的整个「子阶段」（写回回答 → 子轮剩余工具 → 子模型循环）都受同一组
    中断守护：``RunCancelled`` 与 ``GeneratorExit`` 都会保存子进展、闭合父工具
    调用后原样上抛——既不让父 assistant 的 tool_calls 悬空，也不恢复父请求。

    按挂起时保存的 ``agent_type`` 重建子 Prompt：fork 用最新的主 Prompt 原样转发
    system / tools，并重新挂载主会话折叠线（fork 继承来的前缀必须与主代理同样渲染）；
    缺字段的旧挂起状态按 work 处理（与改造前行为一致）。
    """
    meta = data['subagent']
    sub_id = meta['id']
    ui_group = meta.get('ui_group') or {}
    task = meta.get('task') or ''
    agent_type = meta.get('agent_type') or SUBAGENT_TYPE_WORK
    sub_cwd = meta.get('cwd') or data.get('cwd') or None
    sub_model = meta.get('model') or data['model']
    sub_effort = meta.get('effort') or data['effort']
    sub_thinking = meta['thinking'] if 'thinking' in meta else data['thinking']
    fork_base = int(meta.get('fork_base') or 0)
    notes = list(meta.get('notes') or [])
    conversation_id = data.get('conversation_id')
    tool_store = scoped_state_store(conversation_store, sub_id)
    billing = {**new_billing(sub_model), **(meta.get('billing') or {})}
    sub_prompt, sub_seq = prepared or _prepare_child_resume(
        data, meta, parent_prompt, conversation_store,
    )
    child_cache_key = meta.get('prompt_cache_key') or sub_id
    billing['effort'] = sub_effort
    child_control = register_child(
        sub_id, sub_model, sub_effort, sub_thinking, cancel_event, resume=True,
    )
    child_cancel = child_control if child_control is not None else cancel_event
    _event('subagent.resumed', conversation_id=conversation_id, scope=SCOPE_SUBAGENT, scope_id=sub_id,
           model=_identifier(sub_model), tool_call_id=_identifier(data['call'].get('id')),
           reason='interrupted' if answer is None else 'pending')

    sub_events = list(meta.get('events') or [])
    tokens = int(meta.get('tokens') or 0)
    stats = {'tokens': tokens, 'error': None}
    finish_kwargs = {
        'billing': billing,
        'result_start': fork_base,
        'agent_type': agent_type,
        'ui_group': ui_group,
        'notes': notes,
        'conversation_store': conversation_store,
        'conversation_id': conversation_id,
        'namespaces': set(meta.get('namespaces', [])) | state_namespaces(sub_prompt),
        'resume_config': {**meta, 'model': sub_model, 'effort': sub_effort,
                          'thinking': sub_thinking, 'cwd': sub_cwd, 'control': child_control},
        'replace': data.get('subagent_resume'),
        'conclusion_start': meta.get('conclusion_start'),
    }

    def close_child(error: str) -> None:
        """中断收尾：保存子进展并闭合父工具调用（只写历史，不产出事件）。"""
        if pending and pending.get('model_retry'):
            _commit_partial_assistant(sub_seq, pending['model_retry']['outcome'])
        _finish_subagent(
            parent_seq, data['call'], sub_seq, sub_id, task, stats['tokens'],
            sub_events, error=error, **finish_kwargs,
        )

    def save_child_pending(pending: dict, remaining_calls: list[dict]) -> None:
        if child_control is not None:
            child_control.boundary(sub_seq, pending.get('rounds', meta.get('rounds', 0)),
                                   (pending.get('model_retry') or {}).get('outcome'), state='pending')
        child_meta = {
            **meta,
            'model': child_control.model if child_control is not None else sub_model,
            'effort': child_control.effort if child_control is not None else sub_effort,
            'thinking': child_control.thinking if child_control is not None else sub_thinking,
            'messages': sub_seq.to_list(include_tool_results=True),
            'prompt_snapshot': sub_prompt,
            'call': pending.get('call'),
            'remaining_calls': remaining_calls,
            'rounds': pending.get('rounds', meta.get('rounds', 0)),
            'tokens': tokens,
            'events': sub_events,
            'billing': billing,
            'prompt_cache_key': getattr(sub_seq, '_prompt_cache_key', child_cache_key),
            'reasoning_replay_cutoff': sub_seq.reasoning_replay_cutoff,
            'model_retry': pending.get('model_retry'),
            'namespaces': sorted(finish_kwargs['namespaces']),
        }
        _save_pending(
            parent_seq,
            data['call'],
            data.get('remaining_calls', []),
            role=data['role'],
            model=data['model'],
            effort=data['effort'],
            thinking=data['thinking'],
            max_rounds=data['max_rounds'],
            qid=pending['id'],
            conversation_id=data.get('conversation_id'),
            rounds=data.get('rounds', 0),
            cwd=data.get('cwd'),
            subagent=child_meta,
            subagent_resume=data.get('subagent_resume'),
            conversation_store=conversation_store,
        )

    # 子阶段整体受中断守护：写回用户回答、子轮剩余工具、子模型循环三段里
    # 任意一处被取消或被关闭，都要保存子进展并闭合父工具调用。
    pending = None
    try:
        retry_outcome = None
        if answer is None:
            yield {
                'type': 'subagent', 'state': 'start', 'id': sub_id, 'resumed': True,
                **ui_group,
                'task': task, 'agent_type': agent_type, 'model': sub_model, 'effort': sub_effort,
                'cost': billing['cost'], 'cost_complete': billing['cost_complete'],
                'unknown_cost_attempts': billing['unknown_cost_attempts'],
            }
        elif meta.get('model_retry'):
            retry_outcome = _resume_outcome(sub_seq, meta['model_retry'], answer)
        else:
            for item in _apply_pending_answer(
                sub_seq, sub_prompt, meta['call'], answer, sub_cwd,
                conversation_store=tool_store, conversation_id=conversation_id, cancel_event=child_cancel,
            ):
                _collect_subagent_event(sub_events, item)
                yield {'type': 'subagent', 'id': sub_id, 'sub': item}

        # 先完成子代理同一轮中排在挂起调用之后的其他工具。
        # 与子代理 run_agent 内的工具执行口径一致：会话 ID + 隔离状态视图；
        # 同样分段执行（相邻只读调用并发）。每段的事件包成 subagent 段、异常按段
        # 收敛为子代理错误——与原先逐个调用包装的语义一致。
        child_remaining = meta.get('remaining_calls', [])
        stopped = yield from _execute_calls(
            sub_seq, sub_prompt, child_remaining,
            conversation_id=conversation_id,
            conversation_store=tool_store,
            cwd=sub_cwd,
            model=sub_model,
            effort=sub_effort,
            thinking=sub_thinking,
            max_rounds=_subagent_max_rounds(data.get('max_rounds')),
            cancel_event=child_cancel,
            wrap=lambda gen: _forward_subagent_events(
                gen, sub_id, sub_events, stats, child_control=child_control,
            ),
        )
        tokens = stats['tokens']
        if stopped is not None:
            i, pending = stopped
            pending = {
                **pending,
                'call': pending.get('call') or child_remaining[i],
                'remaining_calls': child_remaining[i + 1:],
                'rounds': pending.get('rounds', meta.get('rounds', 0)),
            }
            save_child_pending(pending, child_remaining[i + 1:])
            return

        # 继续子代理模型循环；它可以再次调用挂起式工具。
        pending = yield from _forward_subagent_events(
            run_agent(
                sub_seq,
                sub_prompt,
                sub_model,
                effort=sub_effort,
                thinking=sub_thinking,
                max_rounds=_subagent_max_rounds(data.get('max_rounds')),
                start_rounds=meta.get('rounds', 0),
                resume_outcome=retry_outcome,
                cwd=sub_cwd,
                defer_pending=True,
                prompt_cache_key=meta.get('prompt_cache_key') or sub_id,
                conversation_store=conversation_store,
                conversation_id=conversation_id,
                # 子代理有独立上下文：只记账，不把子消息写进父会话
                persist_messages=False,
                usage_scope=SCOPE_SUBAGENT,
                usage_scope_id=sub_id,
                billing=billing,
                cancel_event=child_cancel,
                cancel_root=False,
                child_control=child_control,
            ),
            sub_id,
            sub_events,
            stats,
            child_control=child_control,
        )
        if pending and pending.get('pending'):
            tokens = stats['tokens']
            save_child_pending(pending, pending.get('remaining_calls', []))
            return
    except ChildStopped:
        stats['error'] = CHILD_STOP_ERROR
    except RunCancelled:
        # 取消：保存子代理已完成的进展并闭合父调用，但**不继续**父循环
        close_child(_sub_cancel_error(cancel_event))
        raise
    except GeneratorExit:
        # 上层 gen.close()：同样保存进展、闭合父调用，但只写历史不 yield，
        # 更不会恢复父模型请求（恢复段到此为止）。
        close_child(CLOSED_SUB_ERROR)
        raise
    tokens = stats['tokens']
    result, aborted = _finish_subagent(
        parent_seq,
        data['call'],
        sub_seq,
        sub_id,
        task,
        tokens,
        sub_events,
        error=stats['error'],
        **finish_kwargs,
    )
    yield _subagent_done_event(sub_id, result, tokens, aborted, billing, agent_type, ui_group)
    if data.get('subagent_resume'):
        return  # 用户只继续了这个子代理，不运行旧主代理或同批工具。

    # 子代理已作为主工具调用完成：继续主轮剩余工具（分段执行），再恢复主模型循环。
    parent_remaining = data.get('remaining_calls', [])
    stopped = yield from _execute_calls(
        parent_seq, parent_prompt, parent_remaining,
        conversation_id=data.get('conversation_id'),
        conversation_store=conversation_store,
        cwd=data.get('cwd'),
        model=data['model'],
        effort=data['effort'],
        thinking=data['thinking'],
        max_rounds=data['max_rounds'],
        cancel_event=cancel_event,
    )
    if stopped is not None:
        i, ret = stopped
        _save_pending(
            parent_seq,
            ret.get('call') or parent_remaining[i],
            ret.get('remaining_calls', parent_remaining[i + 1:]),
            role=data['role'],
            model=data['model'],
            effort=data['effort'],
            thinking=data['thinking'],
            max_rounds=data['max_rounds'],
            qid=ret['id'],
            conversation_id=data.get('conversation_id'),
            rounds=data.get('rounds', 0),
            cwd=data.get('cwd'),
            subagent=ret.get('subagent'),
            conversation_store=conversation_store,
        )
        return

    yield from run_agent(
        parent_seq,
        parent_prompt,
        data['model'],
        effort=data['effort'],
        thinking=data['thinking'],
        max_rounds=data['max_rounds'],
        role=data['role'],
        conversation_store=conversation_store,
        conversation_id=data.get('conversation_id'),
        start_rounds=data.get('rounds', 0),
        cwd=data.get('cwd'),
        cancel_event=cancel_event,
    )


def _save_pending(
    seq: MessageSeq,
    call: dict | None,
    remaining_calls: list[dict],
    role: str | None,
    model: str,
    effort: str,
    thinking: bool,
    max_rounds: int | None,
    qid: str | None = None,
    conversation_id: str | None = None,
    rounds: int = 0,
    cwd: str | None = None,
    subagent: dict | None = None,
    model_retry_checkpoint: dict | None = None,
    conversation_store: ConversationStore | None = None,
    subagent_resume: tuple[int, int] | None = None,
) -> str:
    """保存挂起状态并返回 question_id。

    调用方传入 qid 时复用（保证与已产出的 question/confirm 流段 id 一致），

    否则自行生成（与旧行为一致）。

    rounds：挂起时已完成的轮数。

    cwd：会话工作目录，恢复后继续生效。

    subagent：子代理挂起上下文。存在时，messages/call/remaining_calls 表示
    主循环状态，subagent 内另存子循环消息、待恢复调用与展示事件。
    subagent_resume 是手动继续时原卡片及工具结果的位置，回答后也不重启父循环。
    """
    qid = qid or uuid.uuid4().hex
    checkpoint = {
        'messages': seq.to_list(include_tool_results=True),
        'prompt_snapshot': getattr(seq, '_prompt_snapshot', None),
        'call': call,
        'remaining_calls': remaining_calls,
        'role': role,
        'model': model,
        'effort': effort,
        'thinking': thinking,
        'max_rounds': max_rounds,
        'conversation_id': conversation_id,
        'rounds': rounds,
        'cwd': cwd,
        'prompt_cache_key': getattr(seq, '_prompt_cache_key', None),
        'reasoning_replay_cutoff': seq.reasoning_replay_cutoff,
        'subagent': subagent,
        'subagent_resume': subagent_resume,
        'model_retry': model_retry_checkpoint,
        '_store': conversation_store,
    }
    fields = dict(conversation_id=conversation_id, round=rounds, pending_id=_identifier(qid),
                  scope=SCOPE_SUBAGENT if subagent else SCOPE_MAIN, scope_id=(subagent or {}).get('id'),
                  tool_call_id=_identifier((call or {}).get('id')),
                  kind='model_retry' if model_retry_checkpoint or (subagent or {}).get('model_retry') else 'tool')
    try:
        pending_store.put(qid, checkpoint)
    except Exception:
        _event('pending.save_failed', level='ERROR', **fields)
        raise
    _event('pending.saved', **fields)
    return qid


def _persist_conversation(
    seq: MessageSeq,
    store: ConversationStore | None,
    conversation_id: str | None,
    enabled: bool = True,
    *,
    appended: MessageSeq | None = None,
) -> bool:
    """把完整消息历史写回会话数据库（不含 system 消息）。

    ``enabled=False``（子代理）时只跳过消息写回：子循环有自己的上下文，
    写回会直接覆盖父会话的消息历史。计费仍照常记账（作用域隔离）。
    ``appended`` 是尚未加入 seq 的用户消息；只有存储确认写入才返回 True。
    """
    if not enabled or store is None or not conversation_id:
        return False
    started = time.monotonic()
    try:
        messages = [m for m in seq.to_list(include_tool_results=True) if m['role'] != 'system']
        if appended is not None:
            messages.extend(appended.to_list(include_tool_results=True))
        saved = store.save_messages(conversation_id, messages) is not None
    except Exception:
        _event('conversation.persist_failed', level='ERROR', conversation_id=conversation_id,
               elapsed_ms=_elapsed_ms(started))
        raise
    _event('conversation.persisted' if saved else 'conversation.persist_failed',
           level='DEBUG' if saved else 'WARNING', conversation_id=conversation_id,
           count=len(messages), elapsed_ms=_elapsed_ms(started))
    return saved


def _latest_user_message(seq: MessageSeq) -> str:
    """取历史中最近一条用户消息（供审批模型判断「是否是用户要求的」）。

    用户消息尾部冻结了本轮时间注记（见 `_freeze_round_time`），需要剥离后再送审。
    跳过引擎注入的分叉/继续指令；它们不是用户对具体操作的授权。
    """
    for message in reversed(seq.to_list()):
        if message.get('role') != 'user':
            continue
        content = str(message.get('content') or '')
        if is_fork_directive(content) or content.startswith(SUBAGENT_RESUME_MARK + '\n'):
            continue
        if not message.get('user_meta') and ROUND_TIME_MARKER in content:
            content = content.split(ROUND_TIME_MARKER)[0]  # 仅兼容旧历史的尾注
        content = content.strip()
        if content:
            return content
    return ''


def _resolve_permission_decision(
    seq: MessageSeq,
    tool,
    tool_name: str,
    question: str,
    t_args: dict,
    seg: dict,
    cwd: str | None,
    call_id: str,
) -> Generator[dict, None, dict | None]:
    """按全局权限策略决定是否替用户给出授权结论。

    Returns:
        None —— 需要人工确认（模式为「每次询问」，或自动审批失败降级）；
        dict —— 已得出结论：{'mode', 'decision': 'allow'|'deny',
                'reason', 'note', 'model'?}，调用方据此就地执行工具。

    过程中会产出 `tool_result` 提示段（审批中 / 审批失败），让前端在等待
    审批模型时有反馈；这些提示只在实时流中展示，不写入历史。
    """
    policy = current_permission()
    mode = policy.get('mode')

    if mode == MODE_ALLOW_ALL:
        return {
            'mode': MODE_ALLOW_ALL,
            'decision': 'allow',
            'reason': '权限模式为「完全放行」，全部授权请求自动允许',
            'note': '⚠ 权限模式「完全放行」：已自动允许本次操作（未经人工确认）',
        }

    if mode != MODE_AUTO:
        return None  # 每次询问：保持原有挂起逻辑

    approval_model = (policy.get('approval_model') or '').strip()
    yield {
        'type': 'tool_result',
        'content': f'🛡 权限审批模型（{approval_model or "未配置"}）审核中…',
        'ok': True,
        'tool_call_id': call_id,
    }
    try:
        verdict = review_permission(
            approval_model,
            tool_name=tool_name,
            display_name=getattr(tool, 'display_name', tool_name),
            question=question,
            arguments=t_args,
            danger=bool(seg.get('danger')),
            danger_reason=str(seg.get('danger_reason') or ''),
            cwd=cwd,
            recent_user_message=_latest_user_message(seq),
        )
    except ApprovalError as exc:
        _event('tool.approval.fallback', level='WARNING', tool_call_id=_identifier(call_id), reason='approval_failed')
        # 安全优先：审批链路任何失败都退回人工确认，绝不静默放行。
        yield {
            'type': 'tool_result',
            'content': f'🛡 权限自动审批失败（{exc}），已回退为人工确认',
            'ok': False,
            'tool_call_id': call_id,
        }
        return None
    except Exception as exc:  # 兜底：审批服务的意外异常同样不得中断对话
        _event('tool.approval.fallback', level='WARNING', tool_call_id=_identifier(call_id), reason='internal_error')
        yield {
            'type': 'tool_result',
            'content': f'🛡 权限自动审批异常（{type(exc).__name__}: {exc}），已回退为人工确认',
            'ok': False,
            'tool_call_id': call_id,
        }
        return None

    allowed = verdict['decision'] == 'allow'
    reason = verdict.get('reason') or ('已批准' if allowed else '已拒绝')
    if not allowed:
        _event('tool.approval.fallback', tool_call_id=_identifier(call_id), reason='review_denied')
        # 审批模型的「拒绝」只是建议：不直接拒绝，而是转人工确认，由用户最终决定。
        # 建议随 confirm 段下发（seg['review']），前端在确认卡上展示理由。
        seg['review'] = {'model': approval_model, 'decision': 'deny', 'reason': reason}
        yield {
            'type': 'tool_result',
            'content': f'🛡 审批模型（{approval_model}）建议拒绝：{reason}，请你决定是否允许',
            'ok': False,
            'tool_call_id': call_id,
        }
        return None
    return {
        'mode': MODE_AUTO,
        'model': approval_model,
        'decision': verdict['decision'],
        'reason': reason,
        'note': (
            f'🛡 审批模型（{approval_model}）{"已批准" if allowed else "已拒绝"}：{reason}'
        ),
    }


# ── 同轮工具调用：分段执行（并行组 / 屏障） ────────────────────────────
#
# 模型一次返回多个 tool_calls 时，按调用顺序切成若干段：
#   - 相邻的「可并发调用」组成并行组：parallel_safe 工具 + 允许并行的子代理；
#   - 其余调用是屏障，按原顺序串行——保持「前一个调用的结果先于后一个调用」。
# 并行组内每个调用在独立线程里驱动**原有**生成器（_execute_one_tool /
# _execute_subagent_stream 不改写），写入该调用私有的暂存 seq；事件经队列由
# 父生成器实时转发；全部结束后按调用顺序把暂存消息并入主 seq——历史与 Prompt
# Cache 前缀与串行执行逐字节一致。父生成器始终是唯一向外 yield 的地方，
# RunManager「单一驱动者」的假设不变。

PARALLEL_TOOLS_ENV = 'NYALIV3_PARALLEL_TOOLS'
DEFAULT_PARALLEL_TOOLS = 8
MAX_PARALLEL_TOOLS = 32
_PARALLEL_POLL_SECONDS = 0.2         # 父循环等待队列的切片
_CANCEL_WAIT_SLICE = 0.2             # 级联取消信号 wait() 的轮询切片
_PARALLEL_JOIN_WARN_SECONDS = 30.0   # 收尾等待子线程超过该时长时告警一次

_PARALLEL_TOOL = 'tool'
_PARALLEL_SUBAGENT = 'subagent'

# 子线程投递给父线程的记录类型：(调用下标, 类型, 负载)
_REC_EVENT = 'event'
_REC_DONE = 'done'
_REC_FAIL = 'fail'

# 并行组主动停止时写回子代理的中止原因（与「用户取消」区分）
SIBLING_FAILED_SUB_ERROR = '同组并行调用发生内部异常，子代理在完成任务前被中止'
# 并发调用没有写回任何结果时补给它的工具结果（保证父 assistant 的 tool_calls 不悬空）
PARALLEL_CRASHED_RESULT = '（工具调用在并行执行中发生内部异常，没有返回结果；请勿依赖此调用）'
PARALLEL_PENDING_RESULT = '（该工具需要等待用户回答，不支持在并行组中执行，已跳过；如仍需要请单独调用）'


def _parallel_limit() -> int:
    """并行组内最大并发数（``NYALIV3_PARALLEL_TOOLS``）。<=1 表示关闭并行、全部串行。"""
    raw = (os.environ.get(PARALLEL_TOOLS_ENV) or '').strip()
    if not raw:
        return DEFAULT_PARALLEL_TOOLS
    try:
        value = int(raw)
    except ValueError:
        _event('tool.parallel.fallback', level='WARNING', reason='invalid_limit')
        return DEFAULT_PARALLEL_TOOLS
    return max(0, min(value, MAX_PARALLEL_TOOLS))


class _ScopedCancel:
    """并行组的级联取消信号：父信号置位或本组主动停止，任一成立即视为取消。

    与 ``threading.Event`` 鸭子类型兼容（``is_set`` / ``wait``），直接作为
    ``cancel_event`` 传进子代理循环、模型流与重试退避；嵌套并行组（read 子代理
    内部的只读调用）层层级联。``reason`` 说明本组为何主动停止（如连接关闭），
    子代理据此写回准确的中止原因；本组未主动停止时沿用父信号的 reason——父是
    真实 Run 取消信号时为 None，即按「用户取消」处理。
    """

    def __init__(self, parent: Any = None) -> None:
        self._parent = parent
        self._own = threading.Event()
        self._reason: str | None = None

    @property
    def reason(self) -> str | None:
        if self._own.is_set() and self._reason:
            return self._reason
        return getattr(self._parent, 'reason', None)

    def set(self, reason: str | None = None) -> None:
        """主动停止本组（只由父线程调用；首个 reason 生效）。"""
        if reason and not self._own.is_set():
            self._reason = reason
        self._own.set()

    def is_set(self) -> bool:
        if self._own.is_set():
            return True
        return bool(self._parent is not None and self._parent.is_set())

    def wait(self, timeout: float | None = None) -> bool:
        if self._parent is None:
            return self._own.wait(timeout)
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        while not self.is_set():
            step = _CANCEL_WAIT_SLICE
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                step = min(step, remaining)
            self._own.wait(step)
        return True


def _sub_cancel_error(cancel_event: Any) -> str:
    """子代理因取消信号中止时写回的原因：并行组主动停止时带具体原因，否则视为用户取消。"""
    return getattr(cancel_event, 'reason', None) or CANCELLED_SUB_ERROR


def _parallel_kind(prompt: ScenarioPrompt, call: dict) -> str | None:
    """该调用能否进入并行组：'tool' / 'subagent'；None 表示屏障（串行执行）。

    - 交互 / 挂起式工具本身永远串行；子代理挂起由并行组收敛为串行问题队列；
    - 子代理显式 parallel 布尔值优先；省略时仅 type=read 可并发，work / fork 串行；
      非法 parallel 不进入并行组，交由执行路径校验并写回失败结果；
    - 其余工具看 ``parallel_safe`` 白名单（read_only 不等于可并发，如 todo）。
    """
    if call.get('_pending_subagent'):
        return None
    fn = call.get('function') or {}
    tool = prompt.get_tool_by_name(fn.get('name') or '')
    if tool is None:
        return None
    if getattr(tool, 'interactive', False) or getattr(tool, 'web_interactive', False):
        return None
    if getattr(tool, 'streaming', False):
        try:
            args = json.loads(fn.get('arguments') or '{}')
        except Exception:
            return None
        if not isinstance(args, dict):
            return None
        if 'parallel' in args:
            return _PARALLEL_SUBAGENT if args['parallel'] is True else None
        raw = args.get('type')
        if isinstance(raw, str) and raw.strip().lower() == SUBAGENT_TYPE_READ:
            return _PARALLEL_SUBAGENT
        return None
    return _PARALLEL_TOOL if getattr(tool, 'parallel_safe', False) else None


def _partition_calls(
    prompt: ScenarioPrompt, calls: list[dict], limit: int,
) -> list[tuple[list[int], list[str] | None]]:
    """按调用顺序切段：``[(下标列表, 并行类型列表 | None)]``。

    类型列表为 None 的段是单个屏障调用；否则是 >=2 个相邻可并发调用。
    ``limit <= 1`` 时全部为屏障（并行关闭）。
    """
    segments: list[tuple[list[int], list[str] | None]] = []
    run_idx: list[int] = []
    run_kinds: list[str] = []

    def flush() -> None:
        if len(run_idx) >= 2:
            segments.append((list(run_idx), list(run_kinds)))
        else:
            segments.extend(([i], None) for i in run_idx)
        run_idx.clear()
        run_kinds.clear()

    for i, call in enumerate(calls):
        kind = _parallel_kind(prompt, call) if limit > 1 else None
        if kind is None:
            flush()
            segments.append(([i], None))
        else:
            run_idx.append(i)
            run_kinds.append(kind)
    flush()
    return segments


def _execute_calls(
    seq: MessageSeq,
    prompt: ScenarioPrompt,
    calls: list[dict],
    *,
    cancel_event: Any = None,
    wrap: Callable[[Generator], Generator] | None = None,
    **tool_kwargs: Any,
) -> Generator[dict, None, tuple[int, dict] | None]:
    """执行同一轮的工具调用（分段：并行组 / 屏障），结果按调用顺序写回 seq。

    run_agent、resume_agent 与子代理恢复路径共用。取消检查点在每段开始前：
    已执行完的结果全部保留，后续段不再启动（副作用只可能少做，不会重做）。

    ``wrap``：对每段生成器的包装。子代理恢复路径用它把事件包成 subagent 段并
    按段收敛异常——与原先逐个调用包装的语义一致。
    ``tool_kwargs``：原样透传给 ``_execute_one_tool``（会话、cwd、模型等）。

    Returns:
        None —— 全部执行完毕；
        ``(i, ret)`` —— 当前段挂起。串行段默认 ``calls[i + 1:]`` 未执行；
        并行段由 ret.call / ret.remaining_calls 指定当前子任务、排队检查点及未启动项。
        已完成兄弟的 stage 已并入 seq，不会在恢复时重跑。
    """
    limit = _parallel_limit()
    for indexes, kinds in _partition_calls(prompt, calls, limit):
        model_retry.ensure_not_cancelled(cancel_event, '工具执行前')
        if kinds is None:
            gen = _execute_one_tool(
                seq, prompt, calls[indexes[0]], cancel_event=cancel_event, **tool_kwargs,
            )
        else:
            gen = _run_parallel_group(
                seq, prompt, [calls[i] for i in indexes], kinds,
                limit=limit, cancel_event=cancel_event, **tool_kwargs,
            )
        if wrap is not None:
            gen = wrap(gen)
        ret = yield from gen
        if ret and ret.get('pending'):
            # 并行组返回第一个待人工处理的子任务，以及排队兄弟的纯数据检查点。
            if kinds is not None:
                ret = {**ret, 'remaining_calls': [
                    *ret.get('remaining_calls', []), *calls[indexes[-1] + 1:],
                ]}
            return indexes[0], ret
    return None


def _drive_parallel_call(
    index: int, factory: Callable[[], Generator], out: queue.Queue,
) -> None:
    """并行组子线程：驱动一个调用的生成器，把事件 / 返回值 / 异常投递给父线程。

    生成器只在本线程内创建、next() 与 close()——生成器不能跨线程关闭。
    """
    gen = None
    try:
        gen = factory()
        while True:
            try:
                item = next(gen)
            except StopIteration as stop:
                out.put((index, _REC_DONE, stop.value))
                return
            out.put((index, _REC_EVENT, item))
    except BaseException as exc:  # noqa: BLE001 —— 交给父线程按原语义处理（含 RunCancelled）
        out.put((index, _REC_FAIL, exc))
    finally:
        if gen is not None:
            gen.close()


def _has_tool_reply(seq: MessageSeq, call_id: str) -> bool:
    return any(
        m.role == 'tool' and m.tool_call_id == call_id
        for m in getattr(seq, '_msgs', ())
    )


def _run_parallel_group(
    seq: MessageSeq,
    prompt: ScenarioPrompt,
    calls: list[dict],
    kinds: list[str],
    *,
    limit: int,
    cancel_event: Any = None,
    **tool_kwargs: Any,
) -> Generator[dict, None, dict | None]:
    """并发执行一组可并发调用：实时转发事件，结束后按调用顺序并入主 seq。

    线程模型：每个调用一个独立 ``threading.Thread``（不复用 RunManager 线程池——
    嵌套等待会把有界池饿死），在 ``contextvars.copy_context()`` 的副本里驱动：
    Flask app 上下文、模型仓库、设置仓库都是 ContextVar，子线程默认不继承，缺了
    会静默回退到进程级默认仓库。每个线程一份副本（同一 Context 不能被两个线程
    同时进入）。

    启动：按调用顺序、受 ``limit`` 约束；子代理要等前一个子代理的首个事件
    （start 段）到达后才启动——实时卡片顺序与刷新后的回放顺序一致（毫秒级等待）。
    fork 从本组进入时的父 seq 分叉（所有线程结束前父 seq 不变），仅将新结果写入
    私有 stage；不依赖同组兄弟结果。

    收尾（正常结束 / 取消 / 生成器被关闭 / 子调用内部异常）一律：
      1. 必要时置位组级取消信号（子代理经模型流心跳在秒级内退出）；
      2. **等待全部已启动线程结束**：会话锁只由 Run 线程持有，孤儿线程会在下一个
         Run 开始后继续写库，因此绝不放弃等待（最坏耗时与串行时同一个只读工具
         阻塞的时长相同）；
      3. 按调用顺序并入暂存 seq；没有写回结果的已启动调用补一条失败结果；
      4. 生成器被关闭（GeneratorExit）期间不再 yield，收尾后原样上抛。
    排队中尚未启动的调用（取消 / 关闭发生在排队期间）保持未响应，与串行路径
    「后续工具不再启动」一致，由 ``repair_unanswered_tool_calls`` 在下次请求前收尾。

    异常优先级：子调用内部异常 > 取消（RunCancelled）；都在并入结果之后抛出。
    """
    n = len(calls)
    # 仅按调度器划出的并行段分组，不把普通工具计入，也不改写模型的 tool_calls。
    child_count = kinds.count(_PARALLEL_SUBAGENT)
    ui_group = {'group_id': uuid.uuid4().hex, 'group_size': child_count} if child_count >= 2 else None
    group_start = time.monotonic()
    sid = getattr(seq, '_subagent_id', None)
    group_fields = dict(conversation_id=tool_kwargs.get('conversation_id'), scope_id=sid,
                        scope=SCOPE_SUBAGENT if sid else SCOPE_MAIN)
    _event('tool.parallel.started', **group_fields, count=n)
    stop = _ScopedCancel(cancel_event)
    stages = [MessageSeq() for _ in range(n)]
    out: queue.Queue = queue.Queue()
    threads: dict[int, threading.Thread] = {}
    outcomes: dict[int, tuple[str, Any]] = {}
    state = {'next': 0, 'gate': None, 'paused': False}
    questions: dict[int, dict] = {}

    def launch(i: int) -> None:
        stage, call = stages[i], calls[i]
        stage._subagent_id = getattr(seq, '_subagent_id', None)

        def factory() -> Generator:
            return _execute_one_tool(
                stage, prompt, call, cancel_event=stop, fork_parent_seq=seq,
                ui_group=ui_group, **tool_kwargs,
            )

        thread = threading.Thread(
            target=contextvars.copy_context().run,
            args=(_drive_parallel_call, i, factory, out),
            name=f'parallel-tool-{i}',
            daemon=True,
        )
        thread.start()
        # 启动成功后才登记：start() 失败（线程耗尽）时收尾不会去等一个不存在的结果
        threads[i] = thread

    def launch_ready() -> None:
        while state['next'] < n and not stop.is_set() and not state['paused']:
            if len(threads) - len(outcomes) >= limit:
                return
            i = state['next']
            if kinds[i] == _PARALLEL_SUBAGENT:
                if state['gate'] is not None:
                    return
                state['gate'] = i
            launch(i)
            state['next'] += 1

    def absorb(record: tuple[int, str, Any]) -> dict | None:
        i, kind, payload = record
        if state['gate'] == i:
            state['gate'] = None
        if kind == _REC_EVENT:
            if payload.get('type') in ('question', 'confirm'):
                # 多个子错误不能争抢 Run.pending_qid。全部保存，当前仅展示一个。
                questions[i] = payload
                state['paused'] = True
                return None
            return payload
        outcomes[i] = (kind, payload)
        if kind == _REC_FAIL and not isinstance(payload, RunCancelled):
            _event('tool.parallel.failed', level='ERROR', **group_fields,
                   tool_call_id=_identifier(calls[i].get('id')), kind=kinds[i])
            stop.set(SIBLING_FAILED_SUB_ERROR)
        elif kind == _REC_DONE and isinstance(payload, dict) and payload.get('pending'):
            state['paused'] = True
        return None

    def finish() -> None:
        """等待全部已启动线程结束（不 yield，期间事件直接丢弃），再按调用顺序并入。"""
        started = time.monotonic()
        warned = False
        while len(outcomes) < len(threads):
            try:
                record = out.get(timeout=_PARALLEL_POLL_SECONDS)
            except queue.Empty:
                if not warned and time.monotonic() - started > _PARALLEL_JOIN_WARN_SECONDS:
                    warned = True
                    _event('tool.parallel.waiting', level='WARNING', **group_fields,
                           elapsed_ms=_elapsed_ms(started), count=len(threads) - len(outcomes))
                continue
            absorb(record)
        for thread in threads.values():
            thread.join()
        for i, call in enumerate(calls):
            if i not in outcomes:
                continue      # 未启动：保持未响应（见上）
            stage = stages[i]
            kind, payload = outcomes[i]
            if kind == _REC_DONE and isinstance(payload, dict) and payload.get('pending'):
                if stop.is_set():
                    # 取消发生于兄弟仍在运行时：挂起子同样要写回进展。
                    meta = payload.get('subagent')
                    if meta:
                        _finish_pending_child(
                            stage, call, meta, tool_kwargs.get('conversation_store'),
                            tool_kwargs.get('conversation_id'), error=_sub_cancel_error(stop),
                        )
                else:
                    continue
            if not _has_tool_reply(stage, call['id']):
                note = PARALLEL_CRASHED_RESULT
                stage.tool(note, call['id'], tool_results=[{'content': note, 'ok': False}])
            seq.adopt(stage)
        _event('tool.parallel.joined', **group_fields, elapsed_ms=_elapsed_ms(group_start), count=len(threads),
               status='stopped' if stop.is_set() else ('pending' if state['paused'] else 'completed'))

    try:
        while True:
            launch_ready()
            if len(outcomes) == len(threads) and (state['next'] >= n or stop.is_set() or state['paused']):
                break
            try:
                record = out.get(timeout=_PARALLEL_POLL_SECONDS)
            except queue.Empty:
                continue
            item = absorb(record)
            if item is not None:
                yield item
    except BaseException:
        # GeneratorExit（上层 gen.close()：浏览器断开 / Run 取消后关闭）或 throw()
        # 注入：停止本组、收尾并入，绝不 yield，然后原样上抛。RunManager 取消时会
        # 先置位取消信号再关闭生成器——那是真实的用户取消，沿用「用户取消」原因；
        # 只有取消信号未置位的关闭（旧直连路径浏览器断开）才记为「连接关闭」。
        if cancel_event is not None and cancel_event.is_set():
            stop.set()
        else:
            stop.set(CLOSED_SUB_ERROR)
        finish()
        raise
    finish()
    failures = [payload for kind, payload in (outcomes[i] for i in sorted(outcomes)) if kind == _REC_FAIL]
    internal = next((e for e in failures if not isinstance(e, RunCancelled)), None)
    if internal is not None:
        raise internal
    waiting = [(i, value) for i, (kind, value) in sorted(outcomes.items())
               if kind == _REC_DONE and isinstance(value, dict) and value.get('pending')]
    try:
        if failures:
            raise failures[0]
        model_retry.ensure_not_cancelled(cancel_event, '并行组结束')
        if waiting:
            first, pending = waiting[0]
            queued = [
                {**calls[i], '_pending_subagent': value, '_pending_event': questions[i]}
                for i, value in waiting[1:]
            ]
            queued.extend(calls[state['next']:])
            _event('tool.parallel.pending', **group_fields, count=len(waiting))
            yield questions[first]
            model_retry.ensure_not_cancelled(cancel_event, '保存并行组挂起前')
            return {**pending, 'call': calls[first], 'remaining_calls': queued}
        return None
    except (GeneratorExit, RunCancelled) as exc:
        # finish() 跳过的待批子代理仍由本组负责，直到挂起状态交给上层。
        # 已在 finish() 写回的由 _finish_pending_child 去重。
        error = (CLOSED_SUB_ERROR if isinstance(exc, GeneratorExit) and not stop.is_set()
                 else _sub_cancel_error(stop))
        for i, pending in waiting:
            if pending.get('subagent'):
                _finish_pending_child(
                    seq, calls[i], pending['subagent'], tool_kwargs.get('conversation_store'),
                    tool_kwargs.get('conversation_id'), error=error,
                )
        raise


def _execute_one_tool(
    seq: MessageSeq,
    prompt: ScenarioPrompt,
    call: dict,
    conversation_id: str | None = None,
    conversation_store: ConversationStore | None = None,
    cwd: str | None = None,
    model: str | None = None,
    effort: str = 'high',
    thinking: bool = True,
    max_rounds: int | None = None,
    cancel_event: threading.Event | None = None,
    fork_parent_seq: MessageSeq | None = None,
    ui_group: dict | None = None,
) -> Generator[dict, None, dict | None]:
    """执行单个工具调用，结果以 tool 消息写回 seq（与 cli_test.py 一致）。



    同时把注入给工具的 result_consumer 所收集到的友好提示，逐条产出为

    `tool_result` 流段（content / ok），供前端友好地展示工具执行结果。



    cwd：会话工作目录，以隐藏参数 `__cwd__` 注入工具 execute()。

    支持会话目录的工具（shell_exec / glob 等）在其参数缺省时使用该值；

    不感知的工具（如 read_file 传绝对路径）忽略即可。



    对声明了 state_namespace 的工具（如 todo），执行成功后还会读取该会话

    对应 namespace 的全部状态行，产出通用 `state` 流段：

        {'type': 'state', 'namespace': ns, 'data': [{'key', 'value', 'updated_at'}, ...]}

    供前端按 namespace 分发渲染（todo → 状态卡）。引擎不感知工具语义，

    只做「声明 namespace → 推快照」。



    对 Web 挂起式工具（web_interactive=True），不执行 execute()，

    而是产出 `question` 流段并返回挂起信号 `{'pending': True, 'id': qid}`；

    run_agent / resume_agent 收到信号后负责保存挂起状态并结束本轮。



    对流式工具（streaming=True，如 subagent），不执行同步 execute()，

    而是启动一个独立子循环并把其工作过程逐段包装为 `subagent` 流段：

        {'type': 'subagent', 'id': str, 'state': 'start' | 'done',
         'task'?: str, 'sub'?: dict, 'result'?: str, 'tokens'?: int,
         'aborted'?: bool}

    子代理结束后，最终结论以 tool 消息写回主 seq（主代理可见）；
    子循环被中止或未产出结论时，写回的是显式的「未完成 + 原因 + 最后进展」，
    完成段同时带 aborted=True。

    """
    fields = _tool_fields(seq, call, conversation_id)
    if call.get('_pending_subagent'):
        _event('subagent.dequeued', **fields)
        # 已启动的并行兄弟：只展示保存的问题，绝不重新创建子 id/请求/工具。
        yield call['_pending_event']
        return call['_pending_subagent']
    t_name = call['function']['name']
    from .tool_policy import is_disabled, blocked_result
    if is_disabled(conversation_store, conversation_id, t_name):
        _event('tool.rejected', **fields, reason='disabled')
        yield blocked_result(seq, call)
        return
    tool = prompt.get_tool_by_name(t_name)
    if not tool:
        fields.pop('tool', None)  # 未注册的名字不属于可信标识。
        _event('tool.rejected', level='WARNING', **fields, reason='unknown_tool')
        msg = f'调用了未知的工具 {t_name}'
        seq.tool(f'未知的工具: {t_name}', call['id'])
        yield {
            'type': 'tool_result', 'content': msg, 'ok': False,
            'tool_call_id': call['id'],
            'raw_json': json.dumps({'error': msg}, ensure_ascii=False),
        }
        return
    # 流式工具（subagent）：启动独立子循环，逐段包装为 subagent 流段
    if getattr(tool, 'streaming', False):
        return (yield from _execute_subagent_stream(
            seq, prompt, call,
            model=model,
            effort=effort,
            thinking=thinking,
            max_rounds=max_rounds,
            cwd=cwd,
            conversation_id=conversation_id,
            conversation_store=conversation_store,
            cancel_event=cancel_event,
            fork_parent_seq=fork_parent_seq,
            ui_group=ui_group,
        ))
    # Web 挂起式交互工具：不阻塞执行，产出挂起段并结束本轮
    if getattr(tool, 'web_interactive', False):
        try:
            t_args = json.loads(call['function']['arguments'])
        except Exception:
            t_args = {}
        question = t_args.get('question') or '（模型未提供问题内容）'
        qid = uuid.uuid4().hex
        # 确认类工具（confirm_interactive=True）：产出专用 `confirm` 段，
        # 前端渲染「允许 / 拒绝」按钮卡片；answer 约定为「允许」或「拒绝」。
        if getattr(tool, 'confirm_interactive', False):
            seg: dict = {
                'type': 'confirm',
                'id': qid,
                'question': question,
                'tool': t_name,
            }
            # 附带原始命令（如 shell_exec 的 cmd 参数）或目标路径
            # （如 delete_file 的 path 参数），供前端以代码框展示；
            # 无展示字段的工具不携带该键。
            cmd = t_args.get('cmd') or t_args.get('command') or ''
            if cmd:
                seg['cmd'] = cmd
            else:
                path = t_args.get('path') or ''
                if path:
                    seg['cmd'] = path
                    seg['cmd_label'] = '目标路径'
            # 工具可声明 confirm 段附加信息（如 ShellExecTool 对命令做黑名单
            # 检测后返回 danger 标记），浅合并进 confirm 段顶层供前端渲染。
            seg.update(tool.confirm_payload(t_args) or {})
            # 全局权限策略：完全放行 / 自动批准可替用户直接给出授权结论，
            # 无需挂起本轮。策略在此**实时读取**（不写入挂起状态），
            # 用户在设置里改完立即对下一次授权请求生效。
            decision = yield from _resolve_permission_decision(
                seq, tool, t_name, question, t_args, seg, cwd, call['id'],
            )
            if decision is not None:
                _event('tool.approval.automatic', **fields,
                       reason='allow_all' if decision['mode'] == MODE_ALLOW_ALL else 'review_allowed')
                seg['auto'] = decision
                yield seg  # 只读决策卡片：前端渲染禁用按钮 + 结论徽章
                answer = '允许' if decision['decision'] == 'allow' else '拒绝'
                for ev in _apply_pending_answer(
                    seq, prompt, call, answer, cwd,
                    decision_note=decision['note'],
                    decision_ok=decision['decision'] == 'allow',
                    conversation_store=conversation_store,
                    conversation_id=conversation_id, cancel_event=cancel_event,
                ):
                    yield ev
                return None  # 已就地完成，不挂起，继续执行本轮剩余调用
        # 普通提问类工具（如 simple_question）：产出 `question` 段。
        # options 缺失或清理后不足两项时按问答题处理；否则携带单选/多选元数据，
        # 前端会固定补充“自定义回答”入口。
        else:
            seg = {
                'type': 'question',
                'id': qid,
                'question': question,
                'tool': t_name,
            }
            raw_options = t_args.get('options')
            options: list[str] = []
            if isinstance(raw_options, list):
                for item in raw_options:
                    if not isinstance(item, str):
                        continue
                    value = item.strip()
                    if value and value not in options:
                        options.append(value)
            if len(options) >= 2:
                seg['options'] = options
                seg['multiple'] = t_args.get('multiple') is True
        _event('tool.pending', **fields, pending_id=qid,
               kind='confirm' if getattr(tool, 'confirm_interactive', False) else 'question')
        yield seg
        return {'pending': True, 'id': qid}
    events: list[dict] = []

    def consumer(msg: str, ok: bool = True) -> None:
        events.append({'msg': msg, 'ok': ok})
    try:
        t_args = json.loads(call['function']['arguments'])
    except Exception as e:
        _event('tool.rejected', level='WARNING', **fields, reason='invalid_arguments')
        msg = f'参数解析异常：{e}'
        seq.tool(f'参数解析异常： {str(e)}', call['id'])
        yield {
            'type': 'tool_result', 'content': msg, 'ok': False,
            'tool_call_id': call['id'],
            'raw_json': json.dumps({'error': msg}, ensure_ascii=False),
        }
        return
    started = time.monotonic()
    try:
        isolated = supports(tool)
        fields['kind'] = 'isolated' if isolated else 'inline'
        _event('tool.started', **fields)
        with _observe(bind, **fields), _observe(watch_tool, cancel_event):
            if isolated:
                ref = execute_isolated(tool, t_args, cwd=cwd, cancel_event=cancel_event, result_consumer=consumer)
            else:
                ref = tool.execute(
                    **t_args,
                    result_consumer=consumer,
                    __conversation_id__=conversation_id,
                    __subagent_id__=getattr(seq, '_subagent_id', None),
                    __state_store__=conversation_store,
                    __cwd__=cwd,
                    __model__=model,
                    __message_seq__=seq,
                )
        generated_outputs = seq.image_outputs()
    except RunCancelled:
        _event('tool.cancelled', **fields, elapsed_ms=_elapsed_ms(started))
        raise
    except Exception as e:
        _event('tool.failed', level='ERROR', **fields, reason='exception', elapsed_ms=_elapsed_ms(started))
        msg = f'调用 {t_name} 发生异常：{e}'
        seq.tool(f'调用工具 {t_name} 发生异常： {str(e)}', call['id'])
        yield {
            'type': 'tool_result', 'content': msg, 'ok': False,
            'tool_call_id': call['id'],
            'raw_json': json.dumps({'error': msg}, ensure_ascii=False),
        }
        return
    failed = (isinstance(ref, dict) and ref.get('ok') is False) or any(not ev['ok'] for ev in events)
    timeout = isolated and isinstance(ref, dict) and ref.get('ok') is False and ref.get('error_code') == 'timeout'
    if timeout and not any(not ev['ok'] for ev in events):
        consumer('工具执行超时', False)
    if isinstance(ref, dict):
        ref = json.dumps(ref, ensure_ascii=False)
    if not isinstance(ref, str):
        _event('tool.failed', level='ERROR', **fields, reason='invalid_result', elapsed_ms=_elapsed_ms(started))
        msg = f'{t_name} 返回了无法识别的结果'
        seq.tool('wtf??? how i messed up', call['id'])
        yield {
            'type': 'tool_result', 'content': msg, 'ok': False,
            'tool_call_id': call['id'],
            'raw_json': json.dumps({'error': msg}, ensure_ascii=False),
        }
        return
    # 超大结果落盘 + 重定向：必须在写回 seq 之前，否则历史每轮都要重复携带全文
    ref = _save_tool_output(ref, tool, t_name, call['id'], cwd, fields, cancel_event)
    # result_consumer 收集的友好提示也随 tool 消息一起保存（用于历史回放），
    # 格式与流式 tool_result 段一致：{content, ok}
    seq.tool(
        ref,
        call['id'],
        tool_results=[{'content': ev['msg'], 'ok': ev['ok']} for ev in events],
    )
    _event('tool.failed' if failed else 'tool.completed', **fields, elapsed_ms=_elapsed_ms(started),
           level='WARNING' if failed else 'INFO', error_code='timeout' if timeout else None)
    # 工具执行结束后，把友好提示与原始结果一并产出给前端；call id 让并行/
    # 连续工具调用可精确归属。未提供友好提示时也产出一条稳定的完成摘要，
    # 保证详情 Alert 在实时阶段即可读取原始 JSON。
    if events:
        for ev in events:
            yield {
                'type': 'tool_result',
                'content': ev['msg'],
                'ok': ev['ok'],
                'tool_call_id': call['id'],
                'raw_json': ref,
            }
    else:
        yield {
            'type': 'tool_result',
            'content': '已执行',
            'ok': True,
            'tool_call_id': call['id'],
            'raw_json': ref,
        }
    for artifact in generated_outputs:
        public_image = dict(artifact)
        if conversation_id:
            public_image['url'] = (
                f'/api/conversations/{conversation_id}/generated-images/'
                f'{artifact["id"]}'
            )
        yield {'type': 'image', 'image': public_image}
    # 会话级状态工具（声明了 state_namespace）：执行成功后推送该 namespace
    # 的完整快照（state 流段），供前端按 namespace 分发渲染（如 todo → 状态卡）
    ns = getattr(tool, 'state_namespace', None)
    if ns and conversation_id:
        # 默认从 SQLite 通用状态表读取；仅内存态工具（如 schedule）可覆写
        # state_snapshot，保持 state 段协议与前端渲染器完全一致而不落盘。
        snapshot = getattr(tool, 'state_snapshot', None)
        if callable(snapshot):
            data = snapshot(conversation_id, conversation_store)
        elif conversation_store is not None:
            data = conversation_store.get_namespace(conversation_id, ns)
        else:
            data = None
        if data is not None:
            yield {'type': 'state', 'namespace': ns, 'data': data}


def _subagent_max_rounds(parent_max_rounds: int | None) -> int | None:
    """子代理轮数上限：与主循环一致，不再使用独立的低上限。

    父循环不限（生产默认）时子代理同样不限；父循环有上限时沿用同一上限。
    防死循环由主循环上限与用户取消（RunManager.cancel）兜底。
    """
    return parent_max_rounds if parent_max_rounds is not None else SUB_MAX_ROUNDS


def _subagent_done_event(
    sub_id: str,
    result: str,
    tokens: int,
    aborted: bool,
    billing: dict | None,
    agent_type: str | None = None,
    ui_group: dict | None = None,
) -> dict:
    """子代理完成段：带上类型、真实模型与已知费用（未知费用不伪装成 0 元）。"""
    stats = billing or {}
    return {
        'type': 'subagent',
        'id': sub_id,
        'state': 'done',
        **(ui_group or {}),
        'result': result,
        'tokens': tokens,
        # 前端可据此把卡片标成未完成；旧前端忽略该字段，渲染行为不变。
        'aborted': aborted,
        'agent_type': agent_type or SUBAGENT_TYPE_WORK,
        'model': stats.get('model') or '',
        'effort': stats.get('effort') or '',
        'cost_by_model': stats.get('by_model', {}),
        'cost': round(float(stats.get('cost', 0.0)), 6),
        'cost_complete': bool(stats.get('cost_complete', True)),
        'unknown_cost_attempts': int(stats.get('unknown_cost_attempts', 0)),
    }


def _subagent_effort(
    entry_effort: str | None, model: str, effort: str, thinking: bool,
) -> tuple[str, bool]:
    """子代理的（原生推理强度, 思考开关）。

    子代理模型条目配置了推理强度时按该档位解析（显式档位即开启思考，none 关闭）；
    未配置、沿用主模型或 fork 时原样继承主代理。fork 尤其不能改：部分供应商把
    推理强度纳入缓存键，换强度会让继承来的前缀缓存整体失效。
    """
    if not entry_effort:
        return effort, thinking
    try:
        return resolve_effort_thinking(model, entry_effort, True)
    except Exception:  # noqa: BLE001 —— 配置异常时退回主代理强度，不拖垮调用
        _event('subagent.effort_fallback', level='WARNING', model=_identifier(model), reason='invalid_effort')
        return effort, thinking


def _reject_subagent_call(seq: MessageSeq, call: dict, reason: str) -> dict:
    """调用参数不合法：不启动子代理，写回失败的工具结果（主模型可据此修正后重试）。"""
    _event('subagent.rejected', level='WARNING', tool_call_id=_identifier(call.get('id')), reason='invalid_call')
    msg = f'子代理未启动：{reason}'
    seq.tool(msg, call['id'], tool_results=[{'content': msg, 'ok': False}])
    return {
        'type': 'tool_result',
        'content': msg,
        'ok': False,
        'tool_call_id': call['id'],
        'raw_json': json.dumps({'ok': False, 'error': reason}, ensure_ascii=False),
    }


def _inherit_fork_views(
    parent_seq: MessageSeq,
    fork_seq: MessageSeq,
    store: ConversationStore | None,
    conversation_id: str | None,
    sub_id: str,
) -> None:
    """fork 继承折叠线和附件元数据；图片质量由同一折叠视图决定，无独立状态。"""
    from copy import deepcopy
    # fork 构造器兼容旧 MessageSeq；core 显式补齐新用户快照，保持原前缀。
    for parent_message, child_message in zip(parent_seq._msgs, fork_seq._msgs):
        if parent_message.role == 'user':
            child_message.user_meta = deepcopy(parent_message.user_meta)
    parent_fold = parent_seq.compaction
    if parent_fold is not None:
        fork_seq.set_compaction(compaction.CompactionState(
            parent_fold.prune_upto, parent_fold.fingerprint,
            parent_fold.created_at, parent_fold.updated_at,
        ))
    else:
        compaction.attach_validated(
            fork_seq, store, conversation_id,
            compaction.non_system(fork_seq.to_list(include_tool_results=True)),
        )


def _execute_subagent_stream(
    seq: MessageSeq,
    prompt: ScenarioPrompt,
    call: dict,
    model: str | None = None,
    effort: str = 'high',
    thinking: bool = True,
    max_rounds: int | None = None,
    cwd: str | None = None,
    conversation_id: str | None = None,
    conversation_store: ConversationStore | None = None,
    cancel_event: threading.Event | None = None,
    fork_parent_seq: MessageSeq | None = None,
    ui_group: dict | None = None,
) -> Generator[dict, None, dict | None]:
    """启动子代理循环，并把过程包装为 ``subagent`` 流段。

    按 ``type`` 分流（见 server/subagent.py）：
    - read / work：独立 seq（system + 任务 user 消息），工具集按类型过滤；模型从
      主 Prompt 的子代理模型快照中解析，条目配置了推理强度时使用该强度；
    - fork：深拷贝主 seq 并在分叉点写入分叉指令；system / tools / 模型 / 推理强度
      / Prompt Cache 路由键 / 折叠线 / 图片档位全部继承主代理，以命中前缀缓存。
    参数不合法（缺 type / task、model 不在列表中）时不启动子代理，直接写回失败结果。

    Web 挂起式工具允许出现在 work / fork 的子工具集中（read 显式禁止）；并行组
    收集待回答的问题，等待已启动兄弟结束后按调用顺序串行展示，不绕过授权。
    会提升为顶层段供现有前端渲染（带 scope='subagent' + subagent_id）；
    子循环状态随主循环一起写入 pending_store，待 ``/api/answer`` 恢复。
    只有子代理真正结束后才写回主调用的 tool 结果。

    计费：子代理用**子模型**单价记账，计入会话总费用但不混入主对话累计，
    也不覆盖主上下文水位（scope='subagent'，见 ``_UsageRecorder``）。

    失败与取消：
    - 模型重试耗尽 / 子循环异常 → 保存已有过程、如实写回「未完成 + 原因」，
      闭合父工具调用，主代理可以继续（绝不让父调用悬空）；
    - 用户取消 → 同样保存进展并闭合父调用，但把 ``RunCancelled`` 继续上抛，
      主代理**不得**接着跑；
    - 生成器被关闭（浏览器断开 / RunManager 取消后 ``gen.close()``）→ 与取消
      同样保存进展并闭合父调用，但**不产出任何事件**（关闭期间禁止 yield），
      也不恢复父请求，随后把 ``GeneratorExit`` 原样上抛。
    """
    sub_id = uuid.uuid4().hex
    try:
        t_args = json.loads(call['function'].get('arguments') or '{}')
    except Exception:
        t_args = {}
    if not isinstance(t_args, dict):
        t_args = {}
    if not model:
        raise RuntimeError('子代理未指定模型，且父代理没有可继承的模型')
    try:
        spec = resolve_subagent_call(
            t_args, parent_model=model,
            models=getattr(prompt, 'subagent_models', ()) or (),
        )
    except SubagentCallError as exc:
        yield _reject_subagent_call(seq, call, str(exc))
        return None
    agent_type = spec['type']
    task = spec['task']
    system_override = spec['system']
    sub_cwd = spec['cwd'] or cwd
    sub_model = spec['model']
    sub_effort, sub_thinking = _subagent_effort(spec['effort'], sub_model, effort, thinking)
    if agent_type == SUBAGENT_TYPE_FORK:
        # 并行执行时 seq 只存本次调用的新结果，历史必须取自本组进入时的父序列。
        source_seq = fork_parent_seq if fork_parent_seq is not None else seq
        sub_prompt = make_fork_prompt(prompt, sub_cwd)
        try:
            sub_seq, fork_base = create_fork_seq(
                source_seq, call,
                task=task,
                system_override=system_override,
                cwd=sub_cwd if sub_cwd and sub_cwd != cwd else None,
            )
        except RuntimeError as exc:
            yield _reject_subagent_call(seq, call, str(exc))
            return None
        _inherit_fork_views(
            source_seq, sub_seq, conversation_store, conversation_id, sub_id,
        )
        # 与主代理共用 Prompt Cache 路由键：前缀相同，路由到同一缓存分片才能命中
        cache_key = getattr(source_seq, '_prompt_cache_key', None) or sub_id
    else:
        sub_prompt = make_subagent_prompt(
            prompt, task, system_override, sub_cwd,
            # read 始终禁止挂起；显式 parallel=false 也不改变其只读工具集。
            # work / fork 可在并行组中挂起，由组级队列保存检查点并串行展示问题。
            allow_pending=agent_type != SUBAGENT_TYPE_READ,
            agent_type=agent_type, model=sub_model,
        )
        # 子任务既保留在 system 的约束说明中，也作为真实 user 消息发出。
        # 后者避免上游自动 Prompt Cache 注入器面对 system-only 首轮时生成空标记。
        sub_seq = create_subagent_seq(sub_prompt, task)
        fork_base = 0
        cache_key = sub_id
    billing = new_billing(sub_model)
    billing['effort'] = sub_effort
    child_control = register_child(sub_id, sub_model, sub_effort, sub_thinking, cancel_event)
    child_cancel = child_control if child_control is not None else cancel_event
    _event('subagent.started', conversation_id=conversation_id, scope=SCOPE_SUBAGENT, scope_id=sub_id,
           tool_call_id=_identifier(call.get('id')), model=_identifier(sub_model), kind=agent_type,
           reason='parallel' if fork_parent_seq is not None else 'serial')
    finish_kwargs = {
        'billing': billing,
        'result_start': fork_base,
        'agent_type': agent_type,
        'ui_group': ui_group,
        'notes': spec['notes'],
        'conversation_store': conversation_store,
        'conversation_id': conversation_id,
        'namespaces': state_namespaces(sub_prompt),
        'resume_config': {'system': system_override, 'model': sub_model, 'effort': sub_effort,
                          'thinking': sub_thinking, 'cwd': sub_cwd, 'control': child_control,
                          'prompt_cache_key': cache_key},
    }

    sub_events: list[dict] = []
    stats = {'tokens': 0, 'error': None}
    # start 段本身也在保护范围内：上层可能正好在这个 yield 上关闭生成器，
    # 此时父 assistant 已经带着 tool_calls 写进历史，必须照样闭合。
    pending = None
    try:
        yield {
            'type': 'subagent',
            'id': sub_id,
            'state': 'start',
            **(ui_group or {}),
            'task': task,
            'agent_type': agent_type,
            # 前端据此在卡片上展示真实子模型与实时累计费用
            'model': sub_model,
            'effort': sub_effort,
            'cost': 0.0,
            'cost_complete': True,
            'unknown_cost_attempts': 0,
        }
        pending = yield from _forward_subagent_events(
            run_agent(
                sub_seq,
                sub_prompt,
                sub_model,
                effort=sub_effort,
                thinking=sub_thinking,
                max_rounds=_subagent_max_rounds(max_rounds),
                cwd=sub_cwd,
                defer_pending=True,
                prompt_cache_key=cache_key,
                conversation_store=conversation_store,
                conversation_id=conversation_id,
                # 子代理的消息不写进父会话（fork 也一样：它只是父历史的副本 + 分支）
                persist_messages=False,
                usage_scope=SCOPE_SUBAGENT,
                usage_scope_id=sub_id,
                billing=billing,
                cancel_event=child_cancel,
                cancel_root=False,
                child_control=child_control,
            ),
            sub_id,
            sub_events,
            stats,
            child_control=child_control,
        )
        if pending and pending.get('pending') and child_control is not None:
            child_control.boundary(sub_seq, pending.get('rounds', 0),
                                   (pending.get('model_retry') or {}).get('outcome'), state='pending')
    except ChildStopped:
        result, aborted = _finish_subagent(
            seq, call, sub_seq, sub_id, task, stats['tokens'], sub_events,
            error=CHILD_STOP_ERROR, **finish_kwargs,
        )
        yield _subagent_done_event(sub_id, result, stats['tokens'], aborted, billing, agent_type, ui_group)
        return None
    except RunCancelled:
        # 取消：保存子代理进展并闭合父调用，但不产出 done 段、不继续父循环。
        # 并行组主动停止（连接关闭 / 同组异常）时 cancel_event 带具体原因。
        if pending and pending.get('model_retry'):
            _commit_partial_assistant(sub_seq, pending['model_retry']['outcome'])
        _finish_subagent(
            seq, call, sub_seq, sub_id, task, stats['tokens'], sub_events,
            error=_sub_cancel_error(cancel_event), **finish_kwargs,
        )
        raise
    except GeneratorExit:
        # 上层 gen.close()（浏览器断开 / RunManager 取消后关闭）：子代理已有
        # 进展照常落库、父工具调用照常闭合，但这里**只写历史、不 yield**
        #（关闭中的生成器 yield 会变成 RuntimeError），也绝不继续父循环。
        _finish_subagent(
            seq, call, sub_seq, sub_id, task, stats['tokens'], sub_events,
            error=CLOSED_SUB_ERROR, **finish_kwargs,
        )
        raise
    tokens = stats['tokens']
    if child_control is not None:
        sub_model, sub_effort, sub_thinking = (
            child_control.model, child_control.effort, child_control.thinking,
        )
    if pending and pending.get('pending'):
        return {
            'pending': True,
            'id': pending['id'],
            'subagent': {
                'id': sub_id,
                'task': task,
                'agent_type': agent_type,
                'ui_group': ui_group,
                'system': system_override,
                'model': sub_model,
                'effort': sub_effort,
                'thinking': sub_thinking,
                'cwd': sub_cwd,
                'fork_base': fork_base,
                'notes': spec['notes'],
                'messages': sub_seq.to_list(include_tool_results=True),
                'prompt_snapshot': sub_prompt,
                'call': pending.get('call'),
                'remaining_calls': pending.get('remaining_calls', []),
                'rounds': pending.get('rounds', 0),
                'tokens': tokens,
                'events': sub_events,
                'billing': billing,
                'prompt_cache_key': getattr(sub_seq, '_prompt_cache_key', cache_key),
                'reasoning_replay_cutoff': sub_seq.reasoning_replay_cutoff,
                'model_retry': pending.get('model_retry'),
                'namespaces': list(state_namespaces(sub_prompt)),
            },
        }

    result, aborted = _finish_subagent(
        seq, call, sub_seq, sub_id, task, tokens, sub_events,
        error=stats['error'], **finish_kwargs,
    )
    yield _subagent_done_event(sub_id, result, tokens, aborted, billing, agent_type, ui_group)
    return None


def _forward_subagent_events(
    source: Generator,
    sub_id: str,
    sub_events: list[dict],
    stats: dict | None = None,
    child_control=None,
) -> Generator[dict, None, Any]:
    """转发子循环事件，并把 token 累计 / 中止原因写进 ``stats``。

    - question/confirm 必须提升为顶层段（带 ``scope='subagent'`` 与
      ``subagent_id``），否则前端只把它当子代理内部展示事件，无法进入等待
      回答流程；带上归属信息后，卡片仍渲染在对应子代理内。
    - usage **不再吞掉**：包装成 ``{'type':'subagent','sub':{'type':'usage',…}}``
      下发，前端据此实时更新子代理卡片上的费用（scope 保持 subagent）。
    - 子循环抛出的普通异常（含模型重试耗尽）在这里收敛为 ``stats['error']``：
      调用方据此写回「未完成 + 原因」并闭合父工具调用，主代理可以继续。
      ``RunCancelled`` / ``GeneratorExit`` 绝不收敛——取消不是子任务失败。

    Returns:
        子生成器的返回值（挂起上下文或 None）。
    """
    state = stats if stats is not None else {}
    state.setdefault('tokens', 0)
    state.setdefault('error', None)
    try:
        while True:
            try:
                with _observe(bind, scope=SCOPE_SUBAGENT, scope_id=sub_id):
                    item = next(source)
            except StopIteration as stop:
                return stop.value
            except (GeneratorExit, RunCancelled):
                raise
            except BaseException as exc:  # noqa: BLE001 —— 子失败不拖垮主代理
                _event('subagent.failed', level='ERROR', scope=SCOPE_SUBAGENT, scope_id=sub_id)
                if child_control is not None:
                    child_control.finish('failed')
                state['error'] = (
                    f'子代理异常中止：{type(exc).__name__}: {exc}'
                )
                _collect_subagent_event(
                    sub_events, {'type': 'error', 'content': state['error']},
                )
                yield {
                    'type': 'subagent', 'id': sub_id,
                    'sub': {'type': 'error', 'content': state['error']},
                }
                return None
            kind = item.get('type')
            if kind == 'usage':
                u = item.get('usage') or {}
                state['tokens'] += u.get('total_tokens') or 0
                # 子用量照常下发（含 scope/invocation_id/task_cost），只是不写进过程事件
                yield {'type': 'subagent', 'id': sub_id, 'sub': item}
                continue
            if kind == 'model_changed':
                _collect_subagent_event(sub_events, item)
                yield {**item, 'type': 'subagent', 'id': sub_id, 'state': 'model_changed'}
                continue
            if kind in ('question', 'confirm'):
                if not item.get('auto'):
                    _event('subagent.pending', scope=SCOPE_SUBAGENT, scope_id=sub_id, kind=kind)
                    if child_control is not None:
                        child_control.phase('pending')
                yield {**item, 'scope': SCOPE_SUBAGENT, 'subagent_id': sub_id}
                continue
            if kind == 'error':
                state['error'] = item.get('content') or state['error']
            _collect_subagent_event(sub_events, item)
            yield {'type': 'subagent', 'id': sub_id, 'sub': item}
    finally:
        with _observe(bind, scope=SCOPE_SUBAGENT, scope_id=sub_id):
            source.close()


def _finish_subagent(
    parent_seq: MessageSeq,
    parent_call: dict,
    sub_seq: MessageSeq,
    sub_id: str,
    task: str,
    tokens: int,
    sub_events: list[dict],
    error: str | None = None,
    billing: dict | None = None,
    *,
    result_start: int = 0,
    agent_type: str = SUBAGENT_TYPE_WORK,
    ui_group: dict | None = None,
    notes: list[str] | tuple = (),
    conversation_store: ConversationStore | None = None,
    conversation_id: str | None = None,
    namespaces: set[str] | tuple = (),
    resume_config: dict | None = None,
    replace: tuple[int, int] | None = None,
    conclusion_start: int | None = None,
) -> tuple[str, bool]:
    """持久化完整子代理过程，并把结论（或未完成说明）写回主工具调用。

    子循环中止（轮数超限、模型重试耗尽、未知 finish 原因、上游报错、用户取消）
    或压根没有产出结论轮时，**必须**让主代理看到「未完成」这一事实：否则它
    只会收到一段残缺输出（最常见是第一轮的开场白），并据此继续决策。

    本函数还负责**闭合父工具调用**：任何退出路径（含异常与取消）都要走到这里，
    否则父 assistant 的 tool_calls 会悬空，下一次请求要靠 repair 补一条伪造的
    中断说明，费用与过程也无从追溯。

    ``billing``：子任务累计费用（``new_billing``），随过程一起落库，
    刷新后回放仍能看到这次子任务花了多少、以及有多少次费用未知。

    ``result_start``：结论 / 进展只从该下标之后提取（fork 传分叉点，避免把继承来的
    主代理回复当成结论）。``notes``：需要告知主代理的说明（如 fork 忽略了 model），
    作为结果前缀。``namespaces``：子代理隔离状态（独立 todo 等）在结束时清理——
    最终快照已随过程事件落库，回放不依赖它。

    Returns:
        (写回主调用的文本, 是否未完成)。
    """
    conclusion = extract_subagent_result(sub_seq, result_start if conclusion_start is None else conclusion_start)
    aborted = bool(error) or not conclusion.strip()
    if aborted:
        reason = error or '子代理没有产出最终结论（可能在工具调用中途结束）'
        progress = summarize_subagent_progress(sub_seq, start=result_start)
        result = '\n'.join(part for part in (
            f'⚠ 子代理未完成任务：{reason}',
            '以下只是它中断前的进展，**不是结论**，不要据此下判断；'
            '请自行核验，或缩小任务范围后重新指派。',
            progress,
        ) if part)
    else:
        result = conclusion
    if notes:
        result = '\n'.join(f'（注：{note}）' for note in notes) + '\n\n' + result
    stats = billing or {}
    resume_id = None
    if (error in (CHILD_STOP_ERROR, CANCELLED_SUB_ERROR, CLOSED_SUB_ERROR, SIBLING_FAILED_SUB_ERROR)
            and resume_config and conversation_id and hasattr(conversation_store, 'set_state')):
        resume_id = uuid.uuid4().hex
        config = resume_config
        control = config.get('control')
        checkpoint = {
            'id': sub_id, 'parent_call_id': parent_call['id'], 'task': task, 'agent_type': agent_type,
            'ui_group': ui_group,
            'system': config.get('system'), 'cwd': config.get('cwd'), 'fork_base': result_start,
            'model': control.model if control is not None else config['model'],
            'effort': control.effort if control is not None else config['effort'],
            'thinking': control.thinking if control is not None else config['thinking'],
            'messages': sub_seq.to_list(include_tool_results=True), 'billing': stats, 'tokens': tokens,
            'rounds': next((event['round'] for event in reversed(sub_events)
                            if event['type'] == 'round_start'), 0),
            'notes': list(notes), 'namespaces': sorted(namespaces),
            'prompt_cache_key': getattr(sub_seq, '_prompt_cache_key', None) or config.get('prompt_cache_key'),
            'reasoning_replay_cutoff': sub_seq.reasoning_replay_cutoff,
        }
        try:
            conversation_store.set_state(conversation_id, SUBAGENT_RESUME_NAMESPACE, resume_id, checkpoint)
        except Exception:
            _event('subagent.checkpoint_failed', level='ERROR', scope=SCOPE_SUBAGENT,
                   scope_id=sub_id, conversation_id=conversation_id)
            raise
        _event('subagent.checkpoint_saved', scope=SCOPE_SUBAGENT, scope_id=sub_id, conversation_id=conversation_id)
    record = {
        'id': sub_id,
        'task': task,
        'agent_type': agent_type,
        **(ui_group or {}),
        'result': result,
        'tokens': tokens,
        'events': sub_events,
        'aborted': aborted,
        'error': error,
        'model': stats.get('model') or '',
        'effort': stats.get('effort') or '',
        'cost_by_model': stats.get('by_model', {}),
        'cost': round(float(stats.get('cost', 0.0)), 6),
        'cost_complete': bool(stats.get('cost_complete', True)),
        'unknown_cost_attempts': int(stats.get('unknown_cost_attempts', 0)),
    }
    if resume_id:
        record['resume_id'] = resume_id
    content = json.dumps(record, ensure_ascii=False)
    if replace is None:
        parent_seq.append('subagent', content)
        parent_seq.tool(result, parent_call['id'])
    else:
        # Do not append a second tool response or overwrite any subsequent parent turns.
        record_index, reply_index = replace
        parent_seq._msgs[record_index].content = content
        parent_seq._msgs[reply_index].content = result
    if resume_id is None:
        clear_subagent_state(conversation_store, conversation_id, sub_id, set(namespaces))
    finish_child(sub_id, error=error or ('子代理未产出结论' if aborted else None))
    status = ('stopped' if error == CHILD_STOP_ERROR else 'cancelled' if error == CANCELLED_SUB_ERROR
              else 'interrupted' if error in (CLOSED_SUB_ERROR, SIBLING_FAILED_SUB_ERROR)
              else 'failed' if aborted else 'completed')
    _event('subagent.finished', scope=SCOPE_SUBAGENT, scope_id=sub_id, conversation_id=conversation_id,
           tool_call_id=_identifier(parent_call.get('id')), model=_identifier(stats.get('model')), status=status)
    return result, aborted


def _collect_subagent_event(events: list[dict], item: dict) -> None:
    """收集子代理流段并做无损压缩，供 role='subagent' 消息落库。

    - reasoning / content：连续同类型段合并（以 finish 为界，跨轮不粘连）
    - tool：保留首次调用段，按 id / index 合并本轮续段，完整参数快照替换旧值
    - tool_result / finish：原样保留
    - round_start / retry：轮次边界与重试过程，回放时据此还原「第 n 轮 / 重试中」
    - error：子循环中止原因，原样保留（前端回放据此把卡片标红）
    - state：子代理隔离状态（独立 todo 等）每个 namespace 只保留最新快照——回放只需
      最终态，逐次全量快照会让过程记录随 todo 调用次数线性膨胀
    - question / confirm：作为顶层挂起段实时下发，不写入已完成过程
    - usage：实时下发给前端更新费用，不写入过程事件（避免回放重复计费）
    """
    t = item.get('type')
    if t == 'model_changed':
        events.append({key: item[key] for key in
                       ('type', 'state', 'model', 'effort', 'previous_model') if key in item})
        return
    if t == 'round_start':
        events.append({'type': 'round_start', 'round': item.get('round')})
        return
    if t == 'state':
        namespace = item.get('namespace')
        events[:] = [
            e for e in events
            if not (e.get('type') == 'state' and e.get('namespace') == namespace)
        ]
        events.append({
            'type': 'state', 'namespace': namespace, 'data': item.get('data') or [],
        })
        return
    if t == 'retry_start':
        events.append({'type': t})
        return
    if t == 'retry':
        events.append({
            'type': 'retry',
            'attempt': item.get('attempt'),
            'max_retries': item.get('max_retries'),
            'delay': item.get('delay'),
            'partial': bool(item.get('partial')),
            'content': item.get('content') or '',
            'round': item.get('round'),
            'phase': item.get('phase'),
        })
        return
    if t in ('reasoning', 'content'):
        c = item.get('content') or ''
        if not c:
            return
        if events and events[-1].get('type') == t:
            events[-1]['content'] += c
        else:
            events.append({'type': t, 'content': c})
    elif t == 'reasoning_summary':
        c = item.get('content') or ''
        if not c:
            return
        key = f"{item.get('item_id', '')}:{item.get('summary_index', 0)}"
        if events and events[-1].get('type') == t and events[-1].get('key') == key:
            events[-1]['content'] += c
        else:
            events.append({
                'type': t, 'content': c, 'key': key,
                'item_id': item.get('item_id', ''),
                'summary_index': item.get('summary_index', 0),
                'new': True,
            })
    elif t == 'tool':
        if item.get('new'):
            events.append({
                'type': 'tool',
                'id': item.get('id'),
                'index': item.get('index', 0),
                'name': item.get('name'),
                'display_name': item.get('display_name'),
                'content': item.get('content') or '',
            })
        else:
            for previous in reversed(events):
                if previous.get('type') in ('round_start', 'finish', 'retry'):
                    break
                if previous.get('type') != 'tool':
                    continue
                matches = (
                    previous.get('id') == item['id'] if item.get('id')
                    else previous.get('index') == item.get('index')
                )
                if matches:
                    text = item.get('content') or ''
                    if item.get('replace'):
                        previous['content'] = text
                    else:
                        previous['content'] += text
                    break
    elif t == 'tool_result':
        event = {
            'type': 'tool_result',
            'content': item.get('content') or '',
            'ok': item.get('ok', True),
        }
        if item.get('tool_call_id'):
            event['tool_call_id'] = item['tool_call_id']
        if 'raw_json' in item:
            event['raw_json'] = item['raw_json']
        events.append(event)
    elif t == 'finish':
        events.append({'type': 'finish', 'content': item.get('content')})
    elif t == 'error':
        # 子循环中止原因必须留痕：它不进 tool 结果就没有任何落库位置，
        # 刷新后既看不到失败也看不到原因，只能看到一段残缺过程。
        events.append({'type': 'error', 'content': item.get('content') or ''})
