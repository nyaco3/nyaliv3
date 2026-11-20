"""待办事项工具：agent 的任务规划与进度反馈。

agent 通过本工具为自己的工作规划待办（不是用户的待办清单），并把执行进度
实时反馈到前端「状态」卡片（Web 引擎在工具执行后自动推送 state 流段）。

存储：会话级通用 KV 状态（namespace='todo'），key=todo_id，value 为
    {'title': str, 'detail': str | None,
     'status': 'pending'|'in_progress'|'completed'|'cancelled',
     'created_at': float}

一致性约定：**唯一写入口是本工具**。前端只读展示、用户不直接修改状态，
保证 agent 上下文（每次操作返回完整快照）与存储状态天然一致。

action 集合（每次操作返回完整待办列表，模型始终持有最新状态）：
    create   —— 用 todo 数组整体覆盖重建列表（todos: [{title, detail?, status?}]，
                 id 自动分配 t1、t2…；传空数组 [] 即清空全部）
    start    —— 开始执行某条（status → in_progress）
    complete —— 完成某条（status → completed）
    update   —— 修改已有待办（todo_id 必填；title / detail / status 均可改）
    cancel   —— 抛弃某条（status → cancelled，前端灰色删除线展示，不删除）
    finish   —— 把全部 pending / in_progress 一次标记为 completed
    list     —— 查看全部待办（模型可随时主动同步状态）
"""
from __future__ import annotations

import threading
import time
from typing import Any

from .base_tool import Tool

# 状态常量
PENDING = 'pending'
IN_PROGRESS = 'in_progress'
COMPLETED = 'completed'
CANCELLED = 'cancelled'
VALID_STATUS = (PENDING, IN_PROGRESS, COMPLETED, CANCELLED)
STATUS_LABEL = {
    PENDING: '待办',
    IN_PROGRESS: '进行中',
    COMPLETED: '已完成',
    CANCELLED: '已抛弃',
}

# CLI / 无会话兜底：进程内临时存储（仅当前进程可见，不持久化）。
# Web 正常路径由引擎注入 __state_store__（SQLite），本兜底仅供
# cli_test.py 等无会话场景使用。
_memory: dict[str, dict[str, dict[str, Any]]] = {}
_memory_lock = threading.Lock()


