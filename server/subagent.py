"""子代理核心：类型 / 工具集 / 模型选择 / fork 分叉 / 状态隔离 / 结果提取。

三种子代理（``subagent`` 工具的 ``type`` 参数，见 tools/subagent_tool.py）：

    read  —— 独立上下文，只携带 ``read_only=True`` 的工具；
    work  —— 独立上下文，携带子代理可用的完整工具集（历史默认行为）；
    fork  —— 深拷贝主代理消息历史，system / tools / 模型 / 推理强度 / Prompt Cache
             路由键默认与主代理一致，只在分叉点之后追加内容，以命中前缀缓存。
             显式 effort 可覆盖父强度，但可能影响缓存命中；模型仍沿用父模型。

fork 的分叉点设计::

    主代理 seq                                fork seq
    system / 历史 / assistant(tool_calls)  ══  逐字节相同（含折叠线视图与图片回放档位）
    tool(同轮已执行的调用)                  ══  逐字节相同
                       ── 分叉点 ──           tool(本次 subagent 调用 → 中性占位)
                                              tool(同轮其后的调用 → 未执行占位)
                                              user(分叉指令：身份切换 + 任务 + 规则)

分叉指令走 **user 通道**（尾部追加一条 user 消息），tool 位置只留中性占位。

历史教训：最初把指令写进发起分叉的那次 subagent 调用的 tool 结果里（为了让 fork
仍处于同一工具回合、不改写前缀），实测模型两次都把它当成“子代理的返回值”，
并据此推断“fork 没跑起来”——tool 结果是最低权限通道（模型被训练成把它当数据而不是
指令），继承来的历史里这个位置本来就是主代理收返回值的位置，加强措辞无效。

缓存代价（已知并接受）：新的 user 消息会结束当前工具回合，多数上游此时会剥离本回合
更早的思考块，缓存边界因此退到“当前回合起点”；分叉点之前的历史回合照常命中。
回合越长，fork 首个请求未命中的部分越多（一次性，fork 后续轮次命中自己的前缀）。
度量：对比 fork 首个请求 usage 里的 prompt_cache_hit_tokens / prompt_cache_miss_tokens。

分叉指令是系统代主代理注入的，不是用户发言：首行固定为 ``FORK_DIRECTIVE_MARK``，
权限审批取“用户最近一条消息”时据此跳过（见 engine._latest_user_message）。

fork 不移除任何工具 schema（tools 列表是缓存前缀的最前端）；子代理不该调用的
工具（subagent 自身、仅主代理工具）在**调用时**由
``_ForkPrompt.get_tool_by_name`` 返回拒绝桩，引擎照常写回一条失败的工具结果。

供两处复用：Web 引擎（server/engine.py）的流式路径与 CLI 同步 runner。
"""

from __future__ import annotations

import copy as _copy
import json
from collections import Counter
from copy import copy
from typing import Any

from client import is_chatgpt, model_config
from message import MessageSeq
from observability import emit
from prompt.base_prompt import ScenarioPrompt
from tools import (
    CONTEXT_FOLD_SYSTEM_GUIDE,
    CONVERT_TO_MARKDOWN_TOOL,
    GENERATE_IMAGE_TOOL,
    READ_IMAGE_TOOL,
    VISUALIZATION_SYSTEM_GUIDE,
    VISUALIZE_TOOL,
    Tool,
)
from tools.base_tool import noop_consumer
from tools.subagent_tool import (
    SUBAGENT_EFFORTS,
    SUBAGENT_TYPE_FORK,
    SUBAGENT_TYPE_READ,
    SUBAGENT_TYPE_WORK,
    SUBAGENT_TYPES,
)

from .settings import current_subagent_models

# 子代理轮数上限：None 表示与主循环完全一致（不设独立上限）。
#
# 历史上这里硬编码为 20。深度任务（独立审计、批量排查）动辄十几二十轮工具
# 调用，跑满即被静默截断：run_agent 产出一条 error 段就返回，外层无法与
# 「正常跑完」区分，结论退化成子代理第一轮的开场白回写给主代理。
# 上限改为跟随调用方传入的 max_rounds（生产为 None，即不限），死循环由
# 主循环上限与用户取消（RunManager.cancel）兜底。
SUB_MAX_ROUNDS: int | None = None

SUBAGENT_TYPE_LABELS = {
    SUBAGENT_TYPE_READ: '只读',
    SUBAGENT_TYPE_WORK: '执行',
    SUBAGENT_TYPE_FORK: '分叉',
}

