"""模型请求边界的重试策略：错误分类、指数退避与协作取消。

**作用域严格限定在「一次上游 HTTP 请求」**：引擎只在模型请求边界调用本模块，
决定该次请求是否可以重发、等待多久。任何工具副作用、整段 ``run_agent``、
子任务都**不会**在这里重放——重试只针对模型流本身。

三条硬约束（与 docs/adr/0001 §11 一致）：

1. 只有明确临时性的故障才重试：网络断开 / 读超时 / 分块编码中断 / 429 /
   可恢复 5xx / 上游瞬态 code（server_error、overloaded…）/ 模型流没有正常
   完成事件。
2. 明确永久性的故障不自动重试：400 / 401 / 403 / 404 / 422 schema 错误 /
   上下文超限 / 未知模型 / 内容策略拒绝 / 输出长度上限截断。
   模型错误交给引擎保存人工恢复检查点；程序/记账异常仍立即失败，不得伪装。
   判定依据优先取上游给出的结构化 code，其次才是 HTTP 状态与错误文本。
3. 用户取消优先于一切：退避等待与后续请求都必须立刻中止，且**不能**被
   降级成一次普通失败（见 ``RunCancelled``）。

退避：无上游提示时走指数退避；HTTP Retry-After 保留现有上限。
Responses 流内明确的等待提示由引擎直接采用，不截短、不加抖动。
"""

from __future__ import annotations

import http.client
import json
import random
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

import requests

from client import (
    PERMANENT_ERROR_CODES,
    TRANSIENT_ERROR_CODES,
    ModelAPIError,
    ModelStreamIncomplete,
    ModelStreamStalled,
    RunCancelled,
    vendor_error_codes,
)

# 单个逻辑模型轮最多自动重试次数（首次请求失败后才开始计数）
MAX_RETRIES = 5
# 其中「流静默超时」（看门狗判停）的专用额度。与网络断开不同，这类故障多半是
# 上游事件通道（如思维链摘要服务）停滞而模型仍在计算：每次重试都意味着把已经
# 算出的思考作废再付一遍钱，所以只给一次机会，之后如实失败，不占满通用的 5 次。
MAX_STALL_RETRIES = 1
# 第 n 次重试的基础退避秒数
BASE_DELAYS = (1.0, 2.0, 4.0, 8.0, 16.0)
# 抖动比例（在基础退避之上叠加 [0, ratio*base) 的随机量）
JITTER_RATIO = 0.2
# 尊重上游 Retry-After，但不接受无上限的等待
RETRY_AFTER_CAP = 30.0

# HTTP 状态 → 是否临时性
RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 529})
# 明确永久性的状态（其余未知状态一律保守地判为不可重试）
FATAL_STATUS = frozenset({400, 401, 403, 404, 405, 409, 410, 413, 414, 415, 422, 451})

# 永久性错误的文本特征（不同上游措辞不同，命中任意一条即不重试）
_CONTEXT_OVERFLOW_MARKERS = (
    'context_length_exceeded', 'context length', 'maximum context',
    'too many tokens', 'reduce the length', 'prompt is too long',
    'input length and `max_tokens`', '上下文长度', '超出上下文', '上下文超限',
)
_SCHEMA_MARKERS = (
    # 注意：这里**不能**放裸 'schema'——它会把「上游 500 的错误正文里恰好
    # 提到 schema」这种真瞬态故障误判成永久错误而拒绝重试。只保留能唯一
    # 指向「请求不合法」的措辞。
    'invalid_request_error', 'invalid schema', 'invalid_schema',
    'unrecognized request argument', 'invalid_type', 'validation error',
    'missing required parameter', 'tool_use_failed', 'unsupported parameter',
)
_AUTH_MARKERS = (
    'invalid api key', 'incorrect api key', 'authentication', 'unauthorized',
    'permission denied', 'insufficient permissions', 'account is not active',
)
_UNKNOWN_MODEL_MARKERS = (
    'model_not_found', 'does not exist or you do not have access', '不是 responses 类型',
    '不是 completion 类型', '未登记', 'unknown model',
)

