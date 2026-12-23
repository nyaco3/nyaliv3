"""挂起问题存储：为 Web 版 QuestionTool（simple_question）提供「挂起-恢复」状态。



CLI 版简单提问工具可以在 execute() 里用 input() 阻塞等待终端输入；

但 Web 服务是 HTTP + NDJSON 单向流，无法在模型请求中途等待用户。

因此 Web 版工具遇到 simple_question 时：

1. 产出 `{'type': 'question', 'id': ..., 'question': ..., 'tool': ...}` 流段
2. 把当前对话状态（消息历史、待执行调用、角色与模型参数）存入本存储
3. 结束本轮流（HTTP 响应正常结束，并非错误）

前端收到 question 段后展示输入框，用户回答后 POST /api/answer：

1. 独占认领挂起状态；准备失败释放认领，保留原问题供重试
2. 准备成功后原子消费，再写回回答、执行工具或模型；执行异常不重新开放
3. 后续输出继续以 NDJSON 流式返回给前端；取消也在保存成功后才消费

挂起状态不设超时，一直保留到用户回答（pop）或服务重启（内存存储）。

子代理触发 Web 挂起工具时也复用本存储：外层记录主循环状态，嵌套的
``subagent`` 字段记录子循环消息、待恢复调用、工作过程与 token。恢复入口先
续跑子循环，完成后再把结果写回主循环。存储本身保持通用字典容器，不感知
主代理或子代理语义。

"""
from __future__ import annotations
import threading
from typing import Any

from observability import emit


class PendingQuestionStore:
    """挂起问题存储（线程安全，不设 TTL，挂起状态直至被取出）。"""

    def __init__(self) -> None:
        self._items: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._claims: dict[str, object] = {}

    def claim(self, qid: str, validator=None):
        """独占认领但不删除；准备/持久化失败后可用同一 qid 重试。"""
        with self._lock:
            data = self._items.get(qid)
            if data is None or qid in self._claims:
                emit('pending.claim_rejected', pending_id=qid,
                     reason='missing' if data is None else 'claimed')
                return None
            error = validator(data) if validator is not None else None
            if error:
                emit('pending.claim_rejected', pending_id=qid, reason='invalid_answer')
                raise ValueError(error)
            token = object()
            self._claims[qid] = token
        emit('pending.claimed', pending_id=qid)
        return token, data

    def commit(self, qid: str, token: object) -> None:
        """仅认领者可消费；执行工具/模型之前必须提交。"""
        with self._lock:
            if self._claims.get(qid) is not token:
                emit('pending.commit_rejected', level='WARNING', pending_id=qid, reason='invalid_claim')
                raise RuntimeError('挂起检查点认领已失效')
            self._items.pop(qid)
            del self._claims[qid]
        emit('pending.committed', pending_id=qid)

    def release(self, qid: str, token: object) -> None:
        with self._lock:
            if self._claims.get(qid) is token:
                del self._claims[qid]
            else:
                # Finally also releases after commit; the consumed claim is not an error.
                if qid in self._claims:
                    emit('pending.release_rejected', level='WARNING', pending_id=qid, reason='invalid_claim')
                return
        emit('pending.released', pending_id=qid)

    def put(self, qid: str, data: dict[str, Any]) -> None:
        """保存一份挂起状态。"""
        with self._lock:
            if qid in self._claims:
                emit('pending.put_rejected', level='WARNING', pending_id=qid, reason='claimed')
                raise RuntimeError('不能覆盖已认领的挂起检查点')
            self._items[qid] = data
        emit('pending.stored', pending_id=qid)

    def pop(self, qid: str) -> dict[str, Any] | None:
        """取出并移除挂起状态；不存在返回 None。"""
        with self._lock:
            if qid in self._claims:
                emit('pending.pop_rejected', pending_id=qid, reason='claimed')
                return None
            data = self._items.pop(qid, None)
        emit('pending.popped' if data is not None else 'pending.missing', pending_id=qid)
        return data

    def take(self, qid: str, validator=None) -> dict[str, Any] | None:
        """锁内校验并消费；非法回答不丢检查点，并发重复回答只能成功一次。"""
        with self._lock:
            data = self._items.get(qid)
            if data is None or qid in self._claims:
                emit('pending.take_rejected', pending_id=qid,
                     reason='missing' if data is None else 'claimed')
                return None
            error = validator(data) if validator is not None else None
            if error:
                emit('pending.take_rejected', pending_id=qid, reason='invalid_answer')
                raise ValueError(error)
            data = self._items.pop(qid)
        emit('pending.taken', pending_id=qid)
        return data

    def get(self, qid: str) -> dict[str, Any] | None:
        """仅查看（不移除）挂起状态。"""
        with self._lock:
            return self._items.get(qid)

    def contains(self, qid: str) -> bool:
        return self.get(qid) is not None

    def size(self) -> int:
        with self._lock:
            return len(self._items)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._claims.clear()
        emit('pending.cleared')