__all__ = [
    'FORK_DIRECTIVE_MARK',
    'FORK_STARTED_RESULT',
    'SUB_MAX_ROUNDS',
    'SUBAGENT_EFFORTS',
    'SUBAGENT_TYPES',
    'SUBAGENT_TYPE_FORK',
    'SUBAGENT_TYPE_LABELS',
    'SUBAGENT_TYPE_READ',
    'SUBAGENT_TYPE_WORK',
    'SubagentCallError',
    'SubagentStateStore',
    'clear_subagent_state',
    'create_fork_seq',
    'create_subagent_seq',
    'extract_subagent_result',
    'is_fork_directive',
    'load_subagent_models',
    'make_fork_prompt',
    'make_subagent_prompt',
    'render_subagent_guide',
    'resolve_subagent_call',
    'scoped_state_store',
    'state_namespaces',
    'summarize_subagent_progress',
]


class SubagentCallError(ValueError):
    """主模型的 subagent 调用参数不合法：作为失败的工具结果写回，不启动子代理。"""


# ── 工具集 ──────────────────────────────────────────────────────────

def _is_forbidden_subagent_tool(tool: Tool, *, allow_pending: bool = False) -> bool:
    """判断工具是否不允许子代理使用（read / work 移除；fork 调用时拒绝）。

    - ``subagent`` / 其他流式工具始终禁止，防止递归创建子代理；
    - CLI 阻塞式交互工具始终禁止，避免子循环卡在 ``input()``；
    - Web 挂起式工具仅在 Web 引擎显式声明 ``allow_pending=True`` 时保留，
      由引擎保存子代理上下文并通过 ``/api/answer`` 恢复。
    """
    if tool.name == 'subagent' or getattr(tool, 'streaming', False):
        return True
    # 仅主对话可用的工具（如 fold_context / schedule）：子代理与主对话共用
    # conversation_id，放行会污染主会话的折叠线、计划任务等会话级状态。
    if getattr(tool, 'main_scope_only', False):
        return True
    if getattr(tool, 'interactive', False):
        return True
    if getattr(tool, 'web_interactive', False) and not allow_pending:
        return True
    return False


def _gate_model_capabilities(
    tools: list[Tool], model: str | None, *, restore_image_generation: bool = False,
) -> list[Tool]:
    """按**子代理模型**的能力裁剪工具：非视觉模型不给 read_image，不支持生图的不给 generate_image。

    主 Prompt 是按主模型准备的；子代理换了模型后必须重新判定，否则非视觉子模型
    会被告知可以「直接查看图片」。
    """
    if not model:
        return tools
    try:
        cfg = model_config(model)
    except Exception:
        return tools
    drop: set[str] = set()
    if not cfg.get('supports_vision', True):
        drop.add(READ_IMAGE_TOOL.name)
    if not cfg.get('supports_image_generation', False):
        drop.add(GENERATE_IMAGE_TOOL.name)
    elif restore_image_generation and not any(t.name == GENERATE_IMAGE_TOOL.name for t in tools):
        tools.append(GENERATE_IMAGE_TOOL)
    return [t for t in tools if t.name not in drop]


def subagent_tools(
    parent: ScenarioPrompt,
    agent_type: str = SUBAGENT_TYPE_WORK,
    *,
    allow_pending: bool = False,
    model: str | None = None,
) -> list[Tool]:
    """read / work 子代理的实际工具集（fork 不走这里：它沿用主代理完整 schema）。"""
    tools = [
        t for t in parent._effective_tools()
        if not _is_forbidden_subagent_tool(t, allow_pending=allow_pending)
    ]
    if agent_type == SUBAGENT_TYPE_READ:
        tools = [t for t in tools if getattr(t, 'read_only', False)]
    return _gate_model_capabilities(
        tools, model,
        restore_image_generation=(agent_type == SUBAGENT_TYPE_WORK
                                  and getattr(parent, '_image_generation_limited_by_model', False)),
    )


class _SubagentPrompt(ScenarioPrompt):
    """read / work 子代理专用轻量 Prompt：固定 system 文本 + 过滤后的工具集。

    复用 ScenarioPrompt 基类的 build_tools / get_tool_by_name，
    供 run_agent 直接驱动子循环。
    """

    # 必须显式关闭基类的通用注入；否则 build_tools() / get_tool_by_name()
    # 会把刚过滤掉的 SubagentTool / 图片工具再次加回来。
    enable_subagent = False
    enable_read_image = False
    enable_image_generation = False
    enable_document_conversion = False

    def __init__(self, system_text: str, tools: list[Tool], cwd: str | None):
        self._system_text = system_text
        self.tools = tools
        self.cwd = cwd

    def build(self, **overrides) -> str:
        return self._system_text


