"""通用子代理工具。

主代理调用它时，引擎会启动一个子代理循环执行指定的子任务，并把子代理的
实时工作过程（思考 / 正文 / 工具调用）以 `subagent` 流段逐段推送给前端展示；
子代理结束后，最终结论作为本工具的调用结果写回主对话历史，供主代理继续决策。

三种类型（``type`` 参数，必填）：
- ``read``：只读探索。独立上下文，只携带 ``read_only=True`` 的工具；
- ``work``：执行改动。独立上下文，携带子代理可用的完整工具集；
- ``fork``：分叉。继承主代理完整上下文（消息历史 + 工具 schema 逐字节一致，
  以命中前缀缓存），沿用主代理模型，默认继承推理强度；可显式指定 effort（可能降低缓存命中）。

模型选择：``read`` / ``work`` 从用户在设置页配置的「子代理模型列表」中选择
（列表与说明由引擎注入主代理 system，见 server/subagent.py）；留空沿用主模型。

双模式：
- Web（server/engine.py）：工具标记 `streaming=True`，引擎识别后**不调用**
  execute()，改走流式路径 `_execute_subagent_stream`（逐段包装为 subagent 段）；
- CLI：无流式前端，通过注入的 `__subagent_runner__` 同步执行，
  execute() 收集完整子循环后返回最终结论文本；未注入时返回友好错误。

本工具的 schema 与描述刻意保持**静态**（不随设置变化）：工具列表位于 Prompt
Cache 前缀最前端，静态 schema 让所有会话的前缀保持稳定。
"""

from typing import Any

from tools.base_tool import Tool, noop_consumer

SUBAGENT_TYPE_READ = 'read'
SUBAGENT_TYPE_WORK = 'work'
SUBAGENT_TYPE_FORK = 'fork'
SUBAGENT_TYPES = (SUBAGENT_TYPE_READ, SUBAGENT_TYPE_WORK, SUBAGENT_TYPE_FORK)
SUBAGENT_EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')


