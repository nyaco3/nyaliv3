"""进程内会话计划任务调度器。

任务不落盘，服务重启即丢失。cron 使用用户本地时区的五段式表达式：
minute hour day-of-month month day-of-week。调度器只管理任务生命周期；实际
Agent 执行由应用启动时注入 runner，从而避免此模块依赖 Flask / Prompt 注册表。
"""
from __future__ import annotations

import copy
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any, Callable


class CronError(ValueError):
    """五段式 cron 表达式不合法。"""


class LocalCron:
    """小型标准五段式 cron 解析器（数值、*、列表、范围和步长）。"""

    _FIELDS = (
        ('minute', 0, 59),
        ('hour', 0, 23),
        ('day', 1, 31),
        ('month', 1, 12),
        ('weekday', 0, 7),  # 0 / 7 都表示周日
    )

    def __init__(self, expression: str) -> None:
        self.expression = (expression or '').strip()
        parts = self.expression.split()
        if len(parts) != 5:
            raise CronError('cron 必须是标准五段式：分 时 日 月 周。')
        self._values: list[set[int]] = []
        self._wildcards: list[bool] = []
        for raw, (name, low, high) in zip(parts, self._FIELDS):
            values, wildcard = self._parse_field(raw, name, low, high)
            if name == 'weekday':
                values = {0 if value == 7 else value for value in values}
            self._values.append(values)
            self._wildcards.append(wildcard)

    @staticmethod
    def _parse_number(raw: str, name: str, low: int, high: int) -> int:
        if not raw.isdigit():
            raise CronError(f'cron 的 {name} 字段包含非法值：{raw!r}')
        value = int(raw)
        if value < low or value > high:
            raise CronError(f'cron 的 {name} 字段必须在 {low}~{high} 之间。')
        return value

    @classmethod
    def _parse_field(cls, raw: str, name: str, low: int, high: int) -> tuple[set[int], bool]:
        raw = raw.strip()
        if not raw:
            raise CronError(f'cron 的 {name} 字段不能为空。')
        values: set[int] = set()
        wildcard = raw == '*'
        for item in raw.split(','):
            if not item:
                raise CronError(f'cron 的 {name} 字段存在空列表项。')
            base, slash, step_raw = item.partition('/')
            step = 1
            if slash:
                if not step_raw.isdigit() or int(step_raw) <= 0:
                    raise CronError(f'cron 的 {name} 步长必须是正整数。')
                step = int(step_raw)
            if base == '*':
                begin, end = low, high
            elif '-' in base:
                left, sep, right = base.partition('-')
                if not sep:
                    raise CronError(f'cron 的 {name} 范围格式错误。')
                begin = cls._parse_number(left, name, low, high)
                end = cls._parse_number(right, name, low, high)
                if begin > end:
                    raise CronError(f'cron 的 {name} 范围起点不能大于终点。')
            else:
                if slash:
                    raise CronError(f'cron 的 {name} 仅 * 或范围可使用步长。')
                value = cls._parse_number(base, name, low, high)
                values.add(value)
                continue
            values.update(range(begin, end + 1, step))
        return values, wildcard

    def matches(self, moment: datetime) -> bool:
        # Python weekday: Monday=0；cron weekday: Sunday=0。
        cron_weekday = (moment.weekday() + 1) % 7
        minute, hour, day, month, weekday = self._values
        if moment.minute not in minute or moment.hour not in hour or moment.month not in month:
            return False
        day_match = moment.day in day
        weekday_match = cron_weekday in weekday
        # 标准 cron：日和周同时限制时采用 OR；其中一个为 * 时只约束另一个。
        day_wild, weekday_wild = self._wildcards[2], self._wildcards[4]
        if day_wild and weekday_wild:
            return True
        if day_wild:
            return weekday_match
        if weekday_wild:
            return day_match
        return day_match or weekday_match

    def next_after(self, timestamp: float) -> float:
        """返回本地时区中严格晚于 timestamp 的下一次触发时间。"""
        now = datetime.fromtimestamp(timestamp).astimezone()
        candidate = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
        # 五年上限可覆盖合法常见表达式，同时避免异常输入导致无界 CPU 循环。
        for _ in range(5 * 366 * 24 * 60):
            if self.matches(candidate):
                return candidate.timestamp()
            candidate += timedelta(minutes=1)
        raise CronError('未来五年内没有匹配该 cron 的时间。')