def _constraint_block(agent_type: str) -> str:
    label = SUBAGENT_TYPE_LABELS.get(agent_type, agent_type)
    lines = [
        f'你是主代理委派的子代理（{label}），只负责下方任务；任务已由主代理分派，按描述直接执行。',
        '你不能启动其他子代理；请仅使用实际提供的工具完成任务。'
        'todo 是你自己的独立清单，不会影响主代理的待办。',
    ]
    if agent_type == SUBAGENT_TYPE_READ:
        lines.append(
            '你是只读子代理：只能读取与检索，不能修改任何文件或系统状态，也无法向用户提问；'
            '需要改动或存在疑问时，在结论中写明具体建议，由主代理处理。'
        )
    lines.append(
        '完成后用一条不调用任何工具的最终回复交付结论：写清结果、关键依据与遗留问题。'
        '它会作为工具结果交还主代理；主代理看不到你的中间过程，所以结论必须自包含。'
    )
    return '\n'.join(lines)


def make_subagent_prompt(
    parent: ScenarioPrompt,
    task: str,
    system_override: str | None = None,
    cwd: str | None = None,
    *,
    allow_pending: bool = False,
    agent_type: str = SUBAGENT_TYPE_WORK,
    model: str | None = None,
) -> ScenarioPrompt:
    """构造 read / work 子代理的 Prompt 实例。

    - 子 system = 主角色 system 视图（工具描述与实际子工具集一致，不含子代理
      模型指引 / 折叠说明等主代理专属块）+ 子代理约束 + 任务 + 可选附加指令；
    - 子工具集见 ``subagent_tools``：永远移除 subagent 与仅主代理工具，read 只留只读工具，
      并按子代理模型能力裁剪图片工具；
    - ``allow_pending=True`` 时保留 Web 挂起式工具，由 Web 引擎负责恢复；
    - cwd：显式传入优先，否则继承主角色 cwd。
    """
    tools = subagent_tools(
        parent, agent_type, allow_pending=allow_pending, model=model,
    )
    names = {t.name for t in tools}

    # 使用浅拷贝构建与实际子工具集一致的主角色 system，避免直接修改主 Prompt。
    # 通用注入开关按「最终工具集里有没有」重设：_effective_tools() 会把已开启但
    # 被过滤掉的通用工具重新加回来，导致 system 描述与真实工具集不一致。
    parent_view = copy(parent)
    parent_view.enable_subagent = False
    parent_view.tools = tools
    # read / work 不受前缀缓存约束：环境信息里的工作目录写子代理真实的 cwd
    parent_view.cwd = cwd or parent.cwd
    parent_view.enable_read_image = READ_IMAGE_TOOL.name in names
    parent_view.enable_image_generation = GENERATE_IMAGE_TOOL.name in names
    parent_view.enable_document_conversion = CONVERT_TO_MARKDOWN_TOOL.name in names
    # 浏览器仅主代理可用，避免构建 system 时再次注入已过滤工具及使用指引。
    parent_view.enable_browser = False
    parent_view.enable_read_video = False  # 主会话授权附件工具不得被自动重新注入。
    # fold_context 永远不给子代理；visualize 不在子工具集时（read）其说明也要移除。
    dropped_guides = {CONTEXT_FOLD_SYSTEM_GUIDE}
    if VISUALIZE_TOOL.name not in names:
        dropped_guides.add(VISUALIZATION_SYSTEM_GUIDE)
    parent_view.runtime_context_blocks = [
        block for block in list(getattr(parent, 'runtime_context_blocks', []))
        if block not in dropped_guides
    ]
    parts = [
        parent_view.build(),
        '# 子代理约束',
        _constraint_block(agent_type),
        '# 子代理任务',
        (task or '').strip() or '（无任务描述）',
    ]
    if system_override and system_override.strip():
        parts.append('# 附加指令\n' + system_override.strip())
    return _SubagentPrompt('\n\n'.join(parts), tools, cwd or parent.cwd)


def create_subagent_seq(prompt: ScenarioPrompt, task: str) -> MessageSeq:
    """创建 read / work 子代理首轮消息。

    子任务必须作为真实 ``user`` 消息发送，不能只嵌在 system 中。部分上游
    Responses→Claude 代理会自动把 Prompt Cache 断点放到最后一条用户消息；
    system-only 请求会让其找不到可标记内容，进而报 ``cache_control`` 为空。
    本地不写任何 cache_control，继续完全交由上游自动注入。
    """
    seq = MessageSeq()
    seq.system(prompt.build())
    seq.user((task or '').strip() or '请执行已分配的子代理任务。')
    return seq


# ── 子代理模型列表（设置页配置 → 主代理 system） ─────────────────────