# 分类结果 code（同时作为注入给模型的 <error><code> 值）
CODE_NETWORK = 'network_disconnected'
CODE_TIMEOUT = 'network_timeout'
CODE_RATE_LIMITED = 'rate_limited'
CODE_UPSTREAM = 'upstream_unavailable'
CODE_STREAM_INCOMPLETE = 'stream_incomplete'
# 链路存活但事件流停滞（空闲看门狗判停），区别于网络断开 / 读超时
CODE_STREAM_STALLED = 'stream_stalled'
CODE_CANCELLED = 'cancelled'
CODE_CONTEXT_OVERFLOW = 'context_overflow'
CODE_SCHEMA = 'invalid_request'
CODE_AUTH = 'auth_failed'
CODE_REAUTH = 'oauth_reauth_required'
CODE_UNKNOWN_MODEL = 'unknown_model'
CODE_HTTP = 'http_error'
CODE_INTERNAL = 'internal_error'
# 上游明确的内容策略 / 安全拒绝，以及输出长度上限截断：都不是「网络抖动」
CODE_CONTENT_FILTER = 'content_filtered'
CODE_OUTPUT_LIMIT = 'output_limit_reached'

# 供应商 code 的细分归类（决定 RetryDecision.code，进而决定前端展示与
# 注入模型的 <error><code>）。表本身在 client 中维护，这里只做语义映射。
_VENDOR_AUTH_CODES = frozenset({
    'authentication_error', 'invalid_api_key', 'invalid_authentication',
    'permission_error', 'permission_denied', 'account_deactivated',
    'insufficient_quota', 'billing_hard_limit_reached', 'quota_exceeded',
    'subscription_sharing_usage_limit_exceeded',
})
_VENDOR_MODEL_CODES = frozenset({'model_not_found', 'unknown_model', 'model_terminated'})
_VENDOR_CONTEXT_CODES = frozenset({
    'context_length_exceeded', 'token_limit_exceeded', 'request_too_large',
    'string_above_max_length', 'string_too_long',
})
_VENDOR_OUTPUT_LIMIT_CODES = frozenset({'max_output_tokens', 'max_tokens'})
_VENDOR_CONTENT_FILTER_CODES = frozenset({
    'content_filter', 'content_policy_violation', 'output_content_filter',
    'moderation_blocked', 'prohibited_content', 'safety', 'refusal', 'jailbreak',
})
_VENDOR_RATE_LIMIT_CODES = frozenset({
    'rate_limit_error', 'rate_limit_exceeded', 'rate_limited',
    'too_many_requests', 'slow_down',
})
_VENDOR_TIMEOUT_CODES = frozenset({
    'timeout', 'request_timeout', 'deadline_exceeded', 'gateway_timeout',
})

# 「模型流传输层」异常：上游连接 / 协议层面的故障。与之相对的是本地程序
# 错误（记账、持久化、类型 bug），后者绝不能被当成「模型那边断了」。
TRANSPORT_EXCEPTIONS = (
    ModelAPIError,                       # 含 ModelStreamIncomplete
    requests.exceptions.RequestException,
    http.client.HTTPException,
    json.JSONDecodeError,
    OSError,                             # 含 ConnectionError / TimeoutError
)


def is_transport_error(exc: BaseException) -> bool:
    """是否为模型流传输层异常（而非本地程序错误）。"""
    return isinstance(exc, TRANSPORT_EXCEPTIONS)


# ``RunCancelled`` 定义在 client（模型请求在等响应头 / 等首字阶段也要能直接抛出）；
# 这里重新导出同一个类，``from server.model_retry import RunCancelled`` 保持可用。


