"""上下文折叠（Stage 1）：只作用于「发给模型的视图」，绝不改写已落库的历史。

背景
----
长会话里体积最大的旧内容是**工具输出**、**工具调用的大参数**（write_file 的正文等）与
**思考**（reasoning_content / reasoning_summary / Responses 的 response_items 密文）。
它们对后续轮次的价值很低，却每轮都要整段重发。本模块把「折叠线」之前的这几类内容在
**视图层**折叠掉，user 消息与 assistant 的可见正文永远不动：

* tool 消息正文（> ``FOLD_RESULT_MIN_CHARS``）→ 只留成败的短占位符
  （``[已折叠·成功]`` / ``[已折叠·失败]`` / ``[已折叠]``）。成败看结果的 ``ok``，命令类
  结果还要 ``exit_code == 0``（``ok`` 只表示「命令执行了」，不代表命令成功）。工具名在
  assistant 的 tool_calls 里本来就保留，占位符不重复；截取开头片段对 JSON 结果没有信息量，
  因此不留；
* assistant 的 tool_calls 参数按**值**折叠：超过 ``FOLD_ARG_STR_MIN_CHARS`` 的字符串值
  只保留开头 ``ARG_KEEP_CHARS`` 个字符并注明原长度，path 之类的小参数原样保留，整体仍是
  合法 JSON；
* assistant 的思考字段**只在最近一条 user 消息之前**的轮里移除（见下）。

为什么只做视图
--------------
``_persist_conversation`` 每轮把整个 MessageSeq 全量覆盖进数据库，前端也每次提交完整
``messages``。如果在 seq 里原地替换，原文会被永久覆盖。因此：

* ``MessageSeq.to_list()`` / 落库 / 前端回放 —— 始终是**完整原文**；
* ``MessageSeq.to_model_list()`` —— 发给模型的视图，按折叠线折叠；
* 折叠线（检查点）存会话 KV（namespace ``compaction``），不改表结构。

折叠线与「轮」
--------------
一轮 = 一条 assistant 消息 + 紧随其后的全部 tool 响应（一次模型请求及其工具调用）。
user 消息不属于任何轮。折叠线 ``k`` 是**第一个保持原样的轮号**（0 起），轮 ``[0, k)``
被折叠；``prune_upto`` 是第 ``k`` 轮 assistant 消息在「非 system 消息序列」里的下标
（与数据库 ``messages.seq`` 同一坐标系）。切点总落在 assistant 边界，工具调用与响应的
配对不会被拆开。最后一轮永远受保护（``k <= 总轮数 - 1``）。

思考为什么有例外
----------------
同一次用户回合的工具循环里，DeepSeek 一类接口要求回传 ``reasoning_content``，缺了会 400；
因此「最近一条 user 消息之后」的轮（当前回合）即使在折叠线之前，也**保留思考与推理密文**，
只折叠工具输出与大参数；Responses 的 ``response_items`` 里 function_call 的 arguments 会
同步改写，保证与 tool_calls 一致。

两种写入语义
------------
* ``apply``   —— **设定**：用户用滑条指定，可前进也可后退；``k=0`` 即撤销；
* ``advance`` —— **单调前进**：模型工具使用，只会把折叠线往后推，绝不撤销用户的设定；
  且只有确实能省下内容时才移动（不做无谓的缓存失效）。

失效校验
--------
检查点保存被折叠前缀的指纹。加载时前缀对不上（用户编辑 / 截断了历史等）就视为失效，
退回原文视图。指纹只覆盖 ``[0, prune_upto)``，其后追加消息不影响有效性。

缓存提示
--------
折叠会改写旧前缀，使 Prompt Cache 在折叠线之后整体失效一次，之后恢复命中。另外，下一条
user 消息到来时，原「当前回合」里已折叠的轮会开始移除思考，前缀会再变一次。因此只在用户 /
模型显式触发时折叠，不做逐轮滚动折叠。

本模块不依赖 Flask / 数据库实现：``store`` 只需提供 ``get_state`` / ``set_state`` /
``delete_state``（与 ``image_policy`` 同一约定）。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any

from observability import emit

STATE_NAMESPACE = 'compaction'
STATE_KEY = 'state'
STATE_VERSION = 2
_ACCEPTED_VERSIONS = (1, 2)   # v1（按回合）的检查点语义兼容：prune_upto 仍是消息下标

# tool 消息正文超过该长度才折叠（更短的结果，尤其是失败的短报错，比占位符更有用）
FOLD_RESULT_MIN_CHARS = 300
# tool_calls 参数里超过该长度的字符串值才折叠
FOLD_ARG_STR_MIN_CHARS = 200
# 折叠大字符串值时保留的开头字符数（让模型还能看出这是哪段内容）
ARG_KEEP_CHARS = 100
# 大纲里 user 消息预览的长度
PREVIEW_CHARS = 40
# 大纲里每轮最多列出的工具名个数
OUTLINE_TOOLS_MAX = 4
# 模型工具默认保留的轮数
DEFAULT_KEEP_ROUNDS = 6

# 须与 server/engine.py 的 ROUND_TIME_MARKER 保持一致（测试里有断言）。
# user 消息尾部会被引擎冻结一条本地时间注记；前端提交的历史可能带也可能不带，
# 指纹必须把它剥离，否则前端回传的内容与库里不一致就会误判失效。
TIME_MARKER = '【本轮本地时间】'

_FOLDED_PREFIX = '[已折叠'
ARG_MARKER_PREFIX = '[已折叠，原 '
_RESULT_MARKS = {True: '[已折叠·成功]', False: '[已折叠·失败]', None: '[已折叠]'}
_REASONING_KEYS = ('reasoning_content', 'reasoning_summary', 'response_items')
# 工具结果几乎都是 json.dumps(dict)，ok 是首个键
_OK_HEAD = re.compile(r'^\s*\{\s*"ok"\s*:\s*(true|false)')
_EXIT_TAIL = re.compile(r'"exit_code"\s*:\s*(-?\d+)')


# ── 状态 ────────────────────────────────────────────────────────────

class CompactionState:
    """会话级折叠线。``prune_upto == 0`` 表示未折叠（同时也是「主对话已挂载」标记）。

    轮号不存储，需要时由 ``prune_upto`` 与历史推导（见 ``fold_round_of``），避免两者漂移。
    """

    __slots__ = ('prune_upto', 'fingerprint', 'created_at', 'updated_at')

    def __init__(
        self,
        prune_upto: int = 0,
        fingerprint: str = '',
        created_at: float | None = None,
        updated_at: float | None = None,
    ) -> None:
        self.prune_upto = max(0, int(prune_upto))
        self.fingerprint = fingerprint or ''
        self.created_at = created_at
        self.updated_at = updated_at

    @property
    def active(self) -> bool:
        return self.prune_upto > 0

    def copy_from(self, other: 'CompactionState') -> None:
        """原地更新（让已挂到 seq 上的同一个对象看到新折叠线）。"""
        self.prune_upto = other.prune_upto
        self.fingerprint = other.fingerprint
        self.created_at = other.created_at
        self.updated_at = other.updated_at

    @classmethod
    def from_json(cls, raw: Any) -> 'CompactionState':
        if not isinstance(raw, dict) or raw.get('version') not in _ACCEPTED_VERSIONS:
            return cls()
        try:
            prune_upto = int(raw.get('prune_upto') or 0)
        except (TypeError, ValueError):
            return cls()
        fp = raw.get('fingerprint')
        if prune_upto <= 0 or not isinstance(fp, str) or not fp:
            return cls()
        created = raw.get('created_at')
        updated = raw.get('updated_at')
        return cls(
            prune_upto, fp,
            float(created) if isinstance(created, (int, float)) else None,
            float(updated) if isinstance(updated, (int, float)) else None,
        )

    def to_json(self) -> dict[str, Any]:
        return {
            'version': STATE_VERSION,
            'prune_upto': self.prune_upto,
            'fingerprint': self.fingerprint,
            'created_at': self.created_at,
            'updated_at': self.updated_at,
        }


def load_state(store: Any, conversation_id: str | None) -> CompactionState:
    """读取折叠线；无存储 / 读取失败时返回未折叠状态（不影响对话）。"""
    if store is None or not conversation_id:
        return CompactionState()
    try:
        return CompactionState.from_json(
            store.get_state(conversation_id, STATE_NAMESPACE, STATE_KEY)
        )
    except Exception as exc:
        emit('compaction.load.failed', level='WARNING', exc=exc, reason='use_original')
        return CompactionState()


def save_state(store: Any, conversation_id: str | None, state: CompactionState) -> None:
    """写回折叠线；失败只记日志（内存状态仍对本次运行生效）。"""
    if store is None or not conversation_id:
        return
    try:
        if state.active:
            store.set_state(conversation_id, STATE_NAMESPACE, STATE_KEY, state.to_json())
        else:
            store.delete_state(conversation_id, STATE_NAMESPACE, STATE_KEY)
    except Exception as exc:
        emit('compaction.save.failed', level='WARNING', exc=exc,
             operation='set' if state.active else 'delete')


# ── 消息序列工具（坐标系：非 system 消息序列，与数据库 messages.seq 一致）──────

def non_system(messages: list[dict]) -> list[dict]:
    """去掉 system 消息；折叠线下标一律基于这个序列。"""
    return [m for m in messages if m.get('role') != 'system']


def _content_of(message: dict) -> str:
    content = message.get('content')
    return content if isinstance(content, str) else ('' if content is None else str(content))


def _strip_marker(text: str) -> str:
    return text.split(TIME_MARKER)[0] if TIME_MARKER in text else text


def round_starts(msgs: list[dict]) -> list[int]:
    """每一轮起点（assistant 消息）的下标。"""
    return [i for i, m in enumerate(msgs) if m.get('role') == 'assistant']


def last_user_index(msgs: list[dict]) -> int:
    """最近一条 user 消息的下标；没有则 -1。其后的轮属于「当前回合」。"""
    for i in range(len(msgs) - 1, -1, -1):
        if msgs[i].get('role') == 'user':
            return i
    return -1


def fold_round_of(msgs: list[dict], prune_upto: int) -> int:
    """折叠线对应的轮号 k = 起点早于 ``prune_upto`` 的轮数（未折叠为 0）。"""
    if prune_upto <= 0:
        return 0
    return sum(1 for s in round_starts(msgs) if s < prune_upto)


def fingerprint(msgs: list[dict], upto: int) -> str:
    """前 ``upto`` 条消息的指纹：role、tool_call_id、tool_calls(id+name)、
    正文（user 剥离时间注记，统一 strip）。"""
    h = hashlib.sha256()
    for m in msgs[:upto]:
        role = str(m.get('role') or '')
        content = _content_of(m)
        if role == 'user':
            content = _strip_marker(content)
        calls = []
        for call in m.get('tool_calls') or []:
            if isinstance(call, dict):
                fn = call.get('function') or {}
                calls.append([call.get('id'), fn.get('name')])
        h.update(json.dumps(
            [role, m.get('tool_call_id') or '', calls, content.strip()],
            ensure_ascii=False, separators=(',', ':'),
        ).encode('utf-8'))
        h.update(b'\n')
    return h.hexdigest()


def validate(state: CompactionState, msgs: list[dict]) -> bool:
    """折叠线是否仍对应当前历史。未折叠状态恒为有效。"""
    if not state.active:
        return True
    if len(msgs) < state.prune_upto:
        return False
    return fingerprint(msgs, state.prune_upto) == state.fingerprint


# ── 折叠（视图）──────────────────────────────────────────────────────

def _exit_code(content: str) -> int | None:
    """结果 JSON 里的 exit_code（shell_exec 系列把它放在末尾，output 在前，不能只看开头）。

    ``"exit_code"`` 带未转义引号的写法只可能是真正的键：输出文本里的同名字样在 JSON 里
    会被转义成 ``\\"exit_code\\"``，所以这个子串检查可以安全地跳过绝大多数结果。
    """
    if '"exit_code"' not in content:
        return None
    try:
        parsed = json.loads(content)
        code = parsed.get('exit_code') if isinstance(parsed, dict) else None
    except (TypeError, ValueError):
        match = _EXIT_TAIL.search(content[-200:])      # 被截断的 JSON：只看尾部
        code = int(match.group(1)) if match else None
    return code if isinstance(code, int) and not isinstance(code, bool) else None


def _result_ok(message: dict, content: str) -> bool | None:
    """工具结果的成败：优先看结果 JSON 的首键 ok（命令类再看 exit_code 是否为 0），
    其次看友好提示 tool_results 的 ok。"""
    match = _OK_HEAD.match(content[:200])
    if match:
        if match.group(1) != 'true':
            return False
        code = _exit_code(content)
        return code is None or code == 0
    flags = [
        r.get('ok') for r in (message.get('tool_results') or [])
        if isinstance(r, dict) and isinstance(r.get('ok'), bool)
    ]
    return all(flags) if flags else None


def fold_string(value: str) -> str:
    """折叠一个大字符串值：保留开头 ``ARG_KEEP_CHARS`` 个字符，后接带原长度的折叠标记。

    折叠结果远短于 ``FOLD_ARG_STR_MIN_CHARS``，所以对已折叠内容再次折叠是幂等的。
    """
    return f'{value[:ARG_KEEP_CHARS]}…{ARG_MARKER_PREFIX}{len(value)} 字符]'


def _fold_value(value: Any) -> tuple[Any, bool]:
    """递归折叠参数里的大字符串值；返回 ``(新值, 是否变化)``。"""
    if isinstance(value, str):
        if len(value) > FOLD_ARG_STR_MIN_CHARS:
            return fold_string(value), True
        return value, False
    if isinstance(value, list):
        items = [_fold_value(v) for v in value]
        if any(changed for _, changed in items):
            return [v for v, _ in items], True
        return value, False
    if isinstance(value, dict):
        items = {k: _fold_value(v) for k, v in value.items()}
        if any(changed for _, changed in items.values()):
            return {k: v for k, (v, _) in items.items()}, True
        return value, False
    return value, False


def fold_arguments(arguments: Any) -> Any:
    """折叠 tool_call 的 arguments（JSON 文本）里的大字符串值，结果仍是合法 JSON。

    没有可折叠内容 / 解析失败时原样返回同一个对象（保证视图逐字节稳定，且不会把
    半截 JSON 之类的异常数据改坏）。
    """
    if not isinstance(arguments, str) or len(arguments) <= FOLD_ARG_STR_MIN_CHARS:
        return arguments
    try:
        parsed = json.loads(arguments)
    except (TypeError, ValueError):
        return arguments
    folded, changed = _fold_value(parsed)
    if not changed:
        return arguments
    return json.dumps(folded, ensure_ascii=False, separators=(',', ':'))


def _fold_one(message: dict, index: int, last_user: int) -> tuple[dict, set[str]]:
    """折叠单条消息（该消息位于折叠线之前）。返回 ``(新消息, 折叠类别集合)``。

    类别 ∈ {'tool', 'args', 'reasoning'}。纯函数：结果只取决于消息本身、下标与最近
    user 下标，保证视图逐字节稳定（Prompt Cache）。
    """
    role = message.get('role')
    if role == 'tool':
        content = _content_of(message)
        if len(content) <= FOLD_RESULT_MIN_CHARS or content.startswith(_FOLDED_PREFIX):
            return message, set()
        folded = dict(message)
        folded['content'] = _RESULT_MARKS[_result_ok(message, content)]
        return folded, {'tool'}
    if role != 'assistant':
        return message, set()

    out = dict(message)
    kinds: set[str] = set()
    # 当前回合（最近 user 之后）的思考不动：工具循环里 API 要求回传
    if index < last_user and any(message.get(k) for k in _REASONING_KEYS):
        for key in _REASONING_KEYS:
            out.pop(key, None)
        kinds.add('reasoning')

    calls = message.get('tool_calls')
    if calls:
        new_calls, changed = [], False
        for call in calls:
            fn = call.get('function') if isinstance(call, dict) else None
            if isinstance(fn, dict):
                folded_args = fold_arguments(fn.get('arguments'))
                if folded_args != fn.get('arguments'):
                    call = {**call, 'function': {**fn, 'arguments': folded_args}}
                    changed = True
            new_calls.append(call)
        if changed:
            out['tool_calls'] = new_calls
            kinds.add('args')

    items = out.get('response_items')       # 仍存在 = 当前回合：同步改写 function_call 参数
    if isinstance(items, list) and items:
        new_items, changed = [], False
        for item in items:
            if isinstance(item, dict) and item.get('type') == 'function_call':
                folded_args = fold_arguments(item.get('arguments'))
                if folded_args != item.get('arguments'):
                    item = {**item, 'arguments': folded_args}
                    changed = True
            new_items.append(item)
        if changed:
            out['response_items'] = new_items
            kinds.add('args')

    return (out if kinds else message), kinds


def fold_view(messages: list[dict], prune_upto: int) -> list[dict]:
    """把「非 system 序号 < prune_upto」的消息折叠后返回新列表（不修改入参）。

    ``messages`` 可以夹带 system 消息（它们不计入序号，原样保留）。折叠生效时，
    结果里所有消息的 ``tool_results``（仅用于回放的友好提示）都被去掉，口径与
    ``to_list()`` 一致；它只在判定工具成败时被读取。
    """
    if prune_upto <= 0:
        return messages
    last_user = last_user_index(non_system(messages))
    out: list[dict] = []
    index = 0
    for message in messages:
        if message.get('role') == 'system':
            out.append(message)
            continue
        if index < prune_upto:
            message, _ = _fold_one(message, index, last_user)
        # tool_results / timing 仅用于持久化与回放，绝不能发给模型。
        if 'tool_results' in message or 'timing' in message:
            message = {
                k: v for k, v in message.items() if k not in ('tool_results', 'timing')
            }
        out.append(message)
        index += 1
    return out


def _chars(message: dict) -> int:
    total = len(_content_of(message))
    for key in _REASONING_KEYS:
        value = message.get(key)
        if value:
            total += len(value) if isinstance(value, str) else len(
                json.dumps(value, ensure_ascii=False)
            )
    if message.get('tool_calls'):
        total += len(json.dumps(message['tool_calls'], ensure_ascii=False))
    return total


def _reasoning_chars(message: dict) -> int:
    total = 0
    for key in _REASONING_KEYS:
        value = message.get(key)
        if value:
            total += len(value) if isinstance(value, str) else len(
                json.dumps(value, ensure_ascii=False)
            )
    return total


def _per_message_savings(msgs: list[dict]) -> list[tuple[int, set[str], int]]:
    """每条消息「若被折叠」可省的字符数：``(省的字符, 折叠类别, 其中思考字符)``。"""
    last_user = last_user_index(msgs)
    result = []
    for i, m in enumerate(msgs):
        folded, kinds = _fold_one(m, i, last_user)
        saved = max(0, _chars(m) - _chars(folded)) if kinds else 0
        reasoning = _reasoning_chars(m) if 'reasoning' in kinds else 0
        result.append((saved, kinds, reasoning))
    return result


# ── 大纲 / 描述 ──────────────────────────────────────────────────────

def _preview(message: dict) -> str:
    text = ' '.join(_strip_marker(_content_of(message)).split())
    return text[:PREVIEW_CHARS] + ('…' if len(text) > PREVIEW_CHARS else '')


def _round_end(msgs: list[dict], start: int) -> int:
    """第 start 条 assistant 所在轮的结束下标（不含）：到下一条 assistant / user 为止。"""
    end = start + 1
    while end < len(msgs) and msgs[end].get('role') not in ('assistant', 'user'):
        end += 1
    return end


def build_outline(msgs: list[dict]) -> dict[str, Any]:
    """供前端滑条使用的大纲：逐轮的可折叠量。

    ``foldable_chars`` 是字符数（不换算成 token：字符到 token 的比例随语言、代码、JSON
    差异很大，粗估会严重失真）；对 ``rounds[0..k)`` 求和与 ``describe`` 的统计口径一致。
    """
    starts = round_starts(msgs)
    savings = _per_message_savings(msgs)
    last_user = last_user_index(msgs)
    rounds = []
    preview = ''
    scan = 0
    for r, start in enumerate(starts):
        # 该轮之前最近的 user 消息作为「所属提问」预览
        while scan < start:
            if msgs[scan].get('role') == 'user':
                preview = _preview(msgs[scan])
            scan += 1
        end = _round_end(msgs, start)
        tools: list[str] = []
        calls = 0
        for call in msgs[start].get('tool_calls') or []:
            if isinstance(call, dict):
                calls += 1
                name = str((call.get('function') or {}).get('name') or '')
                if name and name not in tools:
                    tools.append(name)
        rounds.append({
            'round': r,
            'msg_index': start,
            'preview': preview,
            'tools': tools[:OUTLINE_TOOLS_MAX],
            'tool_calls': calls,
            'foldable_chars': sum(s for s, _, _ in savings[start:end]),
            'reasoning_chars': sum(x for _, _, x in savings[start:end]),
            'current_turn': start > last_user,
        })
    return {
        'total_rounds': len(starts),
        'rounds': rounds,
    }


def describe(state: CompactionState, msgs: list[dict]) -> dict[str, Any]:
    """折叠线对当前历史的实际效果统计（以 ``state`` 为准，不重新校验指纹）。"""
    starts = round_starts(msgs)
    total_before = sum(_chars(m) for m in msgs)
    folded_tools = folded_args = dropped_reasoning = saved = 0
    if state.active:
        for s, kinds, _ in _per_message_savings(msgs)[:state.prune_upto]:
            saved += s
            folded_tools += 'tool' in kinds
            folded_args += 'args' in kinds
            dropped_reasoning += 'reasoning' in kinds
    return {
        'active': state.active,
        'fold_before_round': fold_round_of(msgs, state.prune_upto) if state.active else 0,
        'prune_upto': state.prune_upto if state.active else 0,
        'total_rounds': len(starts),
        'folded_tool_outputs': folded_tools,
        'folded_arguments': folded_args,
        'dropped_reasoning': dropped_reasoning,
        'chars_before': total_before,
        'chars_after': total_before - saved,
        'created_at': state.created_at if state.active else None,
        'updated_at': state.updated_at if state.active else None,
    }


# ── 写入：设定 / 单调前进 ─────────────────────────────────────────────

def _commit(
    state: CompactionState, store: Any, conversation_id: str | None, seq: Any,
) -> None:
    save_state(store, conversation_id, state)
    if seq is not None:
        current = getattr(seq, 'compaction', None)
        if current is None:
            seq.set_compaction(state)
        else:
            current.copy_from(state)
    emit('compaction.state.changed', status='active' if state.active else 'cleared')


def apply(
    msgs: list[dict],
    fold_before_round: int,
    *,
    store: Any = None,
    conversation_id: str | None = None,
    seq: Any = None,
    now: float | None = None,
) -> CompactionState:
    """**设定**折叠线（用户滑条）。可前进也可后退；0 表示撤销。

    Raises:
        ValueError: ``fold_before_round`` 越界（不在 ``[0, 总轮数-1]``，无轮时只允许 0）。
    """
    starts = round_starts(msgs)
    if isinstance(fold_before_round, bool) or not isinstance(fold_before_round, int):
        raise ValueError('fold_before_round 必须是整数')
    max_k = max(0, len(starts) - 1)
    if fold_before_round < 0 or fold_before_round > max_k:
        raise ValueError(f'fold_before_round 越界：允许 0 – {max_k}（最后一轮受保护）')
    stamp = time.time() if now is None else now
    if fold_before_round == 0:
        state = CompactionState()
    else:
        prune_upto = starts[fold_before_round]
        previous = load_state(store, conversation_id)
        state = CompactionState(
            prune_upto, fingerprint(msgs, prune_upto),
            created_at=previous.created_at if previous.active and previous.created_at else stamp,
            updated_at=stamp,
        )
    _commit(state, store, conversation_id, seq)
    return state


def _saved_upto(savings: list[tuple[int, set[str], int]], upto: int) -> int:
    return sum(s for s, _, _ in savings[:upto])


def advance(
    msgs: list[dict],
    keep_rounds: int = DEFAULT_KEEP_ROUNDS,
    *,
    store: Any = None,
    conversation_id: str | None = None,
    seq: Any = None,
    current: CompactionState | None = None,
    now: float | None = None,
) -> tuple[CompactionState, bool]:
    """**单调前进**折叠线（模型工具）：保留最近 ``keep_rounds`` 轮原样（最后一轮算 1）。

    只会把折叠线往后推；已有折叠线更靠后（用户设定更激进）时保持不动；并且只有新增
    的折叠范围里确实有内容可省时才移动——否则视图不会变，移动只会白白改写前缀。
    返回 ``(状态, 是否发生了变化)``。

    Raises:
        ValueError: ``keep_rounds`` 不是 ≥ 1 的整数。
    """
    if isinstance(keep_rounds, bool) or not isinstance(keep_rounds, int) or keep_rounds < 1:
        raise ValueError('keep_rounds 必须是 ≥ 1 的整数')
    if current is None:
        current = getattr(seq, 'compaction', None) if seq is not None else None
    if current is None:
        current = load_state(store, conversation_id)
    starts = round_starts(msgs)
    target = len(starts) - keep_rounds
    if target <= 0:
        emit('compaction.advance.skipped', reason='not_enough_rounds')
        return current, False
    new_prune = starts[target]
    old_prune = current.prune_upto if current.active else 0
    if new_prune <= old_prune:
        emit('compaction.advance.skipped', reason='already_folded')
        return current, False
    savings = _per_message_savings(msgs)
    if _saved_upto(savings, new_prune) <= _saved_upto(savings, old_prune):
        emit('compaction.advance.skipped', reason='no_savings')
        return current, False
    state = apply(
        msgs, target, store=store, conversation_id=conversation_id, seq=seq, now=now,
    )
    return state, True


def clear(
    *, store: Any = None, conversation_id: str | None = None, seq: Any = None,
) -> CompactionState:
    """撤销折叠（回到原文视图）。"""
    state = CompactionState()
    _commit(state, store, conversation_id, seq)
    return state


def attach_validated(
    seq: Any, store: Any, conversation_id: str | None, msgs: list[dict],
) -> CompactionState:
    """主对话启动时挂载折叠线：读取 → 校验指纹 → 挂到 seq。

    指纹不一致（历史被编辑 / 截断）时**不改库**，仅本次运行按未折叠处理；
    用户重新设定折叠线即会覆盖。返回实际挂载的状态。
    """
    state = load_state(store, conversation_id)
    if state.active and not validate(state, msgs):
        emit('compaction.attach.skipped', level='WARNING', reason='history_mismatch')
        state = CompactionState()
    seq.set_compaction(state)
    return state
