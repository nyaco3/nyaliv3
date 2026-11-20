"""fold_context：让模型申请折叠旧上下文（工具输出 + 大参数 + 旧思考），**需用户批准**。

折叠只改「发给模型的视图」，不删除任何已保存的消息（见 ``compaction.py``）。
用户在确认卡片上点「允许」后，引擎调用 ``resume_execute``，直接更新当前
``MessageSeq`` 上的折叠线并写入会话 KV，因此**下一轮请求**就使用折叠后的视图。

护栏：
* 需用户批准（``web_interactive`` + ``confirm_interactive``）：沿用全局权限策略
  （每次询问 / 完全放行 / 审批模型）。``execute`` 永远不直接折叠；
* 只前进不后退：不会撤销用户在前端滑条上设定的折叠线；
* 最后一轮永远受保护（``keep_rounds >= 1``）；当前回合内的思考不会被移除；
* 仅主对话可用（``main_scope_only``）：子代理与主对话共用 conversation_id 但各有独立
  seq，让它写折叠线会把子代理消息的指纹污染进主会话；``resume_execute`` 内再校验一次
  seq 上是否挂载了主对话折叠线；
* 幂等：没有更多可折叠内容时不改任何状态。
"""
from __future__ import annotations

from typing import Any

import compaction

from .base_tool import Tool, noop_consumer

KEEP_ROUNDS_MAX = 200

# 指引只讲「何时申请 + 边界」；折叠机制与保留范围由 FoldContextTool.description
# 单一承载，避免同一规则在 system 与 schema 两处演进后互相矛盾。
CONTEXT_FOLD_SYSTEM_GUIDE = (
    '# 上下文折叠\n'
    '完成一项大型任务并把重要结论写进正文后，或对话很长、上下文逼近窗口上限、'
    '用户要求释放上下文时，可调用 `fold_context` 申请折叠（需要用户批准；'
    '只改模型视图，对话记录本身不会被删除）。折叠机制与保留范围见该工具的函数定义。\n'
    '- 折叠前先把仍需要的结论写进正文；被清空的内容只能重新执行对应工具取回，'
    '不要凭占位符猜测。\n'
    '- 折叠改变历史前缀，可能降低缓存命中率（不保证只发生一次 miss）；'
    '确有必要才申请，被拒绝后不要重复申请。'
)