class ModelRetryExhausted(RuntimeError):
    """模型请求在允许的重试次数内始终没有完成。

    携带最后一次失败的分类信息，供引擎产出可辨识的失败事件（不得伪造 finish）。
    """

    def __init__(
        self,
        message: str,
        *,
        attempts: int,
        code: str = CODE_INTERNAL,
        phase: str = 'unknown',
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(message)
        self.attempts = attempts
        self.code = code
        self.phase = phase
        self.cause = cause


class ModelRetryPending(ModelRetryExhausted):
    """仅模型/传输边界失败可触发的人工恢复检查点（不是失败终态）。"""


@dataclass(frozen=True)
class RetryDecision:
    """一次失败的分类结论。"""

    retryable: bool
    code: str
    reason: str
    retry_after: float | None = None

    def as_event_reason(self) -> str:
        return self.reason


def _text_of(exc: BaseException) -> str:
    return f'{type(exc).__name__}: {exc}'.lower()


def _hit(text: str, markers: tuple[str, ...]) -> bool:
    return any(marker.lower() in text for marker in markers)


def _short(exc: BaseException, limit: int = 240) -> str:
    """错误正文的脱敏短摘要（进前端事件与模型可见注记）。"""
    text = str(exc).strip() or type(exc).__name__
    text = ' '.join(text.split())
    return text[:limit] + ('…' if len(text) > limit else '')


def _vendor_permanent_decision(codes: set[str], exc: BaseException) -> RetryDecision:
    """上游明确给出永久性 code 时的分类结论。"""
    label = ' / '.join(sorted(codes))
    if codes & _VENDOR_AUTH_CODES:
        return RetryDecision(False, CODE_AUTH, f'鉴权或额度失败（{label}）：{_short(exc)}')
    if codes & _VENDOR_MODEL_CODES:
        return RetryDecision(False, CODE_UNKNOWN_MODEL, f'模型不可用（{label}）：{_short(exc)}')
    if codes & _VENDOR_CONTEXT_CODES:
        return RetryDecision(False, CODE_CONTEXT_OVERFLOW, f'上下文超限（{label}）：{_short(exc)}')
    if codes & _VENDOR_OUTPUT_LIMIT_CODES:
        return RetryDecision(
            False, CODE_OUTPUT_LIMIT,
            f'响应达到输出长度上限而中断（{label}）：{_short(exc)}',
        )
    if codes & _VENDOR_CONTENT_FILTER_CODES:
        return RetryDecision(
            False, CODE_CONTENT_FILTER,
            f'上游内容策略拒绝（{label}）：{_short(exc)}',
        )
    return RetryDecision(False, CODE_SCHEMA, f'上游明确拒绝请求（{label}）：{_short(exc)}')


def _vendor_transient_decision(
    codes: set[str], exc: BaseException, retry_after: float | None,
) -> RetryDecision:
    """上游明确给出瞬态 code 时的分类结论（没有 HTTP 状态也成立）。"""
    label = ' / '.join(sorted(codes))
    if codes & _VENDOR_RATE_LIMIT_CODES:
        return RetryDecision(True, CODE_RATE_LIMITED, f'上游限流（{label}）', retry_after)
    if codes & _VENDOR_TIMEOUT_CODES:
        return RetryDecision(True, CODE_TIMEOUT, f'上游超时（{label}）', retry_after)
    return RetryDecision(True, CODE_UPSTREAM, f'上游暂时不可用（{label}）', retry_after)


def classify_model_error(exc: BaseException) -> RetryDecision:
    """判断一次模型请求失败是否可以原地重试。

    判定顺序：

        取消 > 供应商结构化 code（永久优先于瞬态）> 永久性文本特征
        > HTTP 状态 > 异常类型 > 保守兜底（不重试）

    供应商 code 排在 HTTP 状态之前是刻意的：包在 5xx 里的 content_filter /
    invalid_request_error 是永久结论，按状态先判会白白重发 5 次；反过来，
    Responses 的 SSE ``overloaded_error`` 根本没有 HTTP 状态，只有按 code
    才判得出「可以重试」。未知错误一律**不重试**：宁可如实失败，也不拿
    用户的钱去赌。
    """
    if isinstance(exc, RunCancelled):
        return RetryDecision(False, CODE_CANCELLED, '用户已取消')
    if isinstance(exc, ModelAPIError) and exc.reauth_profile:
        return RetryDecision(False, CODE_REAUTH, _short(exc))

    text = _text_of(exc)
    status = getattr(exc, 'status', None)
    retry_after = getattr(exc, 'retry_after', None)
    if isinstance(retry_after, (int, float)) and retry_after >= 0:
        retry_after = float(retry_after)
    else:
        retry_after = None

    # 供应商结构化 code：最可靠的依据，优先于状态码与文本匹配
    codes = vendor_error_codes(getattr(exc, 'detail', None))
    permanent = codes & PERMANENT_ERROR_CODES
    if permanent:
        return _vendor_permanent_decision(permanent, exc)
    transient = codes & TRANSIENT_ERROR_CODES
    if transient:
        return _vendor_transient_decision(transient, exc, retry_after)

    # 看门狗判停：本地产生的异常，不含供应商 code / 状态；单独归类，让引擎
    # 能给它独立的重试额度（见 MAX_STALL_RETRIES），前端也能区分「静默」与「断网」
    if isinstance(exc, ModelStreamStalled):
        return RetryDecision(True, CODE_STREAM_STALLED, f'模型流静默超时：{_short(exc)}')

    # 永久性：即便包在 5xx 里也不该重试（重试只会重复烧钱）
    if _hit(text, _CONTEXT_OVERFLOW_MARKERS):
        return RetryDecision(False, CODE_CONTEXT_OVERFLOW, f'上下文超限：{_short(exc)}')
    if 'unmetered_context' in text:
        # 不自动删除加密上下文；交给用户决定继续、禁用回放或停止。
        return RetryDecision(False, CODE_SCHEMA, f'上游上下文不可续接：{_short(exc)}')
    if _hit(text, _AUTH_MARKERS) or status in (401, 403):
        return RetryDecision(False, CODE_AUTH, f'鉴权失败：{_short(exc)}')
    if _hit(text, _UNKNOWN_MODEL_MARKERS):
        return RetryDecision(False, CODE_UNKNOWN_MODEL, f'模型不可用：{_short(exc)}')
    # schema 判定必须排在状态码之前：上游把「请求不合法」包进 500/503 返回
    # 并不少见，先按状态判会让一条注定失败的请求被重发 5 次。
    if _hit(text, _SCHEMA_MARKERS):
        suffix = f'（HTTP {status}）' if status is not None else ''
        return RetryDecision(False, CODE_SCHEMA, f'请求不合法{suffix}：{_short(exc)}')

    if status is not None:
        if status in RETRYABLE_STATUS:
            code = CODE_RATE_LIMITED if status == 429 else CODE_UPSTREAM
            label = '上游限流' if status == 429 else '上游暂时不可用'
            return RetryDecision(True, code, f'{label}（HTTP {status}）', retry_after)
        if status in FATAL_STATUS:
            return RetryDecision(False, CODE_SCHEMA, f'请求被拒绝（HTTP {status}）：{_short(exc)}')
        return RetryDecision(False, CODE_HTTP, f'上游返回 HTTP {status}：{_short(exc)}')

    # 模型流没有正常完成：上游连接被中途关闭，属于典型的临时故障
    if isinstance(exc, ModelStreamIncomplete):
        return RetryDecision(True, CODE_STREAM_INCOMPLETE, f'模型流未正常结束：{_short(exc)}', retry_after)

    # requests / urllib3 / 标准库的网络类异常
    if isinstance(exc, requests.exceptions.SSLError):
        # 证书/TLS 配置问题重试同样失败，不浪费退避时间
        return RetryDecision(False, CODE_NETWORK, f'TLS 失败：{_short(exc)}')
    if isinstance(exc, (requests.exceptions.ReadTimeout, requests.exceptions.ConnectTimeout,
                        requests.exceptions.Timeout, TimeoutError)):
        return RetryDecision(True, CODE_TIMEOUT, f'上游读写超时：{_short(exc)}', retry_after)
    if isinstance(exc, (requests.exceptions.ConnectionError,
                        requests.exceptions.ChunkedEncodingError,
                        requests.exceptions.ContentDecodingError,
                        http.client.IncompleteRead,
                        ConnectionError, ConnectionResetError)):
        return RetryDecision(True, CODE_NETWORK, f'网络连接中断：{_short(exc)}', retry_after)
    if isinstance(exc, json.JSONDecodeError):
        # 流中途被截断会留下半截 SSE 数据行
        return RetryDecision(True, CODE_STREAM_INCOMPLETE, f'模型流数据损坏：{_short(exc)}', retry_after)
    if isinstance(exc, ModelAPIError):
        return RetryDecision(False, CODE_HTTP, f'上游请求失败：{_short(exc)}', retry_after)
    if isinstance(exc, OSError):
        return RetryDecision(True, CODE_NETWORK, f'网络 I/O 异常：{_short(exc)}', retry_after)

    return RetryDecision(False, CODE_INTERNAL, f'{type(exc).__name__}: {_short(exc)}')


def backoff_delay(
    attempt: int,
    retry_after: float | None = None,
    *,
    jitter: bool = True,
    rng: random.Random | None = None,
) -> float:
    """第 ``attempt`` 次重试（从 1 开始）前应等待的秒数。

    上游给出 ``Retry-After`` 时以其为准，但限制在 ``RETRY_AFTER_CAP`` 内；
    否则走 1/2/4/8/16 指数退避。两种情况都叠加少量抖动，避免同一时刻惊群。
    """
    index = min(max(int(attempt), 1), len(BASE_DELAYS)) - 1
    base = BASE_DELAYS[index]
    picker = rng or random
    if retry_after is not None:
        delay = min(max(float(retry_after), 0.0), RETRY_AFTER_CAP)
        spread = min(0.25, JITTER_RATIO * max(delay, 0.5))
    else:
        delay = base
        spread = JITTER_RATIO * base
    extra = picker.uniform(0.0, spread) if jitter and spread > 0 else 0.0
    return round(delay + extra, 3)


class _RetryWindow:
    def __init__(self, delay, cancel_event, manual):
        self.id = uuid.uuid4().hex
        self.retry_at = time.time() + delay
        self.deadline = time.monotonic() + delay
        self.cancel_event = cancel_event
        self.manual = manual
        self.wake = threading.Event()

    def is_set(self):
        return self.cancel_event is not None and self.cancel_event.is_set()

    def wait(self, timeout):
        # wake 是「立即重试」，不是取消。短轮询让取消也能及时打断等待。
        deadline = min(self.deadline, time.monotonic() + timeout)
        while not self.is_set() and not self.wake.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self.wake.wait(min(remaining, 0.1))
        return self.is_set()


class RetryControl:
    """一个后台执行段最多一个可手动唤醒的主模型等待。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._window = None

    @contextmanager
    def offer(self, window):
        with self._lock:
            self._window = window
        try:
            yield window
        finally:
            with self._lock:
                self._window = None

    def wake(self, retry_id):
        with self._lock:
            window = self._window
            if (window is None or window.id != retry_id or window.is_set()
                    or window.wake.is_set() or time.monotonic() >= window.deadline):
                return False
            window.wake.set()
            return True


_retry_control = ContextVar('model_retry_control', default=None)


@contextmanager
def use_retry_control(control):
    token = _retry_control.set(control)
    try:
        yield
    finally:
        _retry_control.reset(token)


@contextmanager
def retry_window(delay, cancel_event, *, main):
    control = _retry_control.get() if main and delay > 0 else None
    window = _RetryWindow(delay, cancel_event, manual=control is not None)
    if control is None:
        yield window
    else:
        with control.offer(window):
            yield window
def ensure_not_cancelled(cancel_event: threading.Event | None, where: str = '') -> None:
    """取消检查点：已取消则立刻抛 ``RunCancelled``。"""
    if cancel_event is not None and cancel_event.is_set():
        raise RunCancelled(f'用户已取消{("（" + where + "）") if where else ""}')


def sleep_for_retry(delay: float, cancel_event: threading.Event | None = None) -> None:
    """退避等待；用户取消时立即中断并抛 ``RunCancelled``。

    没有 cancel_event 时分片 sleep，保证 ``GeneratorExit`` / 进程退出不会被
    一次长 sleep 卡住。
    """
    ensure_not_cancelled(cancel_event, '退避前')
    if delay <= 0:
        return
    if cancel_event is not None:
        if cancel_event.wait(delay):
            raise RunCancelled('用户已取消（退避等待中）')
        return
    deadline = time.monotonic() + delay
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.5, remaining))


def error_note_xml(code: str, message: str) -> str:
    """模型可见的错误注记（docs/adr/0001 §11.1 约定格式）。

    只描述**已经发生**的事实：上一次请求中断、当前是一次全新请求。
    绝不声称供应商做了断点续传。
    """
    safe = ' '.join(str(message or '').split())[:500]
    return (
        '<error>\n'
        '  <source>model</source>\n'
        f'  <code>{code}</code>\n'
        f'  <message>{safe}</message>\n'
        '  <retry>automatic</retry>\n'
        '</error>'
    )
