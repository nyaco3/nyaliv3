"""Root-owned child lifecycles; only the engine thread writes message checkpoints.

The HTTP thread can enqueue ONE cooperative command, never drive/close a generator
or mutate MessageSeq. ContextVar carries the registry (not a current child!) into
parallel read workers; every child is looked up by its explicit id. A resumed root
reuses this registry but binds each resumed child to the new segment's cancel event.
"""
from __future__ import annotations

import copy
import contextvars
import threading
import time
from contextlib import contextmanager

from ..model_retry import RunCancelled

CHILD_STOP_ERROR = '用户独立停止了该子代理；父代理及其他子代理未被取消'
TERMINAL = frozenset(('done', 'failed', 'stopped', 'cancelled'))
CONTROLLABLE = frozenset(('ready', 'streaming'))


class ChildStopped(RunCancelled):
    """A child-only stop. Must be closed as a parent tool result, not root cancel."""


class ChildRun:
    def __init__(self, sid, model, effort, thinking, parent_cancel=None):
        self.id = sid
        self.model = model
        self.effort = effort
        self.thinking = thinking
        self.state = 'preparing'
        self._parent = parent_cancel
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._command = None
        self._applying = None
        self.checkpoint = None  # private full-message snapshot, never returned by HTTP

    def parent_cancelled(self):
        return bool(self._parent is not None and self._parent.is_set())

    # Event-compatible signal passed to adapters/retry. Never sets the parent.
    def is_set(self):
        return self._wake.is_set() or self.parent_cancelled()

    def wait(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + max(0, timeout)
        while not self.is_set():
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                return False
            self._wake.wait(min(0.05, remaining) if remaining is not None else 0.05)
        return True

    @property
    def reason(self):
        return getattr(self._parent, 'reason', None)

    def request(self, action, model=None, effort=None, thinking=None):
        with self._lock:
            if self.parent_cancelled():
                return None, '父运行已取消，不能控制子代理'
            if self.state in TERMINAL:
                return None, f'子代理已结束（{self.state}）'
            command = (action, model, effort, thinking)
            if self._command is not None or self._applying is not None:
                if command == (self._command or self._applying):
                    return self.public(), None
                return None, '子代理已有控制请求正在生效，请等待 model_changed / done 后再操作'
            if self.state not in CONTROLLABLE:
                return None, ('子代理当前不在安全控制边界（' + self.state
                              + '）；工具执行、待确认/待回答及恢复授权阶段不允许停止或切换')
            # Repeating the already-applied switch must not create a new invocation.
            if action == 'switch_model' and (model, effort, thinking) == (
                    self.model, self.effort, self.thinking):
                return self.public(), None
            self._command = command
            self.state = 'stopping' if action == 'stop' else 'switching'
            self._wake.set()
            return self.public(), None

    def public(self):
        return {'accepted': True, 'id': self.id, 'state': self.state}

    def boundary(self, seq, rounds, outcome=None, *, state='streaming'):
        """Owner-thread checkpoint and command handoff, atomic against HTTP acceptance.

        With no command, changing to processing seals the tool/final boundary BEFORE
        returning; a late request cannot be accepted and then silently lost.
        """
        checkpoint = {
            'messages': copy.deepcopy(seq.to_list(include_tool_results=True)),
            'rounds': rounds,
            'outcome': copy.deepcopy(outcome),
            'model': self.model, 'effort': self.effort, 'thinking': self.thinking,
            'prompt_cache_key': getattr(seq, '_prompt_cache_key', None),
            'reasoning_replay_disabled': bool(getattr(seq, '_reasoning_replay_disabled', False)),
        }
        with self._lock:
            self.checkpoint = checkpoint
            if self.parent_cancelled():
                raise RunCancelled('父运行已取消')
            command = self._command
            if command is not None:
                self._command = None
                self._applying = command
                return command
            self.state = state
            return None

    def switched(self, model, effort, thinking):
        with self._lock:
            self.model, self.effort, self.thinking = model, effort, thinking
            self._applying = None
            self._wake.clear()
            self.state = 'ready'

    def phase(self, state):
        with self._lock:
            # Engine only calls phase after sealing the controllable boundary.
            if self._command is not None:
                raise RuntimeError('控制请求尚未消费，不能离开安全边界')
            self.state = state

    def resume(self, model, effort, thinking, parent_cancel):
        with self._lock:
            if self.state != 'pending':
                raise RuntimeError(f'子代理无法恢复：{self.state}')
            self.model, self.effort, self.thinking = model, effort, thinking
            self._parent = parent_cancel
            self._command = self._applying = None
            self._wake.clear()
            self.state = 'resuming'

    def finish(self, state):
        with self._lock:
            self.state = state
            self._command = self._applying = None
            self._wake.clear()
            # Full history is now owned by the parent result / persistent history.
            self.checkpoint = None


class ChildRegistry:
    def __init__(self):
        self._lock = threading.RLock()
        self._children = {}

    def register(self, sid, model, effort, thinking, parent_cancel=None, *, resume=False):
        with self._lock:
            child = self._children.get(sid)
            if child is not None:
                if not resume:
                    raise RuntimeError('子代理 id 重复')
                child.resume(model, effort, thinking, parent_cancel)
                return child
            child = ChildRun(sid, model, effort, thinking, parent_cancel)
            if resume:
                child.phase('resuming')
            self._children[sid] = child
            return child

    def get(self, sid):
        with self._lock:
            return self._children.get(sid)

    def finalize(self, state):
        with self._lock:
            for child in self._children.values():
                if child.state not in TERMINAL:
                    child.finish('cancelled' if state == 'cancelled' else 'failed')


_current_registry = contextvars.ContextVar('runtime_child_registry', default=None)


@contextmanager
def use_children(registry):
    token = _current_registry.set(registry)
    try:
        yield registry
    finally:
        _current_registry.reset(token)


def register_child(sid, model, effort, thinking, parent_cancel=None, *, resume=False):
    registry = _current_registry.get()
    if registry is None:
        return None  # Legacy direct engine: no HTTP runtime, no advertised control.
    return registry.register(sid, model, effort, thinking, parent_cancel, resume=resume)


def finish_child(sid, *, error=None):
    registry = _current_registry.get()
    child = registry.get(sid) if registry is not None else None
    if child is not None:
        state = ('cancelled' if child.parent_cancelled() else
                 'stopped' if error == CHILD_STOP_ERROR else 'failed' if error else 'done')
        child.finish(state)
