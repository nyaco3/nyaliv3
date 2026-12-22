from abc import ABC
from typing import Any

from .genui_guide import GENUI_SYSTEM_GUIDE
from tools.video_tools import READ_VIDEO_TOOL
from tools import (
    Tool,
    SubagentTool,
    READ_IMAGE_TOOL,
    GENERATE_IMAGE_TOOL,
    CONVERT_TO_MARKDOWN_TOOL,
    BROWSER_TOOLS,
    BROWSER_SYSTEM_GUIDE,
)

import os

# ── 公共身份信息（所有场景共享）─────────────────────────

IDENTITY = f"""# 身份信息
你是 Nyaliv3 Agent，一位通用的 Agent 助理。你的工作涉及各个方面。"""

def build_env_info(cwd: str | None = None, *, genui: bool = False) -> str:
    """按会话工作目录生成公共环境信息，仅在显式启用时附加 GenUI 语法块。

    不探测宿主；CLI 等不支持的宿主由指引要求回退 Markdown。

    Args:
        cwd: 会话工作目录；None / 空串回退为进程当前目录 os.getcwd()。
        genui: 是否附加 GENUI_SYSTEM_GUIDE；False 时只返回环境信息本身。

    Returns:
        环境信息文本，按需附加 GenUI 引导。
    """
    workdir = cwd or os.getcwd()
    env = (
        "# 环境信息\n"
        "- 操作系统：Windows 10\n"
        f"- 工作目录：{workdir}\n"
        "- 知识截止：2026 年 5 月"
    )
    return f"{env}\n\n{GENUI_SYSTEM_GUIDE}" if genui else env


# 兼容原有导出：默认环境快照与动态构造共用唯一实现。
ENV_INFO = build_env_info()



def build_tools_block(tools: list[Tool]) -> str:
    """工具能力索引：只列名称与展示名，不复述工具描述。

    每个工具的完整说明与参数已由 function schema 原样下发
    （tools/base_tool.py:to_dict → client.py 请求体的 tools 字段，
    Responses 协议见 client._response_tools），在 system 里再抄一遍
    属于逐字重复，故此处只保留一份轻量清单，避免同一约束两处演进后互相矛盾。
    """
    if not tools:
        return ""
    lines = ["# 可用工具", "以下仅为工具清单；每个工具的完整说明与参数以函数定义为准。"]
    for t in tools:
        label = t.display_name
        lines.append(f"- {t.name}：{label}" if label and label != t.name else f"- {t.name}")
    return "\n".join(lines)


def structure_tools(tools: list[Tool]) -> list[dict[str, Any]]:
    return [t.to_dict() for t in tools]


# ── 场景基类 ─────────────────────────────────────────────

