"""会话执行协调器：保证同一会话的 Agent 循环严格串行。

HTTP `/chat`、`/answer` 与后台计划任务共用本协调器。锁的持有范围覆盖整个
`run_agent` 生成器的生命周期，因而模型流、tool_calls、工具执行与 finish 都不会
与同一会话的另一轮交错。
"""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from typing import Iterator

from observability import emit


class ConversationActivity:
    """按 conversation_id 分桶的互斥锁注册表。"""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    def _lock_for(self, conversation_id: str) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(conversation_id)
            if lock is None:
                lock = threading.Lock()
                self._locks[conversation_id] = lock
            return lock

    @contextmanager
    def hold(self, conversation_id: str | None) -> Iterator[None]:
        """获取会话独占锁；无关联会话的临时请求不加锁。"""
        if not conversation_id:
            yield
            return
        lock = self._lock_for(conversation_id)
        contended = lock.locked()
        if contended:
            emit('activity.waiting', conversation_id=conversation_id)
        started = time.monotonic()
        lock.acquire()
        try:
            wait_ms = int((time.monotonic() - started) * 1000)
            if contended or wait_ms:
                emit('activity.acquired', conversation_id=conversation_id, wait_ms=wait_ms)
            yield
        finally:
            lock.release()


# 服务进程级共享协调器。计划任务是内存态，必须与 HTTP 路径共享同一实例。
conversation_activity = ConversationActivity()
