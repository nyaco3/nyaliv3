"""会话内计划任务工具。任务状态由 server.scheduler 持有，绝不写入数据库。"""
from __future__ import annotations

from typing import Any

from .base_tool import Tool, noop_consumer


def _schedule_manager():
    """优先解析当前 app 的管理器；非 Web 调用回退到惰性全局实例。"""
    try:
        from flask import current_app, has_app_context

        if has_app_context() and 'SCHEDULE_MANAGER' in current_app.config:
            return current_app.config['SCHEDULE_MANAGER']
    except (ImportError, RuntimeError):
        pass
    from server.scheduler import schedule_manager
    return schedule_manager


class ScheduleTool(Tool):
    """将 prompt 按本地时区 cron 安排到当前 Web 会话的未来执行。"""

    state_namespace = 'schedule'
    _display_name = '定时任务'
    # 仅主代理：计划任务触发时把 prompt 注入主会话，子代理结束后无人接收。
    main_scope_only = True

    @property
    def name(self) -> str:
        return 'schedule'

    @property
    def description(self) -> str:
        return (
            '把一个 prompt 安排到当前会话未来执行，可用于周期调度、等待异步任务后复查或一次性提醒。'
            '时间使用用户本地时区的标准五段式 cron（分 时 日 月 周）；create 时 recurring=false 为一次性，'
            'recurring=true 为循环任务（创建 3 天后自动过期）。时间允许灵活安排时，应尽量避开 :00 与 :30 '
            '以分散系统负载。任务只存在于当前服务进程与当前会话，不写入磁盘，重启后消失。'
            '任务触发时会等待当前会话完整结束（包括 tool_calls、工具执行与 finish）后再注入 prompt。'
            'action 可选 create / list / cancel。'
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            'action': {
                'type': 'string',
                'enum': ['create', 'list', 'cancel'],
                'description': '操作类型：create=新建计划任务；list=查看当前会话任务；cancel=取消指定任务。',
            },
            'title': {
                'type': 'string',
                'maxLength': 120,
                'description': 'create 专用：简短展示标题（最多 120 字符）；省略时从 prompt 派生。',
            },
            'prompt': {
                'type': 'string',
                'description': 'create 专用：触发时作为新用户消息注入当前会话的完整 prompt，与展示标题分离。',
            },
            'cron': {
                'type': 'string',
                'description': 'create 专用：用户本地时区的标准五段式 cron，例如 "17 9 * * *"。',
            },
            'recurring': {
                'type': 'boolean',
                'description': 'create 专用：是否循环执行；false 为一次性（默认），true 为循环且 3 天后自动过期。',
            },
            'task_id': {
                'type': 'string',
                'description': 'cancel 专用：任务 id（如 s1）；list/create 不需要。',
            },
        }

    @staticmethod
    def _snapshot_text(rows: list[dict[str, Any]]) -> str:
        if not rows:
            return '当前会话没有计划任务。'
        labels = {
            'scheduled': '等待触发', 'queued': '等待会话空闲', 'running': '执行中',
            'waiting': '等待用户交互', 'completed': '已完成', 'failed': '失败',
            'cancelled': '已取消', 'expired': '已过期',
        }
        lines = [f'当前计划任务（{len(rows)} 条）：']
        for index, row in enumerate(rows, 1):
            value = row.get('value') or {}
            status = value.get('status', 'scheduled')
            mode = '循环' if value.get('recurring') else '一次性'
            line = (
                f'{index}. [{labels.get(status, status)}] {row.get("key")} '
                f'（{mode}，cron: {value.get("cron", "")}）{value.get("title") or value.get("prompt", "")}'
                f'\n   prompt: {value.get("prompt", "")}'
            )
            if value.get('error'):
                line += f'；错误：{value["error"]}'
            lines.append(line)
        return '\n'.join(lines)

    def execute(
        self,
        action: str | None = None,
        prompt: str | None = None,
        cron: str | None = None,
        recurring: bool = False,
        task_id: str | None = None,
        result_consumer=None,
        __conversation_id__: str | None = None,
        title: str | None = None,
        **kwargs,
    ) -> str:
        if result_consumer is None:
            result_consumer = noop_consumer
        if not __conversation_id__:
            result_consumer('定时任务只能用于已保存的 Web 会话', False)
            return '定时任务不可用：必须关联一个已保存的 Web 会话。'
        # 延迟导入，避免 tools → server.engine → tools 的导入环。
        from server.scheduler import CronError, LocalCron
        manager = _schedule_manager()

        act = (action or '').strip().lower()
        if act == 'create':
            text = (prompt or '').strip()
            expression = (cron or '').strip()
            if not text:
                result_consumer('schedule: create 需要 prompt', False)
                return '参数错误：create 必须提供非空 prompt。'
            if not expression:
                result_consumer('schedule: create 需要 cron', False)
                return '参数错误：create 必须提供 cron。'
            if not isinstance(recurring, bool):
                result_consumer('schedule: recurring 必须是布尔值', False)
                return '参数错误：recurring 必须是布尔值。'
            if title is not None and not isinstance(title, str):
                result_consumer('schedule: title 必须是字符串', False)
                return '参数错误：title 必须是字符串。'
            try:
                LocalCron(expression)  # 及早给出明确参数错误
                task = manager.create(__conversation_id__, text, expression, recurring, title=title)
            except CronError as exc:
                result_consumer(f'schedule: cron 无效：{exc}', False)
                return f'参数错误：cron 无效：{exc}'
            kind = '循环任务（3 天后自动过期）' if recurring else '一次性任务'
            result_consumer(f'已创建{kind} #{task["id"]}')
            return self._snapshot_text(manager.get_namespace(__conversation_id__))

        if act == 'list':
            rows = manager.get_namespace(__conversation_id__)
            result_consumer(f'当前共 {len(rows)} 条计划任务')
            return self._snapshot_text(rows)

        if act == 'cancel':
            tid = (task_id or '').strip()
            if not tid:
                result_consumer('schedule: cancel 需要 task_id', False)
                return '参数错误：cancel 必须提供 task_id。'
            task = manager.cancel(__conversation_id__, tid)
            if task is None:
                result_consumer(f'schedule: 任务 {tid} 不存在', False)
                return f'参数错误：任务 {tid} 不存在，请先用 list 查看。'
            result_consumer(f'已取消计划任务 #{tid}')
            return self._snapshot_text(manager.get_namespace(__conversation_id__))

        result_consumer(f'schedule: 未知 action {action!r}', False)
        return f'参数错误：action 只能是 create / list / cancel，收到：{action!r}。'

    def state_snapshot(self, conversation_id: str, state_store=None) -> list[dict[str, Any]]:
        """供引擎推送 state 段；计划任务不使用 SQLite state_store。"""
        return _schedule_manager().get_namespace(conversation_id)


SCHEDULE_TOOL = ScheduleTool()