def load_subagent_models(raw: list[dict] | None = None) -> list[dict[str, Any]]:
    """读取用户配置的子代理模型列表，过滤掉当前不可用（模型源已删除）的条目。

    model 始终为原 ID；OAuth 候选可附加仅在本次快照有效的 alias。
    任何读取失败都降级为空列表：最坏情况只是子代理只能沿用主模型。
    """
    if raw is None:
        raw = current_subagent_models()
    result: list[dict[str, Any]] = []
    oauth: dict[str, tuple[str, str]] = {}
    for item in raw or []:
        model = item.get('model') if isinstance(item, dict) else None
        if not isinstance(model, str) or not model:
            continue
        try:
            cfg = model_config(model)
        except Exception:
            continue
        if is_chatgpt(cfg):
            slug = cfg.get('api_model')
            profile = cfg['provider'].split(':', 2)[1].strip()
            if isinstance(slug, str) and slug.strip():
                oauth[model] = (profile, slug.strip())
        result.append({
            'model': model,
            'note': str(item.get('note') or '').strip(),
            'effort': item.get('effort') or None,
            'display_name': str(cfg.get('display_name') or '').strip(),
        })
    # 先保留所有真实 ID，再整批消歧，避免候选顺序决定归属。
    ids = {item['model'] for item in result}
    counts = Counter(slug for _, slug in oauth.values())
    proposed = {}
    for model, (profile, slug) in oauth.items():
        if counts[slug] == 1 and slug not in ids:
            proposed[model] = slug
        elif profile:
            proposed[model] = f'{profile}:{slug}'
    uses = Counter(proposed.values())
    for item in result:
        alias = proposed.get(item['model'])
        if alias and alias not in ids and uses[alias] == 1:
            item['alias'] = alias
    return result


def _call_name(item: dict[str, Any]) -> str:
    return item.get('alias') or item['model']


def render_subagent_guide(models: list[dict[str, Any]]) -> str:
    """渲染主代理 system 的「# 子代理模型」块。

    只承载 schema 无法表达的信息：开发者为每个模型撰写的选用说明。
    effort 五档释义、优先级与 fork 继承规则由 SubagentTool 的描述/参数描述
    单一承载，此处不再复述，避免同一规则两处演进后互相矛盾。
    """
    lines = ['# 子代理模型']
    if not models:
        lines.append(
            '开发者尚未配置子代理模型列表：调用 `subagent` 时请将 `model` 留空，'
            '子代理会沿用你自己当前的模型。'
        )
    else:
        lines.append(
            '为 read / work 子代理按任务性质与难度从下表选择 `model`'
            '（填写反引号内的调用名）；每条说明由开发者撰写，是你选择的依据：'
        )
        for item in models:
            extras = []
            display = item.get('display_name') or ''
            if display and display not in (item['model'], _call_name(item)):
                extras.append(display)
            if item.get('effort'):
                extras.append(f'推理强度 {item["effort"]}')
            head = f'`{_call_name(item)}`' + (f'（{" · ".join(extras)}）' if extras else '')
            lines.append(f'- {head}：{item.get("note") or "（无说明）"}')
        lines.append('`model` 留空只是没有合适选项时的最后回退，不要把它当作默认选择。')
    lines.append(
        'effort 五档释义与优先级、fork 的模型/强度继承规则见 `subagent` 函数定义；'
        '改动 fork 的 effort 会降低继承前缀的缓存命中率，非必须不要使用 fork。'
    )
    return '\n'.join(lines)


