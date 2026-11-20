"""Skill Catalog 对应的惰性加载工具。"""
from __future__ import annotations

from typing import Any

from tools.base_tool import Tool, noop_consumer

from .catalog import SkillCatalog, SkillError


class LoadSkillTool(Tool):
    """让模型按名称把一个 SKILL.md 正文载入当前工具轮上下文。"""

    _display_name = '加载Skill'
    read_only = True
    parallel_safe = True
    # SKILL.md 正文必须完整送达模型，豁免通用落盘
    spill_exempt = True

    def __init__(self, catalog: SkillCatalog) -> None:
        self._catalog = catalog

    @property
    def name(self) -> str:
        return 'load_skill'

    @property
    def description(self) -> str:
        return '按名称加载一个已安装 Skill 的完整 SKILL.md、根目录和主文档路径。仅在当前任务明确匹配某 Skill 时调用。'

    @property
    def parameters(self) -> dict[str, Any]:
        names = self._catalog.names()
        schema: dict[str, Any] = {
            'type': 'string',
            'description': '要加载的 Skill 名称',
        }
        if names:
            schema['enum'] = names
        return {'name': schema}

    def execute(self, name: str, result_consumer=None, **kwargs) -> str:
        consumer = result_consumer or noop_consumer
        try:
            loaded = self._catalog.loaded_prompt(name)
        except SkillError as exc:
            consumer(str(exc), False)
            return f'加载 Skill 失败：{exc}'
        consumer(f'已加载 Skill：{name}')
        return loaded