class ScenarioPrompt(ABC):
    """场景 Prompt 基类。

    子类按需覆盖各属性，build_prompt() 按顺序拼接。
    """

    # ── 维度：前端展示名称（与注册 key 相区分）──
    # 注册 key（如 "nyaliv3_code"）是请求体中使用的技术标识；display_name
    # 用于在前端界面展示给用户。未设置时由注册表回退为类名 / 注册时传入的 name。
    display_name: str = ""

    # ── 维度：自我认知（Agent 对自己在当前场景中身份的定位）──
    self_identity: str = ""

    # ── 维度：能力声明 ──
    capability: str = ""

    # ── 维度：行为准则 ──
    behavior: str = ""

    # ── 维度：聊天守则 ──
    chat_rules: str = ""

    # ── 维度：可用工具 ──
    tools: list[Tool] = []

    # ── 维度：边界限制 ──
    boundaries: str = ""

    # ── 维度：输出格式 ──
    output_format: str = ""

    # ── 运行时追加的 System 上下文块 ──
    # Web 引擎可为单次 Prompt 注入 Skill Catalog 等动态信息；每个角色实例由
    # registry 新建，运行时直接赋值不会污染其他请求。内容只进入 system，不持久化。
    runtime_context_blocks: list[str] = []

    # ── 维度：会话工作目录 ──
    # None / 空串 → build() 时使用进程当前目录 os.getcwd()（CLI 与未设置会话一致）；
    # Web 引擎在会话关联后设置为该会话的 cwd，环境信息块的「工作目录」行随之覆盖。
    cwd: str | None = None

    # ── 维度：是否需要用户指定工作目录 ──
    # True（默认）：前端新建对话时展示 cwd-picker，用户选择会话工作目录；
    # False：该角色不依赖用户指定目录，前端不展示 cwd-picker，
    #        后端固定使用桌面（~/Desktop）作为会话工作目录并照常注入
    #        prompt 环境信息与工具执行目录。
    needs_cwd: bool = True

    # ── 维度：是否在 Web UI 中启用交互式可视化 ──
    # False（默认）：不向角色暴露 visualize，避免不适合图形表达的场景承担
    # 大体积工具 Schema 和额外决策干扰。启用后由 Web prepare_prompt 注入工具
    # 与对应 System 指令；CLI 没有 App Block 渲染宿主，因此不注入。
    enable_visualization: bool = False

    # ── 维度：是否注入 GenUI v1 正文交互语法引导 ──
    # False（默认）：不注入正文 DSL 引导；角色可显式开启。
    # 不增删任何工具，也不影响 visualize / App Block 或 Web 渲染器。
    enable_genui: bool = False
    # ── 维度：是否向模型暴露 fold_context（折叠旧工具输出 / 旧思考）──
    # False（默认）：不暴露，避免无关角色承担额外工具 Schema 与决策干扰。
    # 启用后由 Web prepare_prompt 注入工具与对应 System 指令（依赖会话状态存储，
    # CLI 不注入）。用户在前端手动折叠不受此开关影响。
    enable_context_fold: bool = False

    # ── 维度：是否注入通用图片视觉工具 ──
    # True（默认）：视觉模型获得 read_image；Web prepare_prompt 会依据当前
    # 模型 supports_vision 自动关闭，避免无视觉模型看到不可执行的工具。
    enable_read_image: bool = True

    # ── 维度：是否注入 Responses API 原生图片生成工具 ──
    # True（默认）：支持该能力的模型获得 image_generation；角色可覆写为 False。
    enable_image_generation: bool = True
    # 仅由主会话根据当前 Responses 模型能力开启。
    enable_read_video: bool = False

    # ── 维度：是否注入 MarkItDown 文档转换工具 ──
    # False（默认）：角色不具备文档解析能力；开发/设计等显式启用的角色可把
    # 会话工作目录内的本地文档转为 Markdown。工具本身不访问网络、不写文件。
    enable_document_conversion: bool = False

    # 默认关闭；仅开发角色显式开启。运行时和浏览器懒启动，工具仅主代理可用。
    # 使用独立的可选依赖清单，不要求未使用浏览器的部署安装 Playwright。
    enable_browser: bool = False

    # ── 维度：是否注入通用子代理工具 ──
    # True（默认）：所有角色自动获得 subagent 工具（可启动独立对话循环执行
    # 子任务，工作过程实时展示）；个别角色可覆写为 False 关闭。
    enable_subagent: bool = True

    # ── 运行时：子代理模型指引（Web prepare_prompt 按全局设置注入）──
    # 「# 子代理模型」System 块：用户配置的模型列表 + 选用说明 + 回退策略。
    # 只在 enable_subagent=True 时渲染：read / work 子代理的 Prompt 视图会关闭
    # enable_subagent，自然不含本块；fork 子代理直接复用主代理 system 原文。
    subagent_guide: str = ''
    # 与 subagent_guide 同源的本次请求快照（[{'model', 'note', 'effort'}]），
    # 引擎据此校验主模型选择的子代理模型——system 写的和校验用的永远是同一份。
    subagent_models: tuple = ()

    # 通用子代理工具实例（模块级共享，避免每次构建重复实例化）
    _SUBAGENT_TOOL: Tool | None = None


    def build(self, **overrides) -> str:
        """组装完整的 System Prompt。

        Args:
            **overrides: 覆盖场景类的任意属性字段（如 cwd）。

        Returns:
            拼接后的完整 system prompt 字符串。
        """
        for key, val in overrides.items():
            if hasattr(self, key):
                setattr(self, key, val)

        tools_block = build_tools_block(self._effective_tools())
        image_generation_block = ''
        if self.enable_image_generation:
            image_generation_block = (
                '# 图片生成\n'
                '开发项目图片资源时，调用 `generate_image(path, prompt)`，直接把图片生成到目标资源路径。'
                '工具结果会返回最终绝对路径；不要假设或虚构图片保存位置。'
            )

        subagent_block = (
            getattr(self, 'subagent_guide', '') if self.enable_subagent else ''
        )

        blocks = [
            IDENTITY,
            build_env_info(getattr(self, 'cwd', None),
                           genui=self.enable_genui),
            self.self_identity,
            self.capability,
            self.behavior,
            self.chat_rules,
            tools_block,
            subagent_block,
            image_generation_block,
            ('# 浏览器开发验收\n' + BROWSER_SYSTEM_GUIDE) if self.enable_browser else '',
            *getattr(self, 'runtime_context_blocks', []),
            self.boundaries,
            self.output_format,
        ]

        from message_format import project_files, system_xml
        # 每个请求独立 Prompt；首次 build 冻结项目文件，工具轮与子代理不重读。
        snapshot_cwd = os.path.abspath(getattr(self, 'cwd', None) or os.getcwd())
        if ('_project_files_snapshot' not in self.__dict__
                or getattr(self, '_project_files_cwd', None) != snapshot_cwd):
            self._project_files_snapshot = project_files(snapshot_cwd)
            self._project_files_cwd = snapshot_cwd
        names = ['identity', 'environment', 'role', 'capability', 'behavior',
                 'chat_rules', 'tools', 'subagents', 'images', 'browser']
        names += [f'runtime_{i}' for i in range(len(getattr(self, 'runtime_context_blocks', [])))]
        names += ['boundaries', 'output_format']
        return system_xml(zip(names, blocks), self._project_files_snapshot)

    def _effective_tools(self) -> list[Tool]:
        """完整工具列表：角色工具 + 通用图片工具 + 可选子代理。"""
        tools = list(self.tools)
        if self.enable_read_image and not any(t.name == READ_IMAGE_TOOL.name for t in tools):
            tools.append(READ_IMAGE_TOOL)
        if self.enable_image_generation and not any(t.name == GENERATE_IMAGE_TOOL.name for t in tools):
            tools.append(GENERATE_IMAGE_TOOL)
        if self.enable_read_video and not any(t.name == READ_VIDEO_TOOL.name for t in tools):
            tools.append(READ_VIDEO_TOOL)
        if self.enable_document_conversion and not any(
            t.name == CONVERT_TO_MARKDOWN_TOOL.name for t in tools
        ):
            tools.append(CONVERT_TO_MARKDOWN_TOOL)
        if self.enable_browser:
            names = {t.name for t in tools}
            tools.extend(t for t in BROWSER_TOOLS if t.name not in names)
        if self.enable_subagent:
            if ScenarioPrompt._SUBAGENT_TOOL is None:
                ScenarioPrompt._SUBAGENT_TOOL = SubagentTool()
            tools.append(ScenarioPrompt._SUBAGENT_TOOL)
        return tools

    def build_tools(self) -> list[dict[str, Any]]:
        return structure_tools(self._effective_tools())

    def get_tool_by_name(self, name: str) -> Tool | None:
        for t in self._effective_tools():
            if t.name == name:
                return t
        return None