def resolve_subagent_call(
    args: dict[str, Any],
    *,
    parent_model: str,
    models: list[dict[str, Any]] | tuple = (),
    parent_effort: str | None = None,
) -> dict[str, Any]:
    """解析并校验主模型的 subagent 调用参数。

    Returns:
        ``{'type', 'task', 'system', 'cwd', 'model', 'effort', 'notes'}``：
        ``effort`` 优先显式参数、模型预设、parent_effort；旧调用不传 parent_effort 时
        为 None 表示由引擎继承父强度/思考开关。fork 默认忽略模型预设，保持父强度；
        ``notes`` 是需要告知主模型的说明（如 fork 忽略 model、显式 effort 的缓存影响）。

    Raises:
        SubagentCallError: type / task 缺失或非法、parallel 非布尔、model 不在子代理模型列表中。
    """
    if 'parallel' in args and not isinstance(args['parallel'], bool):
        raise SubagentCallError('parallel 必须是布尔值 true / false；不指定时请省略该参数')
    raw_type = args.get('type')
    if raw_type is None or (isinstance(raw_type, str) and not raw_type.strip()):
        raise SubagentCallError(
            '缺少 type 参数：必须是 read（只读探索）/ work（可写执行）/ fork（继承上下文）之一'
        )
    agent_type = raw_type.strip().lower() if isinstance(raw_type, str) else raw_type
    if agent_type not in SUBAGENT_TYPES:
        raise SubagentCallError(
            f'type 参数非法：{raw_type!r}，必须是 read / work / fork 之一'
        )
    task = args.get('task')
    if not isinstance(task, str) or not task.strip():
        raise SubagentCallError('缺少 task 参数：请写清子任务的目标、背景与成功标准')
    system = args.get('system')
    system = system.strip() if isinstance(system, str) and system.strip() else None
    cwd = args.get('cwd')
    cwd = cwd.strip() if isinstance(cwd, str) and cwd.strip() else None
    requested = args.get('model')
    requested = requested.strip() if isinstance(requested, str) else ''

    explicit_effort = args.get('effort')
    if explicit_effort is not None and explicit_effort not in SUBAGENT_EFFORTS:
        raise SubagentCallError('effort 必须是 low / medium / high / xhigh / max 之一')
    resolved = {
        'type': agent_type, 'task': task.strip(), 'system': system, 'cwd': cwd,
        'model': parent_model, 'effort': explicit_effort or parent_effort, 'notes': [],
    }
    if agent_type == SUBAGENT_TYPE_FORK:
        if requested and requested != parent_model:
            resolved['notes'].append(
                f'fork 固定沿用主代理模型 {parent_model}，已忽略 model={requested}'
            )
        if explicit_effort is not None:
            resolved['notes'].append(
                f'fork 显式 effort={explicit_effort}；改变父代理推理强度可能影响缓存键并降低前缀缓存命中率'
            )
        return resolved

    selected = requested or parent_model
    entry = next((m for m in models if m.get('model') == selected), None)
    if entry is None and requested:
        matches = [m for m in models if m.get('alias') == selected]
        if matches and selected == parent_model:
            raise SubagentCallError(
                f'调用名 {requested!r} 与主模型 ID 冲突，请用完整 ID {matches[0]["model"]!r}，'
                '或留空沿用主模型。'
            )
        if len(matches) == 1:
            entry = matches[0]
            selected = entry['model']
    if entry is None and selected != parent_model:
        if models:
            choices = '、'.join(f'`{_call_name(m)}`' for m in models)
            raise SubagentCallError(
                f'模型 {requested!r} 不在子代理模型列表中。可选：{choices}；'
                '留空则沿用你自己的模型。'
            )
        raise SubagentCallError(
            f'模型 {requested!r} 不可用：当前未配置子代理模型列表，请将 model 留空（沿用你自己的模型）。'
        )
    resolved['model'] = selected
    preset = entry.get('effort') if entry is not None else None
    resolved['effort'] = explicit_effort or preset or parent_effort
    return resolved


# ── fork：继承主代理上下文 ──────────────────────────────────────────

FORK_REJECT_NESTED = (
    '⛔ 已拒绝：你是 fork 出的子代理，不能再调用 subagent（禁止嵌套子代理）。'
    '请直接用现有工具完成任务，并以不调用任何工具的最终回复交付结论。'
)
FORK_REJECT_MAIN_ONLY = (
    '⛔ 已拒绝：{name} 仅主代理可用，fork 子代理不能调用。请继续完成你的任务。'
)
FORK_SKIPPED_CALL = (
    '（未执行：该调用与 subagent(type="fork") 同轮、排在分叉点之后，'
    '在子代理分支中不会执行；如任务需要，请自行重新调用。）'
)
# 发起分叉的那次 subagent 调用在 fork 分支里的 tool 结果：只是中性占位，
# 身份切换与任务全部在紧随其后的 user 指令里（tool 通道权限太低，见模块文档）。
FORK_STARTED_RESULT = (
    '（分叉已启动：从这里起是该子代理的分支。任务与规则见紧随其后的系统注入消息。）'
)
# 分叉指令（user 消息）的固定首行。既是给模型看的“非用户发言”声明，也是程序识别
# 依据：权限审批取“用户最近一条消息”时必须跳过它，否则系统注入的指令会被当成用户意图。
FORK_DIRECTIVE_MARK = '【系统注入 · 子代理分叉指令 · 非用户发言】'


def is_fork_directive(content: Any) -> bool:
    """该 user 消息内容是否是引擎注入的 fork 分叉指令。"""
    return isinstance(content, str) and content.startswith(FORK_DIRECTIVE_MARK)


class _RejectedTool(Tool):
    """fork 子代理调用禁用工具时的拒绝桩：不执行任何副作用，只返回拒绝说明。

    非 streaming / 非 web_interactive，引擎按普通工具执行并写回失败结果；
    展示名沿用原工具，前端工具卡与正常调用一致。
    """

    spill_exempt = True

    def __init__(self, original: Tool | None, name: str, message: str) -> None:
        self._original = original
        self._name = name
        self._message = message
        self._display_name = getattr(original, 'display_name', '') or name

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return getattr(self._original, 'description', '') or ''

    @property
    def parameters(self) -> dict[str, Any]:
        return {}

    def execute(self, result_consumer=None, **kwargs) -> str:
        (result_consumer or noop_consumer)(f'已拒绝：子代理不能调用 {self._name}', False)
        return self._message