class ScheduleManager:
    """内存任务表与后台触发器（线程安全）。"""

    RECURRING_TTL = 3 * 24 * 60 * 60

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._wake = threading.Condition(self._lock)
        self._tasks: dict[str, dict[str, dict[str, Any]]] = {}
        # 即使一次性任务完成后已从 _tasks 移除，也保留一次会话级完成水位，
        # 让轮询端可检测到后台写入的新对话消息。
        self._latest_run_at: dict[str, float] = {}
        self._runner: Callable[[dict[str, Any]], None] | None = None
        # 后台资源必须由生产入口显式启动。仅导入模块或构造测试 app 时，
        # 不创建线程池、不启动 dispatcher。
        self._executor: ThreadPoolExecutor | None = None
        self._thread: threading.Thread | None = None
        self._stop_requested = False

    @property
    def is_running(self) -> bool:
        """dispatcher 是否已显式启动且仍存活。"""
        with self._lock:
            return bool(self._thread and self._thread.is_alive())

    def configure(self, runner: Callable[[dict[str, Any]], None]) -> None:
        """注入实际执行器；配置本身不会启动任何后台线程。"""
        with self._wake:
            self._runner = runner
            self._wake.notify_all()

    def start(self) -> None:
        """幂等启动 dispatcher 与任务线程池。"""
        with self._wake:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_requested = False
            self._executor = ThreadPoolExecutor(
                max_workers=4,
                thread_name_prefix='schedule-job',
            )
            self._thread = threading.Thread(
                target=self._loop,
                name='schedule-dispatcher',
                daemon=True,
            )
            self._thread.start()

    def stop(self, *, wait: bool = True) -> None:
        """停止本实例后台资源；仅供隔离测试或宿主应用有序关闭使用。"""
        with self._wake:
            self._stop_requested = True
            thread = self._thread
            executor = self._executor
            self._wake.notify_all()
        if wait and thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        if executor is not None:
            executor.shutdown(wait=wait, cancel_futures=False)
        with self._wake:
            if self._thread is thread:
                self._thread = None
            if self._executor is executor:
                self._executor = None

    def create(
        self, conversation_id: str, prompt: str, cron: str, recurring: bool,
        title: str | None = None,
    ) -> dict[str, Any]:
        # 仅新增展示标题：旧调用自动从 prompt 派生，不改任务的完整 prompt / 调度语义。
        if title is not None and not isinstance(title, str):
            raise ValueError('title 必须是字符串或 None')
        short_title = ' '.join((title if title and title.strip() else prompt).split())[:120]
        parsed = LocalCron(cron)
        now = time.time()
        next_run = parsed.next_after(now)
        with self._wake:
            rows = self._tasks.setdefault(conversation_id, {})
            task_id = f's{len(rows) + 1}'
            while task_id in rows:
                task_id = f's{int(task_id[1:]) + 1}'
            task = {
                'id': task_id,
                'title': short_title,
                'prompt': prompt,
                'cron': parsed.expression,
                'recurring': bool(recurring),
                'status': 'scheduled',
                'created_at': now,
                'expires_at': now + self.RECURRING_TTL if recurring else None,
                'next_run_at': next_run,
                'last_run_at': None,
                'completed_at': None,
                'error': None,
                'pending_question_id': None,
                # 仅本次运行的来源标记：提前触发时随执行快照传给 runner，
                # 用于在注入给模型的 prompt 中明确说明由用户主动发起。
                'triggered_early': False,
                'triggered_at': None,
            }
            rows[task_id] = task
            self._wake.notify_all()
            return copy.deepcopy(task)

    def cancel(self, conversation_id: str, task_id: str) -> dict[str, Any] | None:
        with self._wake:
            task = self._tasks.get(conversation_id, {}).get(task_id)
            if task is None:
                return None
            if task['status'] not in ('completed', 'expired', 'cancelled'):
                task['status'] = 'cancelled'
                task['next_run_at'] = None
                task['pending_question_id'] = None
            self._wake.notify_all()
            return copy.deepcopy(task)

    def trigger_now(self, conversation_id: str, task_id: str) -> dict[str, Any] | None:
        """将可重试的任务立即排入执行队列，并标记为用户提前触发。"""
        with self._wake:
            task = self._tasks.get(conversation_id, {}).get(task_id)
            # running / waiting 任务已有不可中断的执行或挂起上下文，不能重复触发。
            if task is None or task['status'] not in ('scheduled', 'failed'):
                return None
            executor = self._executor
            if executor is None:
                raise RuntimeError('计划任务调度器尚未启动。')
            task['status'] = 'queued'
            task['next_run_at'] = None
            task['error'] = None
            task['triggered_early'] = True
            task['triggered_at'] = time.time()
            snapshot = copy.deepcopy(task)
            self._wake.notify_all()
        executor.submit(self._execute, conversation_id, task_id)
        return snapshot

    def remove(self, conversation_id: str, task_id: str) -> bool:
        """移除尚未执行的任务；运行中和挂起中的任务不可在此处中断。"""
        with self._wake:
            rows = self._tasks.get(conversation_id, {})
            task = rows.get(task_id)
            if task is None or task['status'] in ('running', 'waiting'):
                return False
            rows.pop(task_id, None)
            if not rows:
                self._tasks.pop(conversation_id, None)
            self._wake.notify_all()
            return True

    def get_namespace(self, conversation_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._tasks.get(conversation_id, {})
            return [
                {'key': tid, 'value': copy.deepcopy(task), 'updated_at': task.get('last_run_at') or task['created_at']}
                for tid, task in rows.items()
            ]

    def get_latest_run_at(self, conversation_id: str) -> float:
        """返回会话最近一次后台任务收尾时间（任务已删除时也可查询）。"""
        with self._lock:
            return self._latest_run_at.get(conversation_id, 0.0)

    def remove_conversation(self, conversation_id: str) -> None:
        with self._wake:
            self._tasks.pop(conversation_id, None)
            self._latest_run_at.pop(conversation_id, None)
            self._wake.notify_all()

    def mark_running(self, conversation_id: str, task_id: str) -> bool:
        with self._lock:
            task = self._tasks.get(conversation_id, {}).get(task_id)
            if task is None or task['status'] == 'cancelled':
                return False
            task['status'] = 'running'
            task['error'] = None
            task['pending_question_id'] = None
            return True

    def finish(
        self, conversation_id: str, task_id: str, *, error: str | None = None,
        pending_question_id: str | None = None,
    ) -> None:
        now = time.time()
        with self._wake:
            task = self._tasks.get(conversation_id, {}).get(task_id)
            if task is None or task['status'] == 'cancelled':
                return
            task['last_run_at'] = now
            # 水位独立于任务行生命周期：一次性任务成功后虽会立即删除，
            # 但前端仍需据此发现该轮后台对话的新增消息。
            self._latest_run_at[conversation_id] = now
            task['error'] = error
            if pending_question_id:
                task['status'] = 'waiting'
                task['pending_question_id'] = pending_question_id
                task['next_run_at'] = None
            elif not task['recurring']:
                # 一次性任务成功结束后不再有任何触发可能，直接从内存状态移除；
                # 失败的任务仍保留，便于用户查看错误并选择重新触发或取消。
                if error:
                    task['status'] = 'failed'
                    task['completed_at'] = now
                    task['next_run_at'] = None
                else:
                    rows = self._tasks.get(conversation_id, {})
                    rows.pop(task_id, None)
                    if not rows:
                        self._tasks.pop(conversation_id, None)
            elif task['expires_at'] <= now:
                task['status'] = 'expired'
                task['next_run_at'] = None
            else:
                try:
                    next_run = LocalCron(task['cron']).next_after(now)
                except CronError as exc:
                    task['status'] = 'failed'
                    task['error'] = str(exc)
                    task['next_run_at'] = None
                else:
                    if next_run > task['expires_at']:
                        task['status'] = 'expired'
                        task['next_run_at'] = None
                    else:
                        task['status'] = 'scheduled'
                        task['next_run_at'] = next_run
            self._wake.notify_all()

    def drop_if_exists(self, conversation_id: str, task_id: str) -> None:
        """会话已删除时从内存中移除任务。"""
        with self._wake:
            self._tasks.get(conversation_id, {}).pop(task_id, None)
            if not self._tasks.get(conversation_id):
                self._tasks.pop(conversation_id, None)
            self._wake.notify_all()

    def _loop(self) -> None:
        while True:
            due: list[tuple[str, str]] = []
            with self._wake:
                if self._stop_requested:
                    return
                now = time.time()
                nearest: float | None = None
                for cid, rows in list(self._tasks.items()):
                    for task_id, task in list(rows.items()):
                        if task['status'] != 'scheduled':
                            continue
                        if task['recurring'] and task['expires_at'] <= now:
                            task['status'] = 'expired'
                            task['next_run_at'] = None
                            continue
                        next_run = task.get('next_run_at')
                        if next_run is not None and next_run <= now:
                            task['status'] = 'queued'
                            due.append((cid, task_id))
                        elif next_run is not None and (nearest is None or next_run < nearest):
                            nearest = next_run
                if not due:
                    timeout = 60.0 if nearest is None else max(0.05, min(nearest - now, 60.0))
                    self._wake.wait(timeout=timeout)
                    continue
                executor = self._executor
            if executor is None:
                return
            for cid, task_id in due:
                executor.submit(self._execute, cid, task_id)

    def _execute(self, conversation_id: str, task_id: str) -> None:
        with self._lock:
            task = self._tasks.get(conversation_id, {}).get(task_id)
            runner = self._runner
            if task is None or task['status'] != 'queued':
                return
            snapshot = copy.deepcopy(task)
        if runner is None:
            self.finish(conversation_id, task_id, error='计划任务执行器尚未初始化。')
            return
        try:
            runner({**snapshot, 'conversation_id': conversation_id})
        except Exception as exc:  # runner 必须不让后台线程静默死亡
            self.finish(conversation_id, task_id, error=f'{type(exc).__name__}: {exc}')


# 兼容直接使用工具的兜底实例；构造本身不启动线程。
# Flask app 使用各自注入的 SCHEDULE_MANAGER，不再改写本实例 runner。
schedule_manager = ScheduleManager()