class TodoTool(Tool):
    """会话级待办事项工具（单工具多 action）。"""

    # 引擎在工具执行成功后自动推送该 namespace 的快照（state 流段）
    state_namespace = 'todo'

    # 只读语义：只写调用者自身的规划清单。子代理经引擎注入的作用域状态视图
    # （server/subagent.py::SubagentStateStore）拥有独立清单，不会覆盖主代理待办，
    # 因此 read 子代理也可以用它规划多步探索。
    read_only = True

    _display_name = '待办'

    @property
    def name(self) -> str:
        return 'todo'

    @property
    def description(self) -> str:
        return (
            '为你自己的任务规划待办事项并跟踪进度（这不是用户的待办清单）。'
            '接到复杂任务时，先用 `action="create"` 传入 todos 数组'
            '（[{title, detail?, status?}]）一次性规划完整任务清单，'
            'create 会整体覆盖旧清单（传空数组 [] 即清空）；'
            '执行每条前用 `action="start"` 标记开始，完成后用 `action="complete"` 标记完成；'
            '多个互不依赖的状态更新应并行调用 todo，例如把“完成 #1”和“开始 #2”两个调用并行发送；'
            '只有后一个操作依赖前一个结果时才串行调用；'
            '放弃某条用 `action="cancel"`（标记为已抛弃，不删除）；'
            '收尾时可用 `action="finish"` 把全部未完成项一键标记完成；'
            '随时可用 `action="list"` 查看当前全部待办。'
            '每次操作都会返回最新待办列表（含状态）。'
            'action 可选值：create / start / complete / update / cancel / finish / list。'
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            'action': {
                'type': 'string',
                'enum': ['create', 'start', 'complete', 'update', 'cancel', 'finish', 'list'],
                'description': (
                    '操作类型：create=用 todos 数组整体覆盖重建清单；'
                    'start=开始执行（状态→进行中）；complete=标记完成；'
                    'update=修改标题/详情/状态；cancel=抛弃某条（状态→已抛弃）；'
                    'finish=全部未完成项标记完成；list=查看全部'
                ),
            },
            'todos': {
                'type': 'array',
                'items': {
                    'type': 'object',
                    'properties': {
                        'title': {'type': 'string', 'description': '待办标题（必填）'},
                        'detail': {'type': 'string', 'description': '待办详情/执行要点（可选）'},
                        'status': {
                            'type': 'string',
                            'enum': list(VALID_STATUS),
                            'description': '初始状态（可选，默认 pending）',
                        },
                    },
                    'required': ['title'],
                },
                'description': (
                    'create 专用：新的完整待办数组（整体覆盖旧清单，传空数组即清空）；'
                    'id 自动分配 t1、t2…（按数组顺序）'
                ),
            },
            'todo_id': {
                'type': 'string',
                'description': (
                    '待办 id（如 t1、t2），start / complete / update / cancel 必填；'
                    'create / finish / list 不需要'
                ),
            },
            'title': {
                'type': 'string',
                'description': '待办标题（update 时可选，仅修改该字段）',
            },
            'detail': {
                'type': 'string',
                'description': '待办详情/执行要点（可选；update 时可置空字符串清空）',
            },
            'status': {
                'type': 'string',
                'enum': list(VALID_STATUS),
                'description': '目标状态（仅 update 使用；也可直接用 start / complete / cancel）',
            },
        }

    # ---------- 存储访问（引擎注入 / 内存兜底） ----------

    @staticmethod
    def _load_all(store, cid: str | None) -> dict[str, dict[str, Any]]:
        """读取当前全部待办：{todo_id: value}，按创建顺序（dict 保序）。"""
        if store is not None and cid:
            rows = store.get_namespace(cid, TodoTool.state_namespace)
            return {
                r['key']: (r['value'] if isinstance(r['value'], dict) else {})
                for r in rows
            }
        # 内存兜底（CLI / 无会话）
        with _memory_lock:
            return dict(_memory.get(cid or 'cli', {}))

    def _save(self, store, cid: str | None, key: str, value: dict[str, Any]) -> None:
        if store is not None and cid:
            store.set_state(cid, self.state_namespace, key, value)
        else:
            with _memory_lock:
                _memory.setdefault(cid or 'cli', {})[key] = value

    def _clear(self, store, cid: str | None) -> None:
        if store is not None and cid:
            store.clear_namespace(cid, self.state_namespace)
        else:
            with _memory_lock:
                _memory.pop(cid or 'cli', None)

    # ---------- 结果组装 ----------

    @staticmethod
    def _snapshot_text(todos: dict[str, dict[str, Any]]) -> str:
        """把待办列表组装成给模型看的文本（含状态，按创建顺序）。"""
        if not todos:
            return '当前没有待办事项。'
        lines = [f'当前待办（{len(todos)} 条，按创建顺序）：']
        for i, (tid, v) in enumerate(todos.items(), 1):
            title = str(v.get('title') or '（无标题）')
            status = v.get('status', PENDING)
            line = f'{i}. [{STATUS_LABEL.get(status, status)}] {tid} {title}'
            detail = v.get('detail')
            if detail:
                line += f'（{detail}）'
            lines.append(line)
        return '\n'.join(lines)

    # ---------- 执行 ----------

    def execute(
        self,
        action: str | None = None,
        todos: list | None = None,
        todo_id: str | None = None,
        title: str | None = None,
        detail: str | None = None,
        status: str | None = None,
        result_consumer=None,
        __state_store__=None,
        __conversation_id__: str | None = None,
        **kwargs,
    ) -> str:
        """执行一个 todo 操作。

        Args:
            action: 操作类型（create / start / complete / update / cancel / finish / list）。
            todos: create 专用的新待办数组（整体覆盖旧清单，空数组即清空）。
            todo_id: 待办 id（start / complete / update / cancel 必填）。
            title / detail / status: update 使用的字段。
            result_consumer: 友好提示回调（引擎 / CLI 注入）。
            __state_store__: 会话状态存储（ConversationStore），Web 引擎注入。
            __conversation_id__: 当前会话 id，Web 引擎注入；None 时走内存兜底。
        """
        act = (action or '').strip().lower()
        store = __state_store__
        cid = __conversation_id__
        if result_consumer is None:
            from .base_tool import noop_consumer
            result_consumer = noop_consumer

        # ---- create：整体覆盖重建 ----
        if act == 'create':
            if todos is None:
                result_consumer('todo: create 需要 todos 数组', False)
                return '参数错误：create 操作必须提供 todos 数组（可传空数组清空）。'
            if not isinstance(todos, list):
                result_consumer('todo: create 的 todos 必须是数组', False)
                return '参数错误：create 操作的 todos 参数必须是数组。'
            self._clear(store, cid)
            created = 0
            for i, item in enumerate(todos, 1):
                if not isinstance(item, dict):
                    continue
                t_title = str(item.get('title') or '').strip()
                if not t_title:
                    continue
                st = item.get('status') or PENDING
                if st not in VALID_STATUS:
                    st = PENDING
                self._save(store, cid, f't{i}', {
                    'title': t_title,
                    'detail': str(item.get('detail') or '').strip() or None,
                    'status': st,
                    'created_at': time.time(),
                })
                created += 1
            if created:
                result_consumer(f'已重建待办清单（{created} 条）')
            else:
                result_consumer('已清空待办清单')
            return self._snapshot_text(self._load_all(store, cid))

        # ---- start / complete / cancel：状态快捷操作 ----
        if act in ('start', 'complete', 'cancel'):
            target = {
                'start': IN_PROGRESS,
                'complete': COMPLETED,
                'cancel': CANCELLED,
            }[act]
            return self._set_status(store, cid, todo_id, target, result_consumer)

        # ---- update：通用修改 ----
        if act == 'update':
            if not todo_id:
                result_consumer('todo: update 需要 todo_id', False)
                return '参数错误：update 操作必须提供 todo_id。'
            todos_map = self._load_all(store, cid)
            if todo_id not in todos_map:
                result_consumer(f'todo: 待办 {todo_id} 不存在', False)
                return f'参数错误：待办 {todo_id} 不存在，请先用 list 查看当前待办。'
            new_status = (status or '').strip() if status is not None else None
            if new_status is not None and new_status not in VALID_STATUS:
                result_consumer(f'todo: 非法状态 {new_status!r}', False)
                return f'参数错误：status 只能是 {"/".join(VALID_STATUS)}。'
            if title is None and detail is None and new_status is None:
                result_consumer('todo: update 没有提供任何修改字段', False)
                return '参数错误：update 至少需要 title / detail / status 中的一个。'
            v = dict(todos_map[todo_id])
            if title is not None:
                v['title'] = (title or '').strip() or v.get('title')
            if detail is not None:
                v['detail'] = (detail or '').strip() or None
            if new_status is not None:
                v['status'] = new_status
            self._save(store, cid, todo_id, v)
            result_consumer(f'已更新待办 #{todo_id}')
            return self._snapshot_text(self._load_all(store, cid))

        # ---- finish：全部未完成项标记完成 ----
        if act == 'finish':
            todos_map = self._load_all(store, cid)
            changed: list[str] = []
            for tid, v in todos_map.items():
                if v.get('status') in (PENDING, IN_PROGRESS):
                    nv = dict(v)
                    nv['status'] = COMPLETED
                    self._save(store, cid, tid, nv)
                    changed.append(tid)
            if changed:
                result_consumer(f'已将 {len(changed)} 条未完成待办标记完成')
            else:
                result_consumer('当前没有未完成的待办')
            return self._snapshot_text(self._load_all(store, cid))

        # ---- list：查看全部 ----
        if act == 'list':
            todos_map = self._load_all(store, cid)
            if todos_map:
                result_consumer(f'当前共 {len(todos_map)} 条待办')
            else:
                result_consumer('当前没有待办')
            return self._snapshot_text(todos_map)

        # ---- 未知 action ----
        result_consumer(f'todo: 未知 action {action!r}', False)
        return (
            f'参数错误：action 必须是 create / start / complete / update / '
            f'cancel / finish / list 之一，收到：{action!r}。'
        )

    def _set_status(self, store, cid, todo_id: str | None, target: str, result_consumer) -> str:
        """start / complete / cancel 共用：把指定待办置为目标状态。"""
        if not todo_id:
            result_consumer('todo: 该操作需要 todo_id', False)
            return '参数错误：该操作必须提供 todo_id。'
        todos = self._load_all(store, cid)
        if todo_id not in todos:
            result_consumer(f'todo: 待办 {todo_id} 不存在', False)
            return f'参数错误：待办 {todo_id} 不存在，请先用 list 查看当前待办。'
        v = dict(todos[todo_id])
        v['status'] = target
        self._save(store, cid, todo_id, v)
        verb = {
            IN_PROGRESS: '开始执行',
            COMPLETED: '标记完成',
            CANCELLED: '抛弃',
        }.get(target, '更新')
        result_consumer(f'已{verb}待办 #{todo_id}')
        return self._snapshot_text(self._load_all(store, cid))


# 模块级单例：引擎 / 角色 Prompt 直接复用（无内部可变状态，线程安全）
TODO_TOOL = TodoTool()
