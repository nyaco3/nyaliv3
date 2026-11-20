"""场景化 Prompt 构造模块

提供 ScenarioPrompt 基类和提示词构建工具。Web 预置角色定义见 roles.json。
"""

from .base_prompt import ScenarioPrompt, IDENTITY, ENV_INFO, build_env_info, build_tools_block, structure_tools  # noqa: F401