class SubagentTool(Tool):
    """通用子代理工具（Web 流式 / CLI 同步双模式）。"""

    # 流式标记：Web 引擎识别后走流式路径（_execute_subagent_stream），
    # 不调用 execute()；CLI 无此概念，execute() 走注入的 runner。
    streaming = True

    _display_name = '子代理'

    required_parameters = ('task', 'type')

    @property
    def name(self) -> str:
        return 'subagent'

    @property
    def description(self) -> str:
        return (
            '启动一个子代理执行子任务。完成后只把它的最终结论作为本工具结果交还给你'
            '（你看不到它的中间过程）。type（必填）决定子代理形态：'
            'read=只读探索，不继承你的上下文，只携带只读工具（读文件 / 搜索 / 列目录等），'
            '适合调研、定位代码、汇总信息；'
            'work=执行改动，不继承你的上下文，携带可写工具集，'
            '适合边界清晰、可独立完成的实现或批量处理；'
            'fork=分叉，继承你当前的完整上下文与工具，沿用你自己的模型，默认继承推理强度，'
            '只在子任务确实离不开当前上下文、又难以在 task 里交代清楚时使用。'
            '非必须不要使用 fork：能把背景写进 task 的任务优先用 read / work'
            '（上下文干净、可以按任务选择更合适的模型）。'
            'parallel 为可选布尔值：true 允许本次调用并行，false 强制串行；'
            '未提供时沿用 read 可并行、work / fork 串行的规则。'
            '仅对互不依赖、不会冲突的任务设置 true；并行 fork 继承进入并行组时的父历史，'
            '不包含同组兄弟结果；仍受全局并发开关和上限约束，不绕过授权。CLI 仍同步执行。'
            'read / work 的 task 必须自包含：写清目标、相关路径与背景、输入输出与成功标准。'
            'model：read / work 时从系统提示词「子代理模型」列表中按说明选择；'
            '留空表示沿用你自己的模型，仅作没有合适选项时的最后回退。'
            'effort 可选 low/medium/high/xhigh/max；优先级为显式 effort > 模型预设 > 父代理。'
            'fork 也允许显式 effort，但改变强度可能降低继承上下文的缓存命中率。'
            '子代理不能再启动子代理；需要授权的操作（执行命令、删除文件等）同样会请求用户确认。'
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            'task': {
                'type': 'string',
                'description': (
                    '子任务描述。read / work：自包含地写清目标、相关路径与背景、'
                    '输入输出与成功标准；fork：可以直接引用上文。'
                ),
            },
            'type': {
                'type': 'string',
                'enum': list(SUBAGENT_TYPES),
                'description': (
                    '子代理类型：read=只读探索；work=可写执行；'
                    'fork=继承当前上下文（非必须不要使用）。'
                ),
            },
            'parallel': {
                'type': 'boolean',
                'description': (
                    '（可选）是否允许本次子代理调用并行。true=允许（包括 work / fork），'
                    'false=强制串行；未提供则回退为 read 可并行、work / fork 串行。'
                    '仅对无依赖、无写入冲突的任务启用；并行 fork 不含同组兄弟结果。'
                    '仍受全局并发开关、分组及上限约束，授权照常；CLI 仍同步执行。'
                ),
            },
            'model': {
                'type': 'string',
                'description': (
                    '（可选）子代理模型 ID，从系统提示词「子代理模型」列表中按说明选择；'
                    '留空=沿用你自己的模型（仅作最后回退）。type=fork 时忽略。'
                ),
            },
            'effort': {
                'type': 'string',
                'enum': list(SUBAGENT_EFFORTS),
                'description': (
                    '（可选）推理强度，覆盖模型预设和父代理继承值。low=几乎不思考；'
                    'medium=简单文本；high=大部分 Agent 任务；xhigh=复杂设计；'
                    'max=极复杂且预算充足，不保证完美。fork 改强度可能降低缓存命中。'
                ),
            },
            'system': {
                'type': 'string',
                'description': '（可选）附加系统指令，约束子代理的行为。',
            },
            'cwd': {
                'type': 'string',
                'description': '（可选）子代理工作目录，缺省使用主会话工作目录。',
            },
        }

    def execute(self, result_consumer=None, **kwargs) -> str | dict:
        """同步模式（CLI）：通过注入的 __subagent_runner__ 跑完整子循环。"""
        result_consumer = result_consumer or noop_consumer
        runner = kwargs.get('__subagent_runner__')
        if runner is None:
            msg = '子代理执行器不可用（未注入 __subagent_runner__）'
            result_consumer(msg, False)
            return {'ok': False, 'msg': msg}
        # parallel 只影响 Web 调度；CLI 本就同步，不转发给旧 runner。
        if 'parallel' in kwargs and not isinstance(kwargs['parallel'], bool):
            msg = 'parallel 必须是布尔值 true / false；不指定时请省略该参数'
            result_consumer(msg, False)
            return {'ok': False, 'msg': msg}
        effort = kwargs.get('effort')
        if effort is not None and effort not in SUBAGENT_EFFORTS:
            msg = 'effort 必须是 low / medium / high / xhigh / max 之一'
            result_consumer(msg, False)
            return {'ok': False, 'msg': msg}
        try:
            call = dict(
                task=kwargs.get('task', ''), type=kwargs.get('type'),
                system=kwargs.get('system'), model=kwargs.get('model'), cwd=kwargs.get('cwd'),
            )
            # 旧 CLI runner 未声明 effort 时，省略参数保持老调用兼容；显式强度绝不静默丢弃。
            if effort is not None:
                call['effort'] = effort
            result = runner(**call)
        except Exception as e:
            msg = f'子代理执行异常：{e}'
            result_consumer(msg, False)
            return {'ok': False, 'msg': msg}
        result_consumer('子代理任务完成')
        return result
