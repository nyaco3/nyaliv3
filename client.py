import contextlib
import json
import math
import os
import queue
import socket
import threading
import time
import uuid
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone

import requests
from requests.adapters import BaseAdapter, HTTPAdapter

import media_files
import chatgpt_plan
from artifacts import original_image, replay_data_url
from image_policy import KIND_DUP, TIER_THUMB, ReplayCursor
from model_proxy import proxy_errors, proxy_kwargs
from model_sources import build_endpoint, get_default_model_source_store
from observability import bind, emit, network_call, snapshot
from reasoning_state import compatible as reasoning_compatible, origin_for


# ── 上游请求的超时与结构化错误 ──────────────────────────────────────
#
# 没有超时的 requests 调用会无限期阻塞（TCP 连接假死时尤其常见），后台
# worker 会被永久占住，用户既等不到输出也等不到失败。所有出站请求一律带
# (连接超时, 读超时)；流式请求的读超时是**相邻数据块之间**的最长间隔，
# 不是整段响应的总时长，因此长推理不会被误杀。
CONNECT_TIMEOUT = 15
READ_TIMEOUT = 300
REQUEST_TIMEOUT = (CONNECT_TIMEOUT, READ_TIMEOUT)


class RunCancelled(BaseException):
    """用户取消：必须穿透所有「子失败降级」逻辑，直接中止整个执行段。

    刻意继承 ``BaseException``：子代理失败处理、工具异常兜底等都写作
    ``except Exception``，取消绝不能被它们吞掉变成「子代理失败、主代理继续」。

    定义在 client 层，是为了让模型请求在「等响应头 / 等首字」阶段也能直接抛出它；
    ``server.model_retry`` 重新导出同一个类，对外导入路径不变。
    """