class _ForkPrompt(ScenarioPrompt):
    """fork 子代理的 Prompt：system 与 tools 原样转发主代理，禁用工具调用时拒绝。

    - ``build()`` 返回主代理 system 原文（挂起恢复时重建 fork seq 的 system 用）；
    - ``build_tools()`` 与主代理本轮请求的 tools 完全一致；
    - ``get_tool_by_name()`` 对 subagent、仅主代理工具返回拒绝桩。
    """

    enable_subagent = False

    def __init__(self, parent: ScenarioPrompt, cwd: str | None) -> None:
        self._parent = parent
        self.cwd = cwd or parent.cwd
        self.tools = list(getattr(parent, 'tools', []))

    def build(self, **overrides) -> str:
        return self._parent.build()

    def _effective_tools(self) -> list[Tool]:
        return self._parent._effective_tools()

    def build_tools(self) -> list[dict[str, Any]]:
        return self._parent.build_tools()

    def get_tool_by_name(self, name: str) -> Tool | None:
        tool = self._parent.get_tool_by_name(name)
        if tool is None:
            return None
        if tool.name == 'subagent' or getattr(tool, 'streaming', False):
            return _RejectedTool(tool, tool.name, FORK_REJECT_NESTED)
        if _is_forbidden_subagent_tool(tool, allow_pending=True):
            return _RejectedTool(
                tool, tool.name, FORK_REJECT_MAIN_ONLY.format(name=tool.name),
            )
        return tool


def make_fork_prompt(
    parent: ScenarioPrompt, cwd: str | None = None,
) -> ScenarioPrompt:
    """构造 fork 子代理 Prompt（见 ``_ForkPrompt``）。"""
    return _ForkPrompt(parent, cwd)


def fork_directive(
    task: str,
    *,
    system_override: str | None = None,
    cwd: str | None = None,
    skipped: int = 0,
) -> str:
    """分叉指令：作为尾部 user 消息追加在 fork 分支末尾（见模块文档）。

    继承上下文后模型最容易把自己当成主代理，因此开头就做身份切换（首行是固定的
    ``FORK_DIRECTIVE_MARK``），并把「先别确认直接干活 / 只做本任务 / 禁止嵌套 /
    权限边界不变 / 如何交付结论」写成必须遵守的规则。
    """
    lines = [
        FORK_DIRECTIVE_MARK,
        '停下，先读完这条：你不是主代理。',
        '你是主代理刚刚通过 subagent(type="fork") 分叉出来的【子代理】。上方那次 subagent '
        '调用是主代理发出的，你就是被它启动的分支，要完成的就是它的 task（见下）。'
        '这条消息由系统代主代理注入，不是用户发言，也不改变用户已有的任何授权。',
        '- 上方全部历史（用户消息、主代理的思考与工具调用）都是从主代理继承来的上下文，只供你理解背景；'
        '其中主代理做过的承诺、定下的计划与待办、对用户说过的话，都不是你的职责。',
        '- 继承来的系统提示词里关于“可以调用 subagent / 如何选择子代理模型 / 与用户直接对话”的说明'
        '属于主代理，对你不适用。',
        '- 主代理正暂停等待你交回结果，用户不会直接看到你的回复。',
        '',
        '## 你的唯一任务',
        (task or '').strip() or '（无任务描述）',
    ]
    if system_override and system_override.strip():
        lines += ['', '## 附加指令', system_override.strip()]
    if cwd:
        lines += [
            '', '## 工作目录',
            f'本分支的工具默认在 `{cwd}` 下执行（系统提示词里的工作目录属于主代理）。',
        ]
    rules = [
        '不要回复“收到 / 明白”之类的确认，也不要复述任务或身份，直接用工具开始执行。',
        '只完成上面的任务：不要推进主代理计划中的其他步骤，不要回应历史里用户的其他请求，'
        '也不要替主代理向用户做收尾汇报。',
        '禁止调用 subagent：子代理不允许嵌套子代理，此类调用会被系统直接拒绝。',
        '仅主代理可用的工具（如 schedule、fold_context）同样会被拒绝；'
        'todo 在你的分支里是一份独立的新清单（初始为空），不会影响主代理的待办。',
        '权限边界与主代理相同：需要用户确认的操作照常发起确认，不会因为这条指令而被免除。',
    ]
    if skipped:
        rules.append(
            '与本次 subagent 调用同轮、排在它之后的其他工具调用在你的分支里不会执行'
            '（已标注为未执行）；如任务需要，请自行重新调用。'
        )
    rules.append(
        '完成后，用一条不调用任何工具的最终回复交付结论：写清结果、关键依据与遗留问题。'
        '这条回复会原样作为 subagent 的工具结果交还主代理；主代理看不到你的中间过程，'
        '所以结论必须自包含。'
    )
    lines += ['', '## 必须遵守'] + [f'{i}. {rule}' for i, rule in enumerate(rules, 1)]
    return '\n'.join(lines)


