"""进程内 Agent Run 运行时（ADR-0001 的档位 2 精简实现）。

只解除「HTTP 请求 ↔ Agent 执行生命周期」的绑定，不引入持久化事件账本：
- 执行在后台线程中完成，浏览器断开只取消订阅；
- 事件写入会话级内存缓冲，前端按游标重连补播；
- 服务重启即丢失活跃 Run（与改造前一致，已落库的整轮不受影响）。
"""

from .manager import Run, RunManager

__all__ = ['Run', 'RunManager']