class ModelAPIError(RuntimeError):
    """上游模型 API 的结构化错误。

    继承 RuntimeError 以保持既有调用方的兼容（历史代码大量 ``except RuntimeError``）。
    额外携带重试判定所需的元信息：

        status:      HTTP 状态码（无响应时为 None）
        retry_after: 上游 Retry-After 换算出的秒数（无则 None）
        detail:      上游错误正文 / 结构化详情
        protocol:    'chat' | 'responses'
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        retry_after: float | None = None,
        detail=None,
        protocol: str | None = None,
        reauth_profile: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.detail = detail
        self.protocol = protocol
        self.reauth_profile = reauth_profile


class ModelStreamIncomplete(ModelAPIError):
    """模型流在收到正常完成事件之前就结束了。

    这类中断**必须**如实报错：旧实现遇到 Chat Completions 提前 EOF 时会伪造
    一个 ``finish_reason='stop'``，上层据此把半截回复当成完整回答提交，
    既丢失后续内容，也让重试逻辑完全失效。

        phase: 中断发生的位置，供引擎生成前端可辨识的标识
               'before_output'（还没有任何输出）/ 'partial_output'（已产出部分内容）
    """

    def __init__(self, message: str, *, phase: str = 'partial_output', **kwargs) -> None:
        super().__init__(message, **kwargs)
        self.phase = phase


class ModelStreamStalled(ModelStreamIncomplete):
    """流在若干秒内没有任何事件（空闲看门狗触发）。

    与「连接断了」不同：这里 TCP 链路本身是活的，只是上游没有吐出新事件。
    典型场景是推理模型的思维链摘要服务过载——摘要卡住，但真正的模型仍在思考，
    随后工具调用 / 正文照常到达。因此静默的**容忍时长取决于阶段**：

        in_reasoning=True   推理阶段（可能长时间无可见事件），用宽限档
        in_reasoning=False  已进入正文 / 工具参数输出，用严格档

    ``phase`` 刻意留空：由引擎按已累积的内容给出更细的阶段标识。
    """

    def __init__(
        self,
        message: str,
        *,
        idle_seconds: float,
        limit: float,
        in_reasoning: bool,
        **kwargs,
    ) -> None:
        super().__init__(message, **kwargs)
        self.phase = None
        self.idle_seconds = idle_seconds
        self.limit = limit
        self.in_reasoning = in_reasoning


# ── 流式空闲看门狗与传输层保活 ──────────────────────────────────────
#
# 为什么不能只靠 requests 的 read timeout：它衡量的是「socket 上相邻两次
# 读之间的静默」，把「上游/代理没有新事件」与「链路已死」混为一谈。思维链
# 摘要卡住时，请求被判死刑并整体重发，模型已经算出的思考全部作废、再计费一遍。
#
# 现在分三层，各管一件事：
#
#   1. TCP keepalive —— 只负责发现**链路已死**（对端消失、中间设备丢状态），
#      约 1~2 分钟内以 ConnectionError 暴露，与应用层静默时长无关；
#   2. 空闲看门狗 —— 只负责发现**事件流停滞**，按阶段分档：
#         推理阶段  STREAM_IDLE_REASONING（宽限档）
#         其余阶段  STREAM_IDLE_STRICT   （严格档，沿用历史 300s）
#   3. requests 自身的 read timeout —— 退化为兜底（略大于看门狗上限），
#      只用来保证读线程最终一定退出，不再承担判停职责。
#
# 阈值可用环境变量覆盖（秒）。
def _env_seconds(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, ''))
    except ValueError:
        return default
    return value if value > 0 else default


STREAM_IDLE_STRICT = _env_seconds('NYALIV3_STREAM_IDLE_STRICT', 300.0)
STREAM_IDLE_REASONING = _env_seconds('NYALIV3_STREAM_IDLE_REASONING', 1200.0)
# 看门狗轮询间隔：同时也是向引擎发出 ``_tick`` 内部事件（取消检查点）的节拍
STREAM_WATCHDOG_TICK = 1.0
# requests read timeout 兜底相对看门狗上限的余量
STREAM_BACKSTOP_MARGIN = 60.0
# TCP keepalive：空闲 60s 开始探测，每 20s 一次，3 次无应答判死（约 2 分钟）
TCP_KEEPALIVE_IDLE = 60
TCP_KEEPALIVE_INTERVAL = 20
TCP_KEEPALIVE_COUNT = 3

_keepalive_options_cache: list | None = None


def _keepalive_socket_options() -> list[tuple[int, int, int]]:
    """当前平台可用的 TCP keepalive socket 选项（逐项探测，不可用的丢弃）。

    urllib3 在建连时统一 setsockopt，任何一项失败都会让整个请求失败，
    所以不能凭 ``hasattr`` 假定平台支持——先在一次性 socket 上试一遍。
    """
    global _keepalive_options_cache
    if _keepalive_options_cache is not None:
        return _keepalive_options_cache
    wanted: list[tuple[int, int, int]] = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)]
    for name, value in (
        ('TCP_KEEPIDLE', TCP_KEEPALIVE_IDLE),
        ('TCP_KEEPALIVE', TCP_KEEPALIVE_IDLE),      # macOS 的空闲时长选项名
        ('TCP_KEEPINTVL', TCP_KEEPALIVE_INTERVAL),
        ('TCP_KEEPCNT', TCP_KEEPALIVE_COUNT),
    ):
        opt = getattr(socket, name, None)
        if opt is not None:
            wanted.append((socket.IPPROTO_TCP, opt, value))
    usable: list[tuple[int, int, int]] = []
    probe = None
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        for level, opt, value in wanted:
            try:
                probe.setsockopt(level, opt, value)
            except OSError:
                continue
            usable.append((level, opt, value))
    except OSError:
        usable = []
    finally:
        if probe is not None:
            probe.close()
    _keepalive_options_cache = usable
    return usable


class _KeepAliveAdapter(HTTPAdapter):
    """给直连与代理两类连接池统一加上 TCP keepalive。"""

    def _with_keepalive(self, kwargs: dict) -> dict:
        from urllib3.connection import HTTPConnection

        extra = _keepalive_socket_options()
        if extra:
            base = list(kwargs.get('socket_options') or HTTPConnection.default_socket_options)
            kwargs['socket_options'] = base + extra
        return kwargs

    def init_poolmanager(self, *args, **kwargs):
        return super().init_poolmanager(*args, **self._with_keepalive(kwargs))

    def proxy_manager_for(self, proxy, **proxy_kwargs):
        return super().proxy_manager_for(proxy, **self._with_keepalive(proxy_kwargs))


class _SharedPoolAdapter(BaseAdapter):
    """把请求转发给进程级共享连接池；会话关闭时不关闭连接池本身。

    每次模型请求仍使用一次性 Session（独立 cookie、按请求解析环境代理，收尾
    语义不变），但底层连接跨请求复用：Agent 每轮都要请求模型，复用省去每轮
    一次 TCP + TLS 握手。连接能否回池由 urllib3 判定——只有响应体读完的连接
    才会回池，被取消 / 判停 / 提前放弃的连接一律随 ``resp.close()`` 丢弃。
    """

    def __init__(self, pool: HTTPAdapter) -> None:
        super().__init__()
        self._pool = pool

    def send(self, request, **kwargs):
        return self._pool.send(request, **kwargs)

    def close(self) -> None:
        pass


_shared_pool: _KeepAliveAdapter | None = None
_shared_pool_lock = threading.Lock()


def _stream_session(*, shared=True) -> requests.Session:
    """一次性 Session；仅系统默认路径复用进程级连接池。"""
    global _shared_pool
    if shared:
        with _shared_pool_lock:
            if _shared_pool is None:
                # 并行子代理会同时向同一上游发流式请求，池容量按并发上限留足
                _shared_pool = _KeepAliveAdapter(pool_maxsize=32)
            adapter = _SharedPoolAdapter(_shared_pool)
    else:
        # HTTPAdapter.proxy_manager 以完整代理 URL 为键，不能让供应商凭据常驻共享池。
        adapter = _KeepAliveAdapter()
    session = requests.Session()
    session.mount('http://', adapter)
    session.mount('https://', adapter)
    return session


# 取消轮询间隔：等响应头 / 等首字期间，用户点「停止」后最迟这么久生效
CANCEL_POLL = 0.2

# 流正常收尾后，等待读线程读完剩余字节（直至 EOF）的上限。读到 EOF 的连接
# 才能干净地回到连接池；超时仍按原逻辑强制关闭，不影响结果。
STREAM_DRAIN_GRACE = 0.5


def _dispose_connection(resp, session) -> None:
    """尽力关闭一次已废弃的请求（响应 + 会话），任何异常都吞掉。"""
    if resp is not None:
        try:
            _force_close_connection(resp)
            resp.close()
        except Exception:       # noqa: BLE001
            pass
    try:
        session.close()
    except Exception:           # noqa: BLE001
        pass


def _post_cancellable(session, cancel_event, url, **kwargs):
    """可取消的流式 POST：返回响应头已到达的 ``resp``，或抛 ``RunCancelled``。

    ``requests`` 在响应头到达前没有任何取消入口，也拿不到底层 socket；因此把
    阻塞的 ``session.post`` 放进辅助线程，调用线程按 ``CANCEL_POLL`` 轮询取消。
    取消时调用线程**立刻**抛 ``RunCancelled``，辅助线程在请求返回（响应头到达 /
    连接失败）的第一时间接手关闭连接与会话，上游随即停止生成。

    成功返回时会话由调用方负责关闭；任何失败路径（取消 / 请求异常）都已在此关闭。
    """
    box: dict = {}
    done = threading.Event()
    lock = threading.Lock()
    state = {'abandoned': False}
    fields = snapshot()

    def connect() -> None:
        try:
            with bind(**fields):
                box['resp'] = network_call('model.stream', session.post, url, stream=True, **kwargs)
        except BaseException as exc:    # noqa: BLE001 —— 原样转交调用线程
            box['exc'] = exc
        with lock:
            done.set()
            orphan = state['abandoned']
        if orphan:
            _dispose_connection(box.get('resp'), session)

    threading.Thread(target=connect, name='model-stream-connect', daemon=True).start()
    while not done.wait(CANCEL_POLL):
        if cancel_event.is_set():
            with lock:
                if not done.is_set():
                    # 接力给辅助线程收尾，调用线程不再触碰这个会话
                    state['abandoned'] = True
                    raise RunCancelled('用户已取消（等待模型响应头）')
            break   # 恰好在此刻完成：走下面的统一收尾
    resp = box.get('resp')
    if cancel_event.is_set():
        _dispose_connection(resp, session)
        raise RunCancelled('用户已取消（等待模型响应头）')
    if 'exc' in box:
        _dispose_connection(None, session)
        raise box['exc']
    return resp


def _check_proxy_auth(resp, cfg):
    # 普通 HTTP 代理可能直接返回 407 而非抛 ProxyError；不要透传其认证页。
    if resp.status_code == 407 and proxy_kwargs(cfg):
        protocol = 'responses' if cfg.get('api_type') == 'responses' else 'chat'
        raise ModelAPIError('代理认证失败（HTTP 407）', status=407, protocol=protocol)


@contextlib.contextmanager
def _open_stream(
    url: str, *, headers: dict, json=None, data=None, timeout, cancel_event=None, allow_redirects=True,
    cfg=None,
):
    """发起流式 POST 并在退出时关闭响应与会话（带 TCP keepalive）。

    所有模型流式请求统一走这里；测试通过替换本函数注入假响应。

    传入 ``cancel_event`` 时，等待响应头的阶段也可被取消（抛 ``RunCancelled``）；
    不传则保持原有的同步阻塞行为。
    """
    if cfg is None:
        cfg = {}
    with proxy_errors(cfg):
        transport = proxy_kwargs(cfg)
        session = _stream_session(shared=False) if transport else _stream_session()
        if cancel_event is None:
            try:
                with network_call('model.stream', session.post,
                    url, json=json, data=data, headers=headers, stream=True, timeout=timeout,
                    allow_redirects=allow_redirects, **transport,
                ) as resp:
                    _check_proxy_auth(resp, cfg)
                    yield resp
            finally:
                session.close()
            return
        # 失败路径（取消 / 请求异常）的会话收尾由 _post_cancellable 负责
        resp = _post_cancellable(
            session, cancel_event, url, allow_redirects=allow_redirects,
            json=json, data=data, headers=headers, timeout=timeout, **transport,
        )
        try:
            with resp:
                _check_proxy_auth(resp, cfg)
                yield resp
        finally:
            session.close()


def _stream_timeout(thinking: bool) -> tuple[float, float]:
    """流式请求的 (连接超时, 读超时兜底)：兜底必须大于看门狗的最大档位。"""
    ceiling = max(STREAM_IDLE_STRICT, STREAM_IDLE_REASONING if thinking else 0.0)
    return (CONNECT_TIMEOUT, ceiling + STREAM_BACKSTOP_MARGIN)


def _force_close_connection(resp) -> None:
    """尽力 shutdown 底层 socket，让阻塞在读上的读线程立刻返回、上游停止生成。

    只在看门狗判停 / 消费方提前退出时调用；纯尽力而为，任何异常都吞掉
    （这里碰的是 requests/urllib3 的内部结构，版本之间并不稳定）。
    """
    try:
        sock = resp.raw._fp.fp.raw._sock    # noqa: SLF001
        sock.shutdown(socket.SHUT_RDWR)
    except Exception:       # noqa: BLE001
        pass


def _iter_stream_lines(resp, idle_limit, *, protocol: str, cancel_event=None, stream_done=None):
    """逐行读取流式响应，并按阶段监控空闲时长。

    ``stream_done`` 返回协议层是否已确认完整响应（finish_reason / response.completed）。
    消费方在完整响应后退出时会短暂排空剩余字节，让连接回池复用；其余提前退出
    （取消 / 判停 / 异常）仍立即强制关闭连接。

    读线程负责阻塞式 ``iter_lines``，本生成器在主线程里以 ``STREAM_WATCHDOG_TICK``
    轮询队列：

        - 有新行 → yield 该行（bytes）
        - 暂无数据且未超限 → yield ``None``（调用方转成 ``_tick`` 内部事件，
          引擎借此在静默期间也能响应用户取消）
        - 静默超过 ``idle_limit()`` 给出的上限 → 抛 ``ModelStreamStalled``

    ``idle_limit`` 返回 ``(上限秒数, 是否推理阶段)``，每次轮询重新取值，
    因此阶段切换（推理结束、开始输出正文）立刻生效。

    传入 ``cancel_event`` 时，静默期内以 ``CANCEL_POLL`` 的节拍直接检查取消：
    置位即抛 ``RunCancelled``，并经下方 ``finally`` 强制 shutdown socket，
    不再等引擎下一次 ``_tick``（心跳节拍仍保持 ``STREAM_WATCHDOG_TICK``）。
    """
    lines: queue.Queue = queue.Queue(maxsize=256)
    stop = threading.Event()

    def put(entry) -> bool:
        while not stop.is_set():
            try:
                lines.put(entry, timeout=0.5)
                return True
            except queue.Full:
                continue
        return False

    def reader() -> None:
        try:
            for line in resp.iter_lines():
                if not put(('line', line)):
                    return
            put(('eof', None))
        except BaseException as exc:    # noqa: BLE001 —— 原样转交主线程
            put(('error', exc))

    thread = threading.Thread(target=reader, name='model-stream-reader', daemon=True)
    thread.start()
    last = time.monotonic()
    poll = STREAM_WATCHDOG_TICK if cancel_event is None else min(STREAM_WATCHDOG_TICK, CANCEL_POLL)
    next_tick = last + STREAM_WATCHDOG_TICK
    try:
        while True:
            try:
                kind, value = lines.get(timeout=poll)
            except queue.Empty:
                if cancel_event is not None and cancel_event.is_set():
                    raise RunCancelled('用户已取消（等待模型输出）')
                now = time.monotonic()
                idle = now - last
                limit, in_reasoning = idle_limit()
                if idle >= limit:
                    where = '推理' if in_reasoning else '输出'
                    raise ModelStreamStalled(
                        f'模型流在{where}阶段静默 {idle:.0f}s 无任何事件'
                        f'（上限 {limit:.0f}s）',
                        idle_seconds=idle, limit=limit, in_reasoning=in_reasoning,
                        protocol=protocol,
                    )
                if cancel_event is None or now >= next_tick:
                    # 带取消轮询时 poll 比心跳更密，心跳仍按原节拍发出
                    next_tick = now + STREAM_WATCHDOG_TICK
                    yield None
                continue
            last = time.monotonic()
            if kind == 'line':
                yield value
            elif kind == 'eof':
                return
            else:
                raise value
    finally:
        if thread.is_alive() and stream_done is not None and stream_done():
            # 协议层已确认完整响应、消费方随即退出：短暂排空剩余字节（尾部 usage、
            # [DONE]、chunked 结束标记），读线程读到 EOF 后连接即可回池复用。
            deadline = time.monotonic() + STREAM_DRAIN_GRACE
            while thread.is_alive() and time.monotonic() < deadline:
                try:
                    lines.get(timeout=0.05)
                except queue.Empty:
                    pass
        stop.set()
        # 仍在运行说明是看门狗判停 / 消费方提前退出：先 shutdown 唤醒阻塞的读
        if thread.is_alive():
            _force_close_connection(resp)


# ── 供应商结构化错误标识：瞬态 vs 永久 ──────────────────────────────
#
# 重试判定必须基于上游**明确给出的** code / type / incomplete reason：
#
#   - 只看 HTTP 状态不够：同一个 5xx 里可能包着内容审查拒绝或 schema 错误，
#     重发 5 次只是把同一笔钱烧 5 遍；
#   - Responses 的 SSE ``type="error"`` 事件压根没有 HTTP 状态，但它的
#     ``overloaded_error`` / ``server_error`` 是货真价实的瞬态故障；
#   - 泛化关键词匹配（'error'、'failed'、裸 'schema'）会把两类错误搅在一起，
#     因此这里只认具体 code，通用占位一律忽略（``_GENERIC_ERROR_CODES``）。
#
# 表由 client 持有（model_retry 单向依赖 client），适配器与重试策略共用同一份。
TRANSIENT_ERROR_CODES = frozenset({
    'server_error', 'internal_server_error', 'internal_error', 'api_error',
    'overloaded', 'overloaded_error', 'engine_overloaded', 'model_overloaded', 'server_is_overloaded',
    'service_unavailable', 'temporarily_unavailable', 'capacity_exceeded',
    'subscription_sharing_usage_unavailable',
    'upstream_error', 'bad_gateway', 'gateway_timeout',
    'timeout', 'request_timeout', 'deadline_exceeded',
    'rate_limit_error', 'rate_limit_exceeded', 'rate_limited',
    'too_many_requests', 'slow_down',
    'connection_error', 'connection_reset',
})
PERMANENT_ERROR_CODES = frozenset({
    # 请求本身不合法：重发只会得到同一个拒绝
    'invalid_request_error', 'invalid_request', 'invalid_prompt', 'invalid_value',
    'invalid_schema', 'invalid_type', 'invalid_tool', 'invalid_parameter',
    'unknown_parameter', 'unsupported_parameter', 'unsupported_value',
    'missing_required_parameter', 'tool_use_failed', 'not_found_error',
    # 鉴权 / 额度
    'authentication_error', 'invalid_api_key', 'invalid_authentication',
    'permission_error', 'permission_denied', 'account_deactivated',
    'insufficient_quota', 'billing_hard_limit_reached', 'quota_exceeded',
    'subscription_sharing_usage_limit_exceeded',
    # 模型不可用
    'model_not_found', 'unknown_model', 'model_terminated',
    # 长度限制（输入超限 / 输出被截断）：同一请求重发结果相同
    'context_length_exceeded', 'token_limit_exceeded', 'request_too_large',
    'string_above_max_length', 'string_too_long',
    'max_output_tokens', 'max_tokens',
    # 内容策略 / 安全拒绝：重试既无意义也不诚实
    'content_filter', 'content_policy_violation', 'output_content_filter',
    'moderation_blocked', 'prohibited_content', 'safety', 'refusal', 'jailbreak',
})
# 通用占位值：出现在 type/code 上不携带任何分类信息，必须忽略
_GENERIC_ERROR_CODES = frozenset({
    '', 'error', 'failed', 'incomplete', 'none', 'null', 'unknown', 'unknown_error',
})
# 上游错误结构里携带分类信息的字段名
_ERROR_CODE_FIELDS = ('code', 'type', 'error_type', 'reason')


def vendor_error_codes(detail, _depth: int = 0) -> set[str]:
    """从上游错误结构中提取具体的 code / type / reason 标识（小写）。

    ``detail`` 可以是 dict（Responses 事件 / OpenAI error 对象）、list，或
    Chat Completions 的原始响应文本（尝试按 JSON 解析一次）。只收集
    ``_ERROR_CODE_FIELDS`` 字段上的具体值，通用占位（'error'/'failed'…）丢弃。
    """
    codes: set[str] = set()
    if detail is None or _depth > 4:
        return codes
    if isinstance(detail, str):
        if _depth > 0:
            return codes
        text = detail.strip()
        if not text.startswith('{') and not text.startswith('['):
            return codes
        try:
            return vendor_error_codes(json.loads(text), 1)
        except (ValueError, TypeError):
            return codes
    if isinstance(detail, dict):
        for key, value in detail.items():
            if key in _ERROR_CODE_FIELDS and isinstance(value, str):
                token = value.strip().lower()
                if token and token not in _GENERIC_ERROR_CODES:
                    codes.add(token)
            elif isinstance(value, (dict, list)):
                codes |= vendor_error_codes(value, _depth + 1)
        return codes
    if isinstance(detail, list):
        for value in detail[:20]:
            codes |= vendor_error_codes(value, _depth + 1)
    return codes


def vendor_failure_is_permanent(detail) -> bool:
    """上游是否明确给出了**永久性**失败原因（据此禁止重试）。"""
    return bool(vendor_error_codes(detail) & PERMANENT_ERROR_CODES)


def _stream_retry_after(detail: dict) -> float | None:
    """Responses 的 SSE 错误可能在 JSON 内携带独立于 HTTP 的 headers。"""
    objects = [detail]
    response = detail.get('response')
    if isinstance(response, dict):
        objects.append(response)
    for item in tuple(objects):
        if isinstance(item.get('error'), dict):
            objects.append(item['error'])
    headers = {}
    for item in objects:
        if isinstance(item.get('headers'), dict):
            headers.update((key.lower(), value) for key, value in item['headers'].items())
    for name, divisor in (('retry-after-ms', 1000), ('retry-after', 1)):
        raw = headers.get(name)
        if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
            continue
        try:
            seconds = float(raw) / divisor
        except (ValueError, OverflowError):
            if name == 'retry-after' and isinstance(raw, str):
                try:
                    when = parsedate_to_datetime(raw.strip())
                    if when.tzinfo is None:
                        when = when.replace(tzinfo=timezone.utc)
                    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
                except (TypeError, ValueError, OverflowError, AttributeError):
                    pass
            continue
        if 0 <= seconds <= threading.TIMEOUT_MAX and math.isfinite(seconds):
            return seconds
    return None
def _retry_after_seconds(resp) -> float | None:
    """解析 Retry-After 响应头（秒数或 HTTP-date），失败返回 None。"""
    raw = None
    try:
        raw = (resp.headers or {}).get('Retry-After')
    except Exception:
        return None
    if not raw:
        return None
    text = str(raw).strip()
    try:
        return max(0.0, float(text))
    except (TypeError, ValueError):
        pass
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


# 原生档位直传；Ultra 在请求边界翻译为原生档位并附加推理指引。
NATIVE_EFFORTS = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')
ULTRA_EFFORT = 'ultra'
EFFORT_LEVELS = NATIVE_EFFORTS + (ULTRA_EFFORT,)
ULTRA_REASONING_GUIDE = (
    '## Ultra 推理指引\n'
    '用户主动选择了 Ultra，愿意为更可靠的结论投入更多推理预算。'
    '不要把尽快作答或节省 Token 当作目标，也不要找到第一个可行答案就收尾。'
    '充分使用本次可用的思考预算：检验关键假设，比较有实质差异的方案，主动寻找能推翻初步结论的反例。'
    '保持在用户要求的范围内。当进一步推理不太可能改变结论或交付结果时，直接作答。'
    '最终回复给出结论、必要依据和重要的不确定性，不必展示内部推理过程。'
)
# 旧五档键中与新键不冲突的两个别名。
LEGACY_EFFORT_ALIASES = {'fast': 'none', 'turbo': 'low'}


def normalize_effort(effort):
    """把旧五档键（fast/turbo）规整为新键；非字符串/未知值原样返回，由调用方校验。"""
    if isinstance(effort, str):
        return LEGACY_EFFORT_ALIASES.get(effort, effort)
    return effort


def resolve_effort_thinking(model: str, effort: str, thinking: bool) -> tuple[str, bool]:
    """产品档位 → 原生 effort 与思考开关；通用 completion 不下发这两个字段。"""
    effort = normalize_effort(effort)
    if effort not in EFFORT_LEVELS:
        raise ValueError(f'未知思考强度：{effort!r}')
    cfg = model_config(model)  # 未知模型明确报错
    if effort == 'none':
        return 'none', False
    if effort == ULTRA_EFFORT:
        return ('max' if cfg['api_type'] == 'responses' else 'xhigh'), True
    return effort, thinking


def model_config(model: str) -> dict:
    """从 SQLite 读取模型配置；未知模型明确报错，不再静默回退。"""
    return get_default_model_source_store().require(model)


def registered_models(*, public: bool = False) -> list[dict]:
    """返回当前持久化模型源列表。"""
    return get_default_model_source_store().list(public=public)


def reasoning_effort_for(model: str, product_effort: str) -> str:
    """产品档位 → 请求使用的原生 reasoning.effort。"""
    return resolve_effort_thinking(model, product_effort, True)[0]


def is_chatgpt(cfg):
    return str(cfg.get('provider', '')).startswith('chatgpt:')


def _chatgpt_payload(payload):
    # SIWC accepts only streamed, stateless Responses with namespaced local tools.
    body = {k: payload[k] for k in ('model', 'reasoning', 'include', 'text', 'prompt_cache_key')
            if k in payload}
    inputs = []
    for raw in payload['input']:
        item = dict(raw)
        if item.get('role') == 'system':
            item['role'] = 'developer'
        if item.get('type') == 'function_call':
            item['namespace'] = 'nyaliv3'
        inputs.append(item)
    if payload.get('tools'):
        body['tools'] = [{'type': 'namespace', 'name': 'nyaliv3',
                          'description': 'Local nyaliv3 agent tools', 'tools': payload['tools']}]
    return dict(body, input=inputs, stream=True, store=False)


def _plan_observe(cfg, request_headers, **data):
    chatgpt_plan.observe(cfg['provider'], request_headers['Authorization'].removeprefix('Bearer '), **data)


def _plan_error(cfg, headers, resp, event=None):
    # Never put arbitrary upstream messages, user input or HTTP headers into diagnostics.
    from chatgpt_oauth import note_access_error
    status = resp.status_code if event is None else None
    info = chatgpt_plan.diagnostics(resp.text[:8192] if event is None else event, resp.headers)
    code = info.get('code', '')
    normalized = code.replace('subscription_sharing_v2_', 'subscription_sharing_')
    # diagnostics 只限制了字符集，未知上游 code 仍可能包含原文或身份信息。
    emit('model.plan.failed', level='WARNING', kind='http' if event is None else 'stream',
         error_code=normalized if normalized in chatgpt_plan.MESSAGES else 'unknown')
    if normalized == chatgpt_plan.LIMIT:
        _plan_observe(cfg, headers, limit=True)
    if status == 401 or event is not None:
        note_access_error(cfg['provider'], headers['Authorization'].removeprefix('Bearer '), code)
    if normalized in chatgpt_plan.TEMPORARY:
        info['type'] = 'service_unavailable'
    elif normalized in chatgpt_plan.MESSAGES and normalized != chatgpt_plan.LIMIT:
        info['type'] = 'permission_denied' if status in (401, 403) else 'invalid_request'
    elif status in (401, 403):
        info['type'] = 'permission_denied'
    message = chatgpt_plan.explain(info, status)
    if status:
        message += f' (HTTP {status})'
    raise _responses_runtime_error(message, info, status=status, retry_after=_retry_after_seconds(resp))


def chatgpt_auxiliary(cfg, messages, text_format=None):
    """Collect a bounded streaming response for title generation or tool approval."""
    payload = {'model': cfg['api_model'], 'input': messages}
    if text_format:
        payload['text'] = {'format': text_format}
    headers = _auth_headers(cfg, 'text/event-stream')
    deadline = time.monotonic() + 25
    size = 0
    with _open_stream(build_endpoint(cfg['endpoint'], 'responses'), headers=headers, cfg=cfg,
                      json=_chatgpt_payload(payload), timeout=(5, 20), allow_redirects=False) as resp:
        _plan_observe(cfg, headers, headers=resp.headers)
        if resp.status_code != 200:
            _plan_error(cfg, headers, resp)
        for line in resp.iter_lines():
            size += len(line)
            if size > 262144 or time.monotonic() > deadline:
                raise ValueError('ChatGPT 辅助请求超出限制')
            if not line.startswith(b'data:'):
                continue
            data = line[5:].strip()
            if data == b'[DONE]':
                break
            event = json.loads(data)
            if event.get('type') == 'codex.rate_limits':
                _plan_observe(cfg, headers, event=event)
            if event.get('type') == 'response.completed':
                return event['response']
            if event.get('type') in ('response.failed', 'response.incomplete', 'error'):
                _plan_error(cfg, headers, resp, event)
    raise ValueError('ChatGPT 辅助请求未完成')


def _auth_headers(cfg: dict, accept: str) -> dict[str, str]:
    headers = {'Content-Type': 'application/json', 'Accept': accept}
    if is_chatgpt(cfg):
        from chatgpt_oauth import (RESOURCE, access_token, ConnectionNotSent, OAuthError,
                                   ReauthRequired, VerificationUnavailable)
        if (cfg['endpoint'] != RESOURCE or cfg['api_type'] != 'responses'
                or cfg.get('api_key') or accept != 'text/event-stream'):
            raise ValueError('ChatGPT 套餐仅允许官方流式 Responses 请求')
        try:
            headers['Authorization'] = 'Bearer ' + access_token(cfg['provider'], cfg=cfg)
        except ConnectionNotSent as exc:
            raise requests.ConnectionError(str(exc)) from exc
        except ReauthRequired as exc:
            raise ModelAPIError(str(exc), protocol='responses',
                                reauth_profile=cfg['provider'].split(':')[1]) from exc
        except VerificationUnavailable as exc:
            raise ModelAPIError(str(exc), status=503, protocol='responses') from exc
        except OAuthError as exc:
            raise ModelAPIError(str(exc), status=getattr(exc, 'status', None), protocol='responses') from exc
    elif cfg.get('api_key'):
        headers['Authorization'] = 'Bearer ' + cfg['api_key']
    return headers


def endpoint_for(model: str, *, cfg=None) -> tuple[str, dict]:
    """按模型返回用户登记的完整 Chat Completions endpoint 与请求头。"""
    if cfg is None:
        cfg = model_config(model)
    if cfg['api_type'] != 'completion':
        raise RuntimeError(f'模型 {model} 不是 completion 类型')
    return build_endpoint(cfg['endpoint'], 'completion'), _auth_headers(cfg, 'application/json')


def model_context(model: str) -> int:
    """模型最大上下文长度（tokens）。"""
    return int(model_config(model)['context'])


def api_model_for(model: str, *, cfg=None) -> str:
    """本地模型 ID → 发送给上游的真实模型名。"""
    return (model_config(model) if cfg is None else cfg)['api_model']

_IMAGE_REPLAY_PROMPT = 'read_image 返回的图片，请直接查看并继续处理原工具调用请求。'
_IMAGE_THUMB_PROMPT = (
    'read_image 返回的图片（历史缩略版，为控制上下文体积已缩小；'
    '若需要细节请重新调用 read_image 读取原图）。请直接查看并继续处理原工具调用请求。'
)


def _image_unavailable_text(image, exc):
    """历史图片失效时的占位文本，同时告知模型可通过重新读取自行恢复。"""
    label = str(image.get('label') or image.get('path') or '未知图片')
    return (
        f'[历史图片已失效，无法重新发送：{label}（{exc}）。'
        '该图片内容不在本次上下文中；若后续仍需查看，请重新调用 read_image 读取其原始路径。]'
    )


def _image_duplicate_text(image):
    """同一张图（内容哈希相同）重复读取时的占位文本。"""
    label = str(image.get('label') or image.get('path') or '未知图片')
    return f'[该图片与上文已读取的图片内容相同，已省略重复发送：{label}。请参照上文对应的图片。]'


def _replay_image_entries(images, cursor, cfg=None):
    """折叠区始终内联缩略图，其他图片优先使用原图的 Files API 引用。"""
    entries = []
    for image in images:
        kind = cursor.decide(image)
        if kind == KIND_DUP:
            entries.append(('text', _image_duplicate_text(image)))
            continue
        upload = kind != TIER_THUMB and cfg and cfg.get('supports_file_api')
        try:
            value = original_image(image) if upload else replay_data_url(image, kind)
        except Exception as exc:
            # 已失效的本地文件不能锁死整个会话；网络失败则必须显式上报。
            emit('media.replay.unavailable', level='WARNING', exc=exc, reason='local_read')
            entries.append(('text', _image_unavailable_text(image, exc)))
            continue
        if upload:
            value = media_files.file_id(cfg, *value)
        if kind == TIER_THUMB:
            entries.append(('thumb', value))
        else:
            cursor.mark_full(image)
            entries.append(('file' if upload else 'image', value))
    return entries


def _model_messages(message_seq, *, ultra=False):
    """发给模型的消息视图：优先 ``to_model_list()``（已按上下文折叠线折叠旧工具输出
    与旧思考，见 compaction.py）；不具备该方法的鸭子类型对象回退 ``to_list()``。"""
    from message_format import model_user_messages
    from tool_result_text import model_tool_messages
    view = getattr(message_seq, 'to_model_list', None)
    if callable(view):
        messages = view()
    else:
        messages = model_user_messages(message_seq.to_list(), raw_text=True)
    messages = model_tool_messages(messages)
    if ultra:
        for message in messages:
            if message.get('role') == 'system':
                content = message.get('content') or ''
                message['content'] = content + '\n\n' + ULTRA_REASONING_GUIDE
                break
        else:
            messages.insert(0, {'role': 'system', 'content': ULTRA_REASONING_GUIDE})
    # 规范模型视图统计；不含 HTTP JSON 转义或图片 base64 传输开销。
    if getattr(message_seq, '_context_usage_consumer', None) is not None:
        from server.context_usage import record
        context = []
        cfg = getattr(message_seq, '_context_model_config', {})
        origin = getattr(message_seq, '_context_target_origin', None)
        for raw in messages:
            item = dict(raw)
            if cfg.get('api_type') != 'responses' or not reasoning_compatible(item.get('response_origin'), origin):
                item.pop('response_items', None)
            if cfg.get('api_type') == 'responses':
                item.pop('reasoning_content', None)
            if not cfg.get('supports_vision', True):
                item.pop('image_inputs', None)
            context.append(item)
        record(message_seq, context, getattr(message_seq, '_context_tools', None))
    return messages


# 内部角色（如子代理过程 role='subagent'）仅用于持久化 / 前端回放，
# 模型 API 不识别自定义角色，发送前必须过滤。
def api_messages(message_seq, include_images=True, *, ultra=False):
    messages = []
    deferred_tool_images = []
    cursor = ReplayCursor()

    def append_images(images):
        for kind, value in _replay_image_entries(images, cursor):
            if kind == 'text':
                messages.append({'role': 'user', 'content': value})
                continue
            messages.append({
                'role': 'user',
                'content': [
                    {
                        'type': 'text',
                        'text': _IMAGE_THUMB_PROMPT if kind == 'thumb' else _IMAGE_REPLAY_PROMPT,
                    },
                    {'type': 'image_url', 'image_url': {'url': value}},
                ],
            })

    for raw in _model_messages(message_seq, ultra=ultra):
        if raw.get('role') == 'subagent':
            continue
        message = dict(raw)
        # 内部回放状态与展示字段不能成为 Chat Completions 消息字段。
        for field in ('response_items', 'response_origin', 'reasoning_summary',
                      'image_outputs', 'timing', 'tool_results', 'user_meta', '_audio_ids'):
            message.pop(field, None)
        images = message.pop('image_inputs', None) or []
        role = message.get('role')
        if raw.get('_audio_ids'):
            message['content'] += '\n[当前模型不支持原生音频，未发送音频数据。]'
        # 同一 assistant 轮的全部 tool 结果必须连续紧随 tool_calls；若在中间
        # 插入 user(image)，Anthropic 等上游会判定后续 tool_result 未紧邻而拒绝。
        if role != 'tool' and deferred_tool_images:
            append_images(deferred_tool_images)
            deferred_tool_images.clear()
        messages.append(message)
        if not include_images:
            continue
        if role == 'tool':
            deferred_tool_images.extend(images)
        else:
            append_images(images)
    if include_images and deferred_tool_images:
        append_images(deferred_tool_images)
    return messages

def completions(message_seq, tools=None, model=None):
	# 会话中断（挂起未答 / 工具执行 OOM、中断 / 客户端断开）时，历史中可能
	# 残留未闭合的 tool_calls，直接请求模型 API 会返回 400：先补全响应再发送。
	message_seq.repair_unanswered_tool_calls()
	cfg = model_config(model)
	payload = json.dumps({
	  "messages": api_messages(
		message_seq,
		include_images=bool(cfg.get('supports_vision', True)),
	  ),
	  "model": cfg['api_model'],
	  "thinking": {
	    "type": "enabled"
	  },
	  "reasoning_effort": "high",
	  "response_format": {
	    "type": "text"
	  },
	  "stop": None,
	  "stream": False,
	  "stream_options": None,
	  "temperature": 1,
	  "top_p": 1,
	  "tools": tools,
	  "tool_choice": "none",
	  "logprobs": False,
	  "top_logprobs": None
	})
	url, headers = endpoint_for(model, cfg=cfg)
	with proxy_errors(cfg):
		resp = network_call('model.completion', requests.post, url, data=payload, headers=headers,
		                    timeout=REQUEST_TIMEOUT, **proxy_kwargs(cfg))
		_check_proxy_auth(resp, cfg)
		return resp.json()

def normalize_chat_usage(raw: dict) -> dict:
    """Chat Completions usage → 带 Prompt Cache 细分的内部结构（幂等）。

    Chat 上游对缓存命中的报法互不相通，且都不能靠供应商名字去猜：DeepSeek 等在
    顶层报 ``prompt_cache_hit_tokens`` / ``prompt_cache_miss_tokens``；千问
    compatible-mode 与多数 OpenAI 兼容网关只在 ``prompt_tokens_details.cached_tokens``
    报命中，顶层两个字段整个缺失——原样透传时 ``_UsageRecorder.record`` 会走
    「无缓存细分 → 整段输入按未命中」的兜底，命中价永远用不上。

    顶层字段的处理分三种，都不改写上游已经自报的口径：

    - 两个都报（DeepSeek 等）→ 原样保留；
    - 只报 hit → ``miss = prompt - hit``，剩余输入按未命中计价，不当免费；
    - 无 hit → 优先读取 ``prompt_tokens_details.cached_tokens``，或由已报的 miss 反推。
      未报细分时，输入归入 cache_unknown_tokens，只在估算费用时按未命中计。

    实测千问同前缀隐式命中 75%~87%。``prompt_cache_write_tokens`` 本轮**不**从
    ``cache_write_tokens`` /
    ``cache_creation_input_tokens`` 提取：千问把创建量算在 ``prompt_tokens`` 之内，
    而 Anthropic 系把它与 input 互斥列出，两种口径在
    ``miss = prompt - hit`` 下最多只对其中一种正确。写入量的计费口径需要
    单独定义（见 Step 2），不在本次修复范围内。
    """
    u = dict(raw or {})
    prompt = int(u.get('prompt_tokens') or 0)
    hit = u.get('prompt_cache_hit_tokens')
    miss = u.get('prompt_cache_miss_tokens')
    details = u.get('prompt_tokens_details')
    if hit is None and isinstance(details, dict):
        hit = details.get('cached_tokens')
    if hit is None and miss is not None and u.get('prompt_tokens') is not None:
        hit = max(0, prompt - int(miss))
    # 二次归一化时不能把先前填充的数值 0 重新判成上游明确上报。
    known = u.get('cache_known') is not False and hit is not None
    u['cache_known'] = known
    u['cache_unknown_tokens'] = 0 if known else prompt
    u['prompt_cache_hit_tokens'] = int(hit) if known else 0
    u['prompt_cache_miss_tokens'] = (
        (int(miss) if miss is not None else max(0, prompt - int(hit))) if known else 0
    )
    return u


def stream_chat_completions(
	message_seq, tools=None, model=None, effort='high', thinking=True, cancel_event=None,
	sampling=None,
):
	"""旧版 Chat Completions 流式接口（保留用于兼容与回退）。

	新 Agent 主链默认使用下方 `stream_completions`（Responses API）；调用方如需
	复现旧协议，可显式调用本函数。逐段 yield reasoning / content / tool / usage / finish。

	usage 段（每轮请求结束时）：
	    {'type': 'usage', 'usage': {
	        'prompt_tokens': int, 'completion_tokens': int, 'total_tokens': int,
	        'prompt_cache_hit_tokens': int, 'prompt_cache_miss_tokens': int,
	        'completion_tokens_details': {'reasoning_tokens': int},
	    }}

	注意：本函数是生成器。当上层停止迭代或主动 close（例如 Flask 客户端断开连接）时，
	with 块会立即关闭模型 API 连接，服务端随即停止生成，不再消耗 token。

	流没有正常结束（没收到任何 finish_reason 就 [DONE] / 连接直接 EOF）时抛
	``ModelStreamIncomplete``，**不再伪造 finish=stop**：半截回复被当成完整
	回答提交，比一次显式失败危险得多。

	finish_reason 可能先于 usage 到达（Chat Completions 的 include_usage 把
	统计块放在最后一个 chunk）。因此 finish 之后必须继续读到流真正结束，
	调用方也必须等流关闭后再提交本轮——否则尾部 usage 永远收不到，费用漏记。
	"""
	# 会话中断（挂起未答 / 工具执行 OOM、中断 / 客户端断开）时，历史中可能
	# 残留未闭合的 tool_calls，直接请求模型 API 会返回 400：先补全响应再发送。
	# （本修复幂等：已闭合的序列不会重复补插。）
	message_seq.repair_unanswered_tool_calls()
	cfg = model_config(model)
	ultra = effort == ULTRA_EFFORT
	if ultra:
		effort, thinking = resolve_effort_thinking(model, effort, thinking)
	payd = {
	  "messages": api_messages(
		message_seq,
		include_images=bool(cfg.get('supports_vision', True)),
		ultra=ultra,
	  ),
	  "model": cfg['api_model'],
	  "response_format": {
	    "type": "text"
	  },
	  "stream": True,
	  "stream_options": {
	    "include_usage": True
	  },
	  "tools": tools
	}

	# 通用 completion 源默认只发送 OpenAI 兼容字段；迁移后的 DeepSeek 源
	# 通过 reasoning_profile 显式保留其 thinking / reasoning_effort 扩展。
	if cfg.get('reasoning_profile') == 'deepseek':
		payd['thinking'] = {"type": "enabled" if thinking else "disabled"}
		if thinking:  # 关思考时不带 effort；开启时原生档位直传，上游自适应映射
			payd['reasoning_effort'] = effort

	max_output = cfg.get('max_output_tokens')
	if max_output:
		payd['max_tokens'] = int(max_output)
	_apply_sampling(payd, sampling)

	payload = json.dumps(payd)

	# stream=True：流式读取响应体。生成器被关闭时（如客户端断开），
	# 退出 with 块即关闭连接，上层服务端将停止生成、停止 token 消耗。
	url, headers = endpoint_for(model, cfg=cfg)
	# 空闲看门狗的阶段判定：推理类模型在输出正文 / 工具参数之前允许更长静默
	visible_started = False
	reasoning_seen = False
	reasoning_capable = bool(thinking) and (
		cfg.get('reasoning_profile') == 'deepseek'
	)

	def idle_limit():
		in_reasoning = (
			bool(thinking) and not visible_started
			and (reasoning_capable or reasoning_seen)
		)
		return (STREAM_IDLE_REASONING if in_reasoning else STREAM_IDLE_STRICT), in_reasoning

	with _open_stream(
		url, data=payload, headers=headers, timeout=_stream_timeout(bool(thinking)),
		cancel_event=cancel_event, cfg=cfg,
	) as resp:
		if resp.status_code != 200:
			detail = resp.text[:1000]
			raise ModelAPIError(
				f'API请求失败: {resp.status_code}: {detail}',
				status=resp.status_code,
				retry_after=_retry_after_seconds(resp),
				detail=detail,
				protocol='chat',
			)

		tool_calls = {}
		finished = False
		produced = False   # 是否已经产出过任何可见输出（决定中断 phase）
		for line in _iter_stream_lines(
			resp, idle_limit, protocol='chat', cancel_event=cancel_event,
			stream_done=lambda: finished,
		):
			if line is None:
				# 静默期心跳：仅供引擎检查取消，不是模型输出
				yield {'type': '_tick'}
				continue
			if not line:
				continue
			line = line.decode('utf-8')

			if not line.startswith('data: '):
				continue
			data_str = line[6:]

			if data_str == '[DONE]':
				if not finished:
					# 上游在给出 finish_reason 之前就宣告结束：这是一次不完整
					# 的响应，必须如实抛错交给上层重试，不能伪装成正常收尾。
					raise ModelStreamIncomplete(
						'Chat Completions 流在 finish_reason 前收到 [DONE]',
						phase='partial_output' if produced else 'before_output',
						protocol='chat',
					)
				return 
			
			chunk = json.loads(data_str)
			usage = chunk.get('usage')
			choices = chunk.get('choices') or []

			# include_usage=true 时：在 [DONE] 之前到达的 usage 统计块
			# （choices 恒为空数组；实测也可能与 finish chunk 同行，两种都兼容）。
			if usage:
				yield {'type': 'usage', 'usage': normalize_chat_usage(usage)}

			if not choices:
				continue

			choice = choices[0]

			# 次序要点：finish_reason 与**最后一段 delta** 经常在同一个 chunk 里
			# 一起到达。先判 finish 再 continue 会把这段正文 / 工具参数直接丢掉
			# （表现为回复少最后几个字、工具 JSON 少收尾括号解析失败）。
			# 因此永远先消费 delta，再处理 finish；finish 之后也不 return，
			# 继续读到流真正结束，尾部 usage 才不会漏记。
			delta = choice.get('delta', {}) or {}
			
			reasoning = delta.get('reasoning_content', '')
			if reasoning:
				produced = True
				reasoning_seen = True
				yield {'type': 'reasoning', 'content': reasoning}
			
			content = delta.get('content', '')
			if content:
				produced = True
				visible_started = True
				yield {'type': 'content', 'content': content}

			tool_call = delta.get('tool_calls', [])
			if tool_call:
				visible_started = True
				for call in tool_call:
					cid = call.get('id', '')
					cidx = call.get('index')
					cnew = False

					if cid:
						cnew = True
						tool_calls[cidx] = {
							'id': cid,
							'index': cidx,
							'type': 'function',
							'name': call['function'].get('name')
						}

					c = tool_calls[cidx]

					produced = True
					yield {'type': 'tool', 'id': c['id'], 'index': c['index'], 'name': c['name'], 'content': call['function'].get('arguments', ''), 'new': cnew}

			finish = choice.get('finish_reason', '')
			if finish:
				finished = True
				yield {'type': 'finish', 'content': finish}
				continue

		# 上游直接关闭响应体、连 [DONE] 都没发：同样不是一次完整响应。
		if not finished:
			raise ModelStreamIncomplete(
				'Chat Completions 流在 finish_reason 前被上游关闭',
				phase='partial_output' if produced else 'before_output',
				protocol='chat',
			)


# ── Responses API（Agent 主链：DeepSeek 官方 + 本地 GPT）────────────

def responses_endpoint_for(model: str, *, cfg=None) -> tuple[str, dict]:
    """按模型返回用户登记的完整 Responses API endpoint 与请求头。"""
    if cfg is None:
        cfg = model_config(model)
    if cfg['api_type'] != 'responses':
        raise RuntimeError(f'模型 {model} 不是 responses 类型')
    return build_endpoint(cfg['endpoint'], 'responses'), _auth_headers(cfg, 'text/event-stream')


def _response_tools(tools) -> list[dict] | None:
    """OpenAI Chat function tools → Responses API 扁平工具格式。"""
    if not tools:
        return None
    result = []
    for tool in tools:
        fn = (tool or {}).get('function') or {}
        if not fn.get('name'):
            continue
        result.append({
            'type': 'function',
            'name': fn['name'],
            'description': fn.get('description') or '',
            'parameters': fn.get('parameters') or {'type': 'object', 'properties': {}},
            # Responses 默认严格归一化会使可选参数变成必填，破坏互斥编辑模式。
            # 显式保留非严格契约；外部已声明 strict 的工具仍尊重原值。
            'strict': fn.get('strict', False),
        })
    return result or None


def _responses_input(message_seq, include_images=True, *, target_origin=None, ultra=False, cfg=None) -> list[dict]:
    """构造请求级回放视图：未知/不兼容来源及用户禁用时从正文和工具调用重建。

    原始消息与密文不修改；来源元数据永不发送上游。
    """
    result: list[dict] = []
    deferred_tool_images: list[dict] = []
    cursor = ReplayCursor()
    cfg = cfg or {}
    inline_size = 0

    def count_inline(url):
        nonlocal inline_size
        if url.startswith('data:'):
            inline_size += len(url)
            if inline_size >= media_files.INLINE_LIMIT:
                raise ValueError('内联媒体总量达到 512 MiB，请先折叠历史或启用 File API')

    def user_content(message):
        text = message.get('content') or ''
        ids = message.get('_audio_ids')
        if not ids:
            return text
        if not cfg.get('supports_audio'):
            return text + '\n[当前模型不支持原生音频，未发送音频数据。]'
        from server.attachments import AttachmentError, read_media
        store, cid = getattr(message_seq, '_media_scope', (None, None))
        content = [{'type': 'input_text', 'text': text}]
        for aid in ids:
            try:
                item, data = read_media(store, cid, aid, 'audio')
            except AttachmentError as exc:
                content.append({'type': 'input_text', 'text': f'[历史音频不可用：{exc}]'})
                continue
            part = media_files.audio_part(cfg, item, data)
            count_inline(part.get('audio_url', ''))
            content.append(part)
        return content

    def append_images(images: list[dict]) -> None:
        # 去重 / 分档 / 缩放 / 失效降级规则与 api_messages 完全一致（共用 _replay_image_entries）。
        for kind, value in _replay_image_entries(images, cursor, cfg):
            if kind == 'text':
                result.append({
                    'role': 'user',
                    'content': [{'type': 'input_text', 'text': value}],
                })
                continue
            if kind != 'file':
                count_inline(value)
            result.append({
                'role': 'user',
                'content': [
                    {
                        'type': 'input_text',
                        'text': _IMAGE_THUMB_PROMPT if kind == 'thumb' else _IMAGE_REPLAY_PROMPT,
                    },
                    {'type': 'input_image', 'file_id': value, 'detail': 'high'}
                    if kind == 'file' else {'type': 'input_image', 'image_url': value},
                ],
            })

    for m in _model_messages(message_seq, ultra=ultra):
        role = m.get('role')
        if role == 'subagent':
            continue
        # Responses 本地代理转 Anthropic 时，单轮全部 function_call_output
        # 必须连续出现。图片 user item 延迟到整批 tool 输出之后再发送。
        if role != 'tool' and deferred_tool_images:
            append_images(deferred_tool_images)
            deferred_tool_images.clear()
        if role in ('system', 'user'):
            content = user_content(m) if role == 'user' else m.get('content') or ''
            result.append({'role': role, 'content': content})
        elif role == 'assistant':
            raw_items = m.get('response_items')
            if (isinstance(raw_items, list) and raw_items
                    and reasoning_compatible(m.get('response_origin'), target_origin)):
                result.extend(raw_items)
            else:
                content = m.get('content') or ''
                if content:
                    result.append({'role': 'assistant', 'content': content})
                for call in m.get('tool_calls') or []:
                    fn = call.get('function') or {}
                    result.append({
                        'type': 'function_call',
                        'call_id': call.get('id'),
                        'name': fn.get('name'),
                        'arguments': fn.get('arguments') or '{}',
                    })
        elif role == 'tool':
            result.append({
                'type': 'function_call_output',
                'call_id': m.get('tool_call_id'),
                'output': m.get('content') or '',
            })
        if include_images:
            images = m.get('image_inputs') or []
            if role == 'tool':
                deferred_tool_images.extend(images)
            else:
                append_images(images)
    if include_images and deferred_tool_images:
        append_images(deferred_tool_images)
    return result


def _responses_usage(raw: dict) -> dict:
    """Responses usage → 现有 Chat usage 兼容结构。"""
    input_tokens = int(raw.get('input_tokens') or 0)
    output_tokens = int(raw.get('output_tokens') or 0)
    details = raw.get('input_tokens_details')
    details = details if isinstance(details, dict) else {}
    cached = details.get('cached_tokens')
    # 本地 Codex 代理实测在此字段返回 Prompt Cache 写入量。
    cache_write = int(details.get('cache_write_tokens') or 0)
    return normalize_chat_usage({
        'prompt_tokens': input_tokens,
        'completion_tokens': output_tokens,
        'total_tokens': int(raw.get('total_tokens') or input_tokens + output_tokens),
        'prompt_cache_hit_tokens': cached,
        'prompt_cache_write_tokens': cache_write,
        'completion_tokens_details': raw.get('output_tokens_details') or {},
    })


def _format_responses_error_detail(detail) -> str:
    """把上游 Responses 错误结构格式化为适合 NDJSON 前端展示的文本。"""
    if detail is None:
        return ''
    if isinstance(detail, (dict, list)):
        return json.dumps(detail, ensure_ascii=False, indent=2)
    return str(detail)


def _responses_runtime_error(
    message: str,
    detail=None,
    *,
    status: int | None = None,
    retry_after: float | None = None,
    incomplete: bool = False,
    phase: str = 'partial_output',
) -> ModelAPIError:
    """构造保留完整上游详情的 Responses 异常。

    ``incomplete=True`` 表示「流没有正常完成且原因是临时性的」——可重试；
    上游明确拒绝（schema / 鉴权 / 内容策略 / 输出长度上限）必须构造成普通
    ``ModelAPIError``，否则「没收到 response.completed」这一表象会把一批
    永久错误全部伪装成可重试中断，重发只是重复付费。
    """
    if retry_after is None and incomplete and isinstance(detail, dict):
        retry_after = _stream_retry_after(detail)
    rendered = _format_responses_error_detail(detail)
    text = f'{message}\n{rendered}' if rendered else message
    if incomplete:
        return ModelStreamIncomplete(
            text, phase=phase, status=status, retry_after=retry_after,
            detail=detail, protocol='responses',
        )
    return ModelAPIError(
        text, status=status, retry_after=retry_after, detail=detail, protocol='responses',
    )


def _generated_image_event(item: dict) -> dict | None:
    """把原生 image_generation_call 转为仅供引擎消费的图片事件。"""
    result = item.get('result')
    if not isinstance(result, str) or not result:
        return None
    return {
        'type': '_generated_image',
        'image': {
            'call_id': item.get('id') or '',
            'result': result,
            'output_format': item.get('output_format') or 'png',
            'quality': item.get('quality'),
            'revised_prompt': item.get('revised_prompt') or '',
            'dimensions': item.get('size') or '',
        },
    }


def generate_image(
    model: str, prompt: str, output_format: str = 'png',
) -> dict:
    """用指定 Responses 模型执行一次原生图片生成，返回 Base64 与生成元数据。"""
    cfg = model_config(model)
    if cfg.get('api_type') != 'responses':
        raise RuntimeError(f'模型 {model} 不是 responses 类型')
    if not cfg.get('supports_image_generation', False):
        raise RuntimeError(f'模型 {model} 不支持图片生成')
    payload = {
        'model': cfg['api_model'],
        'input': prompt,
        'stream': False,
        'store': False,
        'tools': [{
            'type': 'image_generation',
            'output_format': output_format,
        }],
        'tool_choice': 'auto',
    }
    with proxy_errors(cfg), network_call('model.image', requests.post,
        build_endpoint(cfg['endpoint'], 'responses'),
        json=payload,
        headers=_auth_headers(cfg, 'application/json'),
        timeout=(10, 300), **proxy_kwargs(cfg),
    ) as resp:
        _check_proxy_auth(resp, cfg)
        if resp.status_code != 200:
            raise RuntimeError(
                f'图片生成请求失败: {resp.status_code}: {resp.text[:1000]}'
            )
        try:
            response = resp.json()
        except ValueError as exc:
            raise RuntimeError('图片生成接口返回的不是 JSON') from exc
    for item in response.get('output') or []:
        if item.get('type') != 'image_generation_call':
            continue
        generated = _generated_image_event(item)
        if generated is None:
            raise RuntimeError('图片生成调用完成但没有返回图片数据')
        return generated['image']
    raise RuntimeError('图片生成响应中没有 image_generation_call')


def analyze_video(cfg, item, data, prompt):
    """独立托管视频分析：绝不携带主对话工具、上下文或推理回放。"""
    if not media_files.video_enabled(cfg):
        raise ValueError('当前模型不支持托管视频')
    fid = media_files.file_id(cfg, data, item['mime'], item['name'])
    payload = {
        'model': cfg['api_model'], 'store': False, 'stream': False,
        'tools': [{'type': 'video_read', 'execution': 'server'}],
        'input': [{'role': 'user', 'content': [
            {'type': 'input_video_reference', 'execution': 'server', 'file_id': fid},
            {'type': 'input_text', 'text': prompt + '\n请实际查看视频，给出关键证据的时间戳；无法确认的内容请明示。'},
        ]}],
    }
    with proxy_errors(cfg), network_call('model.video', requests.post,
        build_endpoint(cfg['endpoint'], 'responses'), json=payload,
        headers=_auth_headers(cfg, 'application/json'), timeout=REQUEST_TIMEOUT,
        allow_redirects=False, **proxy_kwargs(cfg),
    ) as resp:
        if resp.status_code != 200:
            raise RuntimeError(f'托管视频分析失败（HTTP {resp.status_code}）')
        response = resp.json()
    if response.get('status', 'completed') != 'completed':
        raise RuntimeError('托管视频分析未完成')
    text = '\n'.join(part['text'] for output in response.get('output') or []
                     if output.get('type') == 'message' for part in output.get('content') or []
                     if part.get('type') == 'output_text' and part.get('text'))
    if not text.strip():
        raise RuntimeError('托管视频未返回分析文本')
    return text

def _oauth_session_uuid(message_seq, local_id: str | None) -> str:
    """只从本地身份生成请求头；绝不把上游回传的路由键写进 HTTP 头。"""
    if local_id:
        try:
            return str(uuid.UUID(str(local_id)))
        except ValueError:
            # 非 UUID 的本地标识也应可跨请求重建，且不含任意请求头字符。
            return str(uuid.uuid5(uuid.NAMESPACE_URL, f'nyaliv3:session:{local_id}'))
    # CLI / 直接调用无持久会话 ID，生命周期跟随自己的 MessageSeq。
    if not getattr(message_seq, '_oauth_session_uuid', None):
        message_seq._oauth_session_uuid = str(uuid.uuid4())
    return message_seq._oauth_session_uuid


def _stream_responses_once(
    message_seq, tools=None, model=None, effort='high', thinking=True,
    prompt_cache_key: str | None = None, cancel_event=None, sampling=None,
    *, oauth_session_id: str | None = None,
):
    """执行单次 Responses API 流式请求；重试策略由 ``stream_responses`` 负责。

    上游返回的 Prompt Cache 路由键先暂存，只有收到
    ``response.completed`` 后才作为内部事件提交，避免 429/失败响应污染会话亲和状态。

    不要在本 payload 里塞 Anthropic 的 ``cache_control``（claude-* 模型同样不要）：
    实测本地 Responses→Claude 代理会把「请求已自带 cache_control」判定为客户端
    自管缓存并**关闭自己的断点注入**，而这些字段又在格式转换中被丢弃，最终上游
    一个断点都没有，缓存直接归零（同一前缀命中 10133→0 tokens）。
    保持不标注即可获得约 99.9% 的前缀命中；命中率的唯一决定因素是历史前缀
    是否逐字节稳定（见 server/engine.py 的 ROUND_TIME_MARKER）。
    """
    message_seq.repair_unanswered_tool_calls()
    cfg = model_config(model)
    ultra = effort == ULTRA_EFFORT
    if ultra:
        effort, thinking = resolve_effort_thinking(model, effort, thinking)
    response_origin = origin_for(cfg)
    response_tools = _response_tools(tools)
    payload = {
        'model': cfg['api_model'],
        'input': _responses_input(
            message_seq,
            include_images=bool(cfg.get('supports_vision', True)),
            target_origin=response_origin, cfg=cfg,
            ultra=ultra,
        ),
        'reasoning': {
            'effort': effort if thinking else 'none',
            'summary': 'detailed' if thinking else 'auto',
        },
        'stream': True,
        'store': False,
        'include': ['reasoning.encrypted_content'],
        'tools': response_tools or [],
        'tool_choice': 'auto',
    }
    if prompt_cache_key:
        payload['prompt_cache_key'] = prompt_cache_key
    _apply_sampling(payload, sampling)
    # 单次输出上限（含思考 token）。未配置（NULL）时不下发，沿用上游/代理默认值；
    # Claude max 档的思维链很容易吃满默认上限，需要时在模型源上显式调高。
    max_output = cfg.get('max_output_tokens')
    if max_output:
        payload['max_output_tokens'] = int(max_output)
    plan = is_chatgpt(cfg)
    if plan:
        payload = _chatgpt_payload(payload)
    url = build_endpoint(cfg['endpoint'], 'responses')
    headers = _auth_headers(cfg, 'text/event-stream')
    if plan:
        headers['session_id'] = _oauth_session_uuid(message_seq, oauth_session_id)
    # 与本请求配置同一时刻的快照；必须早于任何完整/部分推理项交付引擎。
    yield {'type': '_response_origin', 'origin': response_origin}
    # 空闲看门狗的阶段判定。推理阶段 = 开了思考，且尚未开始输出正文 / 工具参数，
    # 或者当前正有一个推理项处于打开状态（交错思考）。该阶段的静默（尤其是思维
    # 链摘要服务卡住时）并不代表请求已死，用宽限档；其余阶段用严格档。
    visible_started = False
    reasoning_open = False

    def idle_limit():
        in_reasoning = bool(thinking) and (not visible_started or reasoning_open)
        return (STREAM_IDLE_REASONING if in_reasoning else STREAM_IDLE_STRICT), in_reasoning

    with _open_stream(
        url, json=payload, headers=headers, timeout=_stream_timeout(bool(thinking)),
        cancel_event=cancel_event, allow_redirects=not plan, cfg=cfg,
    ) as resp:
        if plan:
            _plan_observe(cfg, headers, headers=resp.headers)
        if resp.status_code != 200:
            if plan:
                _plan_error(cfg, headers, resp)
            detail = resp.text[:1000]
            raise ModelAPIError(
                f'Responses API 请求失败: {resp.status_code}: {detail}',
                status=resp.status_code,
                retry_after=_retry_after_seconds(resp),
                detail=detail,
                protocol='responses',
            )

        emitted_public = False      # 是否已产出可见输出（决定中断 phase）
        calls_by_id: dict[str, dict] = {}
        calls_by_index: dict[int, dict] = {}

        def find_call(item_id=None, call_id=None, index=None):
            if item_id or call_id:
                return calls_by_id.get(item_id) or calls_by_id.get(call_id)
            return calls_by_index.get(index)

        def tool_snapshot(item, index):
            nonlocal emitted_public, visible_started
            item_id = item.get('id')
            call_id = item.get('call_id')
            call = find_call(item_id, call_id, index)
            is_new = call is None
            if is_new:
                # completed 的位置可能与已有流索引不同，不能覆盖其他调用。
                if index in calls_by_index:
                    index = max(calls_by_index) + 1
                call = {
                    'id': call_id or item_id or '', 'index': index,
                    'name': item.get('name') or '', 'arguments': '',
                }
                calls_by_index[index] = call
            if item_id:
                calls_by_id[item_id] = call
            if call_id:
                calls_by_id[call_id] = call
            arguments = item.get('arguments')
            changed = arguments is not None and arguments != call['arguments']
            if arguments is not None:
                call['arguments'] = arguments
            if is_new or changed:
                emitted_public = True
                visible_started = True
                segment = {
                    'type': 'tool', 'id': call['id'], 'index': call['index'],
                    'name': call['name'], 'content': call['arguments'], 'new': is_new,
                }
                if not is_new:
                    # 完整快照是校正，不是增量；重复 done/completed 不再发段。
                    segment['replace'] = True
                yield segment

        summary_seen: set[tuple[str, int]] = set()
        response_cache_key: str | None = None
        completed = False
        stream_error_detail = None
        last_event_meta: dict | None = None
        for raw_line in _iter_stream_lines(
            resp, idle_limit, protocol='responses', cancel_event=cancel_event,
            stream_done=lambda: completed,
        ):
            if raw_line is None:
                # 静默期心跳：仅供引擎检查取消，不是模型输出
                yield {'type': '_tick'}
                continue
            if not raw_line:
                continue
            line = raw_line.decode('utf-8')
            if not line.startswith('data:'):
                continue
            data_str = line[5:].lstrip()
            if data_str == '[DONE]':
                if not completed:
                    detail = stream_error_detail or {
                        'message': '上游未返回 error 事件',
                        'last_event': last_event_meta,
                    }
                    # 先前收到过 SSE error 事件时，用它携带的 code 决定可否重试：
                    # overloaded_error / server_error 没有 HTTP 状态也必须可重试，
                    # invalid_request_error / content_filter 则必须立刻失败。
                    raise _responses_runtime_error(
                        'Responses API 流在 response.completed 前提前结束', detail,
                        incomplete=not vendor_failure_is_permanent(detail),
                        phase='partial_output' if emitted_public else 'before_output',
                    )
                return
            event = json.loads(data_str)
            event_type = event.get('type')
            if plan and event_type == 'codex.rate_limits':
                _plan_observe(cfg, headers, event=event)
                continue
            last_event_meta = {'type': event_type or '(missing)'}
            if event.get('sequence_number') is not None:
                last_event_meta['sequence_number'] = event['sequence_number']

            # 同时支持嵌套 error 与 code/headers 位于事件顶层的代理格式。
            if event_type == 'error' or (not event_type and (event.get('error') or event.get('code'))):
                if plan:
                    _plan_error(cfg, headers, resp, event)
                codes = vendor_error_codes(event)
                if 'server_is_overloaded' in codes:
                    # 这是明确的终止原因；不要等待可能永远不到达的 [DONE]，
                    # 或让随后断开的传输异常盖掉上游提供的等待时间。
                    raise _responses_runtime_error(
                        'Responses API 流在 response.completed 前提前结束', event,
                        incomplete=not vendor_failure_is_permanent(event),
                        phase='partial_output' if emitted_public else 'before_output',
                    )
                if event_type == 'error':
                    stream_error_detail = event
                    continue
                err = event.get('error') or event
                message = err.get('message') if isinstance(err, dict) else str(err)
                raise _responses_runtime_error(
                    message or 'Responses API 返回未知错误', event,
                    incomplete=bool(codes & TRANSIENT_ERROR_CODES) and not vendor_failure_is_permanent(event),
                    phase='partial_output' if emitted_public else 'before_output',
                )

            # 默认只发送本地会话键。仅显式开启的连接可在完整响应后改写亲和状态。
            if cfg.get('cache_key_override'):
                response = event.get('response')
                key = response.get('prompt_cache_key') if isinstance(response, dict) else None
                if isinstance(key, str) and key.strip():
                    response_cache_key = key.strip()

            if event_type == 'response.reasoning_text.delta':
                delta = event.get('delta') or ''
                if delta:
                    emitted_public = True
                    yield {'type': 'reasoning', 'content': delta}
                continue
            if event_type == 'response.reasoning_summary_text.delta':
                delta = event.get('delta') or ''
                if delta:
                    item_id = event.get('item_id') or ''
                    summary_index = int(event.get('summary_index') or 0)
                    key = (item_id, summary_index)
                    is_new = key not in summary_seen
                    summary_seen.add(key)
                    emitted_public = True
                    yield {
                        'type': 'reasoning_summary',
                        'content': delta,
                        'item_id': item_id,
                        'summary_index': summary_index,
                        'new': is_new,
                    }
                continue
            if event_type == 'response.output_text.delta':
                delta = event.get('delta') or ''
                if delta:
                    emitted_public = True
                    visible_started = True
                    reasoning_open = False
                    yield {'type': 'content', 'content': delta}
                continue
            if event_type == 'response.output_item.done':
                # 一个**完整**的推理项（带签名/密文）在其块结束时即可确定，
                # 不必等到 response.completed。之后即使被输出上限或连接中断
                # 截断，已完成的思考仍可保存并在续写时回放。
                # 注意：被截断中的推理块没有签名，永远拿不到这个事件。
                item = event.get('item') or {}
                if item.get('type') == 'reasoning':
                    reasoning_open = False
                if item.get('type') == 'reasoning' and item.get('encrypted_content'):
                    yield {'type': '_reasoning_item', 'item': item}
                if item.get('type') == 'function_call':
                    yield from tool_snapshot(item, int(event.get('output_index') or 0))
                continue
            if event_type == 'response.output_item.added':
                item = event.get('item') or {}
                if item.get('type') == 'reasoning':
                    reasoning_open = True
                else:
                    # message / function_call 等：推理已结束，进入输出阶段
                    reasoning_open = False
                    visible_started = True
                if item.get('type') == 'function_call':
                    yield from tool_snapshot(item, int(event.get('output_index') or 0))
                continue
            if event_type in (
                'response.function_call_arguments.delta',
                'response.function_call_arguments.done',
            ):
                call = find_call(
                    event.get('item_id'), event.get('call_id'), event.get('output_index'),
                )
                if call is not None:
                    if event_type == 'response.function_call_arguments.done':
                        yield from tool_snapshot(event, call['index'])
                    else:
                        delta = event.get('delta') or ''
                        call['arguments'] += delta
                        emitted_public = True
                        visible_started = True
                        yield {
                            'type': 'tool', 'id': call['id'], 'index': call['index'],
                            'name': call['name'], 'content': delta, 'new': False,
                        }
                continue
            if event_type in ('response.failed', 'response.incomplete'):
                response = event.get('response') or {}
                err = response.get('error')
                detail = {
                    key: response[key]
                    for key in ('status', 'error', 'incomplete_details')
                    if response.get(key) is not None
                }
                if not detail:
                    detail = event
                elif isinstance(event.get('headers'), dict) or isinstance(response.get('headers'), dict):
                    detail = {**detail, 'headers': event.get('headers'),
                              'response': {'headers': response.get('headers')}}
                message = err.get('message') if isinstance(err, dict) else None
                # 被截断 / 失败的响应同样可能带有 usage：这次请求的 token（尤其
                # 吃满输出上限的长思考）已经实际计费，必须先记账再抛错，
                # 否则会被引擎记成「未知用量」。
                partial_usage = response.get('usage')
                if isinstance(partial_usage, dict) and partial_usage:
                    yield {'type': 'usage', 'usage': _responses_usage(partial_usage)}
                if plan:
                    _plan_error(cfg, headers, resp, event)
                # 没有 response.completed 确实等于没有完整响应，但**中断原因**
                # 决定了能不能重发：response.incomplete 的 max_output_tokens、
                # response.failed 的 content_filter / invalid_prompt 都是永久
                # 结论，重发只会一字不差地再被拒一次；只有 server_error /
                # overloaded / rate_limit 这类才按可重试中断上报。
                raise _responses_runtime_error(
                    message or f'Responses API {event_type}', detail,
                    incomplete=not vendor_failure_is_permanent(detail),
                    phase='partial_output' if emitted_public else 'before_output',
                )
            if event_type == 'response.completed':
                completed = True
                response = event.get('response') or {}
                # 只有完整响应确认后，路由键才有资格覆盖会话状态。
                if response_cache_key:
                    yield {'type': '_prompt_cache_key', 'key': response_cache_key}
                output = response.get('output') or []
                for index, output_item in enumerate(output):
                    if output_item.get('type') == 'function_call':
                        yield from tool_snapshot(output_item, index)
                # 主对话不提供原生图片工具；即便异常上游返回图片，也剥离 Base64。
                response_items = []
                for output_item in output:
                    if output_item.get('type') == 'image_generation_call':
                        clean = dict(output_item)
                        clean.pop('result', None)
                        response_items.append(clean)
                    else:
                        response_items.append(output_item)
                yield {'type': '_response_items', 'items': response_items}
                usage = response.get('usage')
                if usage:
                    yield {'type': 'usage', 'usage': _responses_usage(usage)}
                finish = 'tool_calls' if any(
                    item.get('type') == 'function_call' for item in output
                ) else 'stop'
                yield {'type': 'finish', 'content': finish}
                return

        # 部分代理会直接关闭 HTTP body 而不发送 [DONE]；这同样不是一次完整响应。
        detail = stream_error_detail or {
            'message': '上游未返回 error 事件，也未发送 [DONE]',
            'last_event': last_event_meta,
        }
        raise _responses_runtime_error(
            'Responses API 流在 response.completed 前提前结束', detail,
            incomplete=not vendor_failure_is_permanent(detail),
            phase='partial_output' if emitted_public else 'before_output',
        )


def stream_responses(
    message_seq, tools=None, model=None, effort='high', thinking=True,
    prompt_cache_key: str | None = None, cancel_event=None, sampling=None,
    *, oauth_session_id: str | None = None,
):
    """单次 Responses 请求；自动重试与人工恢复统一由引擎负责。

    不匹配供应商错误文案，不自动丢弃密文或更换亲和键。
    用户明确选择不回放后，由 seq 的请求策略构造降级视图。
    """
    yield from _stream_responses_once(
        message_seq, tools=tools, model=model, effort=effort,
        thinking=thinking, prompt_cache_key=prompt_cache_key,
        cancel_event=cancel_event, sampling=sampling, oauth_session_id=oauth_session_id,
    )


def _apply_sampling(payload: dict, sampling) -> None:
    """把用户设置的采样参数写入请求体；只下发显式设置过的键（None = 沿用上游默认）。"""
    if not isinstance(sampling, dict):
        return
    for key in ('temperature', 'top_p'):
        value = sampling.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            payload[key] = float(value)
    if sampling.get('service_tier') == 'priority':
        payload['service_tier'] = 'priority'


def stream_completions(
    message_seq, tools=None, model=None, effort='high', thinking=True,
    prompt_cache_key: str | None = None, cancel_event=None, sampling=None,
    *, oauth_session_id: str | None = None,
):
    """统一流入口；协议由模型源的 api_type 明确决定。

    ``cancel_event``（``threading.Event``）置位时，等响应头 / 等首字阶段会直接
    抛 ``RunCancelled`` 并断开连接，不必等引擎的下一个检查点。
    ``sampling``：会话 temperature / top_p 与 service_tier，仅下发显式设置的值。
    """
    cfg = model_config(model)
    if cfg['api_type'] == 'responses':
        yield from stream_responses(
            message_seq, tools=tools, model=model, effort=effort, thinking=thinking,
            prompt_cache_key=prompt_cache_key, oauth_session_id=oauth_session_id,
            cancel_event=cancel_event, sampling=sampling,
        )
    else:
        yield from stream_chat_completions(
            message_seq, tools=tools, model=model, effort=effort, thinking=thinking,
            cancel_event=cancel_event, sampling=sampling,
        )