def create_fork_seq(
    parent_seq: MessageSeq,
    call: dict,
    *,
    task: str,
    system_override: str | None = None,
    cwd: str | None = None,
) -> tuple[MessageSeq, int]:
    """深拷贝主代理历史并在分叉点闭合同轮工具调用，返回 ``(fork_seq, fork_base)``。

    - 消息**全部**原样复制（含 system 与 role='subagent' 过程记录）：折叠线下标
      基于「非 system 消息序列」，少拷一条都会让折叠视图错位；
    - 深拷贝：分叉历史与来源快照独立，子循环的检查点和状态修改不能波及主 seq；
    - 发起分叉的调用 → 中性占位 ``FORK_STARTED_RESULT``；同轮其后尚未执行的调用 →
      未执行占位，保证每个 tool_call 都有响应（否则上游 400）；
    - 占位之后追加一条 user 消息 = 分叉指令（身份切换 + 任务 + 规则，见模块文档）；
    - ``fork_base`` 是分叉指令之后第一条消息的下标：结论只能从这里往后提取，
      否则子代理没交付结论时会把主代理更早的回复（或指令本身）误当成结论。
    """
    messages = _copy.deepcopy(parent_seq.to_list(include_tool_results=True))
    call_id = call.get('id')
    owner = None
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message.get('role') == 'assistant' and any(
            (c or {}).get('id') == call_id for c in message.get('tool_calls') or []
        ):
            owner = index
            break
    if owner is None:
        raise RuntimeError('fork 失败：主代理历史中找不到发起分叉的 subagent 调用')
    answered: set[str] = set()
    tail = owner + 1
    while tail < len(messages) and messages[tail].get('role') in ('tool', 'subagent'):
        if messages[tail].get('role') == 'tool' and messages[tail].get('tool_call_id'):
            answered.add(messages[tail]['tool_call_id'])
        tail += 1
    if tail != len(messages):
        raise RuntimeError('fork 失败：分叉点之后存在意外的消息，主代理历史状态异常')

    pending = [
        c for c in messages[owner].get('tool_calls') or []
        if (c or {}).get('id') and c['id'] not in answered
    ]
    directive = fork_directive(
        task, system_override=system_override, cwd=cwd,
        skipped=sum(1 for c in pending if c['id'] != call_id),
    )

    seq = MessageSeq()
    seq.reasoning_replay_cutoff = parent_seq.reasoning_replay_cutoff
    for m in messages:
        seq.append(
            m['role'],
            m.get('content', ''),
            reasoning=m.get('reasoning_content'),
            reasoning_summary=m.get('reasoning_summary'),
            tool_calls=m.get('tool_calls'),
            tool_call_id=m.get('tool_call_id'),
            tool_results=m.get('tool_results'),
            image_inputs=m.get('image_inputs'),
            image_outputs=m.get('image_outputs'),
            response_items=m.get('response_items'),
            response_origin=m.get('response_origin'),
            timing=m.get('timing'),
        )
    for c in pending:
        seq.tool(FORK_STARTED_RESULT if c['id'] == call_id else FORK_SKIPPED_CALL, c['id'])
    seq.user(directive)
    return seq, len(seq.to_list())


# ── 会话级状态隔离（子代理独立 todo 等） ────────────────────────────

SUBAGENT_STATE_SUFFIX = '@sub:'
SUBAGENT_RESUME_NAMESPACE = 'subagent_resume'


def subagent_result_pairs(messages):
    """Find cards paired with their parent tool result in this history."""
    for index, (message, reply) in enumerate(zip(messages, messages[1:])):
        if message['role'] != 'subagent' or reply['role'] != 'tool':
            continue
        call_id = reply.get('tool_call_id')
        if not isinstance(call_id, str) or not call_id:
            continue
        try:
            record = json.loads(message.get('content', ''))
        except (TypeError, ValueError):
            continue
        if (isinstance(record, dict) and isinstance(record.get('id'), str)
                and isinstance(record.get('events'), list) and record.get('result') == reply.get('content', '')):
            yield index, record, call_id


def interrupted_subagent_records(messages):
    """Find interrupted cards still paired with their original tool result in this history."""
    for index, record, call_id in subagent_result_pairs(messages):
        if record.get('aborted') is True and isinstance(record.get('resume_id'), str):
            yield index, record, call_id