class FoldContextTool(Tool):
    """申请折叠较早轮次的工具输出 / 大参数 / 旧思考，释放上下文窗口（需用户批准）。"""

    _display_name = '折叠上下文'
    required_parameters = ('question',)
    additional_properties = False
    # 需用户批准：引擎产出 confirm 段并挂起，用户回答后调用 resume_execute
    web_interactive = True
    confirm_interactive = True
    # 子代理必须过滤：见模块文档。subagent.py 据此属性移除本工具。
    main_scope_only = True

    @property
    def name(self) -> str:
        return 'fold_context'

    @property
    def description(self) -> str:
        return (
            '申请折叠较早轮次的上下文以释放窗口（需要用户批准；只影响你看到的历史，不删除记录）。'
            '「一轮」= 你的一次回复及其工具调用与结果。折叠线之前：体积大的工具输出被清空只留成败，'
            '大参数里的长字符串只保留开头约 100 字符，较早回合的思考被移除；'
            '工具名、你的正文与用户消息不变。'
            '最近 keep_rounds 轮与当前回合内的思考保持原样。折叠改变历史前缀，可能降低缓存命中率，'
            '不保证只有一次 miss。完成大型任务并记录重要结论后也适合申请；'
            '或在对话很长、上下文接近上限、用户要求时使用，不要频繁调用。'
            '折叠前先把需要的结论写进正文；折叠后需要旧工具输出的细节只能重新执行对应工具。'
            '用户批准后返回折叠了多少轮 / 多少条内容。'
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            'question': {
                'type': 'string',
                'description': (
                    '向用户说明为什么需要折叠、预计效果（展示在批准卡片上，如「上下文已用 80%，'
                    '折叠较早的文件读取结果」）。'
                ),
            },
            'keep_rounds': {
                'type': 'integer',
                'minimum': 1,
                'maximum': KEEP_ROUNDS_MAX,
                'default': compaction.DEFAULT_KEEP_ROUNDS,
                'description': (
                    '保留最近几轮原样不折叠（最后一轮算 1）。'
                    f'默认 {compaction.DEFAULT_KEEP_ROUNDS}。'
                ),
            },
        }

    def confirm_payload(self, t_args: dict[str, Any]) -> dict[str, Any]:
        keep = t_args.get('keep_rounds', compaction.DEFAULT_KEEP_ROUNDS)
        if isinstance(keep, bool) or not isinstance(keep, int):
            keep = compaction.DEFAULT_KEEP_ROUNDS
        return {'cmd': f'保留最近 {keep} 轮不折叠', 'cmd_label': '折叠范围'}

    def execute(self, result_consumer=None, **kwargs) -> dict[str, Any]:
        # 折叠必须经用户批准；任何绕过确认流程的直接调用都拒绝
        consumer = result_consumer or noop_consumer
        message = '折叠上下文需要用户批准，仅 Web 对话可用'
        consumer(message, False)
        return {'ok': False, 'error': message}

    def resume_execute(
        self,
        answer: str,
        keep_rounds: int = compaction.DEFAULT_KEEP_ROUNDS,
        question: str | None = None,
        result_consumer=None,
        **kwargs,
    ) -> dict[str, Any]:
        """处理用户在确认卡片上的选择（约定 answer ∈ {'允许', '拒绝'}）。"""
        consumer = result_consumer or noop_consumer
        if (answer or '').strip() != '允许':
            message = '用户拒绝了折叠上下文，历史保持不变'
            consumer('已拒绝折叠上下文', False)
            return {'ok': False, 'denied': True, 'message': message}

        unexpected = sorted(key for key in kwargs if not key.startswith('__'))
        if unexpected:
            raise ValueError('包含未知参数：' + '、'.join(unexpected))
        if isinstance(keep_rounds, bool) or not isinstance(keep_rounds, int):
            raise ValueError('keep_rounds 必须是整数')
        if not 1 <= keep_rounds <= KEEP_ROUNDS_MAX:
            raise ValueError(f'keep_rounds 必须在 1 – {KEEP_ROUNDS_MAX} 之间')

        seq = kwargs.get('__message_seq__')
        if seq is None or getattr(seq, 'compaction', None) is None:
            message = '当前上下文不支持折叠（仅主对话可用）'
            consumer(message, False)
            return {'ok': False, 'error': message}

        msgs = compaction.non_system(seq.to_list(include_tool_results=True))
        state, changed = compaction.advance(
            msgs, keep_rounds,
            store=kwargs.get('__state_store__'),
            conversation_id=kwargs.get('__conversation_id__'),
            seq=seq,
        )
        info = compaction.describe(state, msgs)
        if changed:
            message = (
                f'已折叠前 {info["fold_before_round"]} 轮：'
                f'{info["folded_tool_outputs"]} 条工具输出、{info["folded_arguments"]} 处大参数、'
                f'{info["dropped_reasoning"]} 段思考。'
                '被清空的工具输出需要细节请重新执行对应工具。'
            )
        else:
            message = (
                '没有更多可折叠的内容'
                + (f'（折叠线已在第 {info["fold_before_round"]} 轮）' if info['active'] else '')
                + '。'
            )
        consumer(message, True)
        return {
            'ok': True,
            'changed': changed,
            'message': message,
            'fold_before_round': info['fold_before_round'],
            'total_rounds': info['total_rounds'],
            'folded_tool_outputs': info['folded_tool_outputs'],
            'folded_arguments': info['folded_arguments'],
            'dropped_reasoning': info['dropped_reasoning'],
        }


FOLD_CONTEXT_TOOL = FoldContextTool()
