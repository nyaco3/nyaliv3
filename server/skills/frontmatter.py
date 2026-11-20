"""Skill Markdown Frontmatter 的安全解析。"""
from __future__ import annotations

from typing import Any

import yaml


class SkillFrontmatterError(ValueError):
    """Skill Frontmatter 不合法。"""


def split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """分离 ``---`` 包围的 YAML Frontmatter 与 Markdown 正文。

    仅使用 ``yaml.safe_load``，拒绝非映射根节点和缺失 Frontmatter 的 Skill。
    """
    if text.startswith('\ufeff'):
        text = text[1:]
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != '---':
        raise SkillFrontmatterError('SKILL.md 必须以 --- YAML Frontmatter 开始')

    end_index: int | None = None
    for index in range(1, len(lines)):
        if lines[index].strip() in ('---', '...'):
            end_index = index
            break
    if end_index is None:
        raise SkillFrontmatterError('SKILL.md 的 YAML Frontmatter 缺少结束分隔符 ---')

    raw = ''.join(lines[1:end_index])
    try:
        parsed = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise SkillFrontmatterError(f'YAML Frontmatter 解析失败：{exc}') from exc
    if not isinstance(parsed, dict):
        raise SkillFrontmatterError('YAML Frontmatter 必须是对象映射')
    return parsed, ''.join(lines[end_index + 1:])