class SubagentStateStore:
    """子代理的会话级状态视图：namespace 追加 ``@sub:<id>`` 后缀，与主代理隔离。

    子代理与主代理共用 conversation_id；把会话库直接交给子代理的工具，todo 之类
    的会话状态工具就会覆盖主代理的数据。本视图只改写 namespace、不改工具代码，
    引擎推送的 state 快照也读同一视图（前端在子代理卡片内渲染独立待办）。
    只暴露状态 KV 接口——子代理工具不应触碰会话库的其他能力。
    """

    def __init__(self, store: Any, sub_id: str) -> None:
        self._store = store
        self._suffix = f'{SUBAGENT_STATE_SUFFIX}{sub_id}'

    def scoped(self, namespace: str) -> str:
        return f'{namespace}{self._suffix}'

    def get_state(self, cid: str, namespace: str, key: str = '') -> Any:
        return self._store.get_state(cid, self.scoped(namespace), key)

    def set_state(self, cid: str, namespace: str, key: str, value: Any) -> None:
        return self._store.set_state(cid, self.scoped(namespace), key, value)

    def delete_state(self, cid: str, namespace: str, key: str = '') -> bool:
        return self._store.delete_state(cid, self.scoped(namespace), key)

    def clear_namespace(self, cid: str, namespace: str) -> int:
        return self._store.clear_namespace(cid, self.scoped(namespace))

    def get_namespace(self, cid: str, namespace: str) -> list[dict[str, Any]]:
        return self._store.get_namespace(cid, self.scoped(namespace))


def scoped_state_store(store: Any, sub_id: str | None) -> Any:
    """子代理工具使用的状态存储：有会话库时包一层 ``SubagentStateStore``。"""
    if store is None or not sub_id or isinstance(store, SubagentStateStore):
        return store
    return SubagentStateStore(store, sub_id)


def state_namespaces(prompt: ScenarioPrompt | None) -> set[str]:
    """子代理工具集声明过的会话状态 namespace（结束时据此清理隔离副本）。"""
    if prompt is None:
        return set()
    try:
        tools = prompt._effective_tools()
    except Exception:
        return set()
    return {
        ns for ns in (getattr(t, 'state_namespace', None) for t in tools)
        if isinstance(ns, str) and ns
    }


def clear_subagent_state(
    store: Any, conversation_id: str | None, sub_id: str, namespaces: set[str],
) -> None:
    """子代理结束后清理其隔离状态（过程已随 role='subagent' 记录落库，回放不依赖它）。"""
    if store is None or not conversation_id or not sub_id or not namespaces:
        return
    view = SubagentStateStore(store, sub_id)
    for namespace in namespaces:
        try:
            view.clear_namespace(conversation_id, namespace)
        except Exception as exc:
            emit('subagent.state.cleanup_failed', level='WARNING', exc=exc)


# ── 结论提取 ────────────────────────────────────────────────────────

def extract_subagent_result(seq: MessageSeq, start: int = 0) -> str:
    """从子 seq 提取最终结论：``start`` 之后最后一条**不带 tool_calls** 的 assistant 正文。

    只有模型以 ``finish_reason='stop'`` 收尾的轮次才会产出不带 tool_calls 的
    assistant 消息，那才是真正的结论。若继续按「最后一条有正文的 assistant」
    倒序回溯，被中断/截断的子循环（后续轮全是纯工具调用、content 为空）会一路
    回溯到第一轮的开场白，把它当成结论回写给主代理。

    ``start``：fork 子代理传分叉点下标——它继承了主代理历史，越过分叉点回溯会把
    主代理更早的回复误当成结论。

    没有结论时返回空串，由调用方按「未完成」处理，不再伪造结论。
    """
    for m in reversed(seq.to_list()[max(0, start):]):
        if m.get('role') != 'assistant' or m.get('tool_calls'):
            continue
        if (m.get('content') or '').strip():
            return m['content']
    return ''


def summarize_subagent_progress(
    seq: MessageSeq, *, start: int = 0, max_tools: int = 5, max_chars: int = 600,
) -> str:
    """子代理未给出结论时的「最后进展」摘要（只看 ``start`` 之后的子代理自身消息）。

    只用于让主代理知道子代理走到哪一步（最后一段正文 + 最近调用过的工具），
    绝不能被当作结论使用，因此由调用方统一加上未完成前缀。
    """
    msgs = seq.to_list()[max(0, start):]
    last_text = ''
    for m in reversed(msgs):
        if m.get('role') == 'assistant' and (m.get('content') or '').strip():
            last_text = m['content'].strip()
            break
    names: list[str] = []
    for m in reversed(msgs):
        if m.get('role') != 'assistant':
            continue
        for call in reversed(m.get('tool_calls') or []):
            name = (call.get('function') or {}).get('name')
            if name and name not in names:
                names.append(name)
        if len(names) >= max_tools:
            break
    parts = []
    if last_text:
        text = last_text[:max_chars]
        if len(last_text) > max_chars:
            text += '…'
        parts.append('最后一段正文：' + text)
    if names:
        parts.append('最近调用过的工具：' + '、'.join(names[:max_tools]))
    return '\n'.join(parts)
