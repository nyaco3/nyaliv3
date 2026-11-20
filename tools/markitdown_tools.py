"""MarkItDown 文档转换工具：将会话工作目录内的本地文件转换为 Markdown。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .base_tool import Tool, noop_consumer


DEFAULT_MAX_CHARS = 40_000
MAX_RESULT_CHARS = 80_000
MAX_SOURCE_BYTES = 50 * 1024 * 1024


class ConvertToMarkdownTool(Tool):
    """使用 MarkItDown 将本地文档转换为可供 Agent 分析的 Markdown。"""

    _display_name = '文档转 Markdown'
    read_only = True
    parallel_safe = True
    # 自带 start_char / max_chars 分页，豁免通用落盘
    spill_exempt = True

    @property
    def name(self) -> str:
        return 'convert_to_markdown'

    @property
    def description(self) -> str:
        return (
            '使用 MarkItDown 将会话工作目录内的本地文档转换为 Markdown。'
            '支持 PDF、Word、PowerPoint、Excel、HTML 等 MarkItDown 支持的格式；'
            '结果可通过 start_char / max_chars 分段读取。不会访问网络或写入文件。'
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            'path': {
                'type': 'string',
                'description': '待转换文件的路径：相对会话工作目录，或该目录内的绝对路径。（必填）',
            },
            'start_char': {
                'type': 'integer',
                'description': 'Markdown 结果的起始字符偏移量（从 0 开始），默认 0。',
            },
            'max_chars': {
                'type': 'integer',
                'description': f'本次最多返回的字符数，默认 {DEFAULT_MAX_CHARS}，最大 {MAX_RESULT_CHARS}。',
            },
        }

    @staticmethod
    def _resolve_source(path: str, cwd: str | None) -> Path:
        if not isinstance(path, str) or not path.strip():
            raise ValueError('path 必须是非空字符串')

        workdir = Path(cwd or Path.cwd()).expanduser().resolve()
        source = Path(path.strip()).expanduser()
        if not source.is_absolute():
            source = workdir / source
        source = source.resolve()

        try:
            source.relative_to(workdir)
        except ValueError as exc:
            raise ValueError(f'文件必须位于会话工作目录内：{workdir}') from exc
        if not source.is_file():
            raise FileNotFoundError(f'文件不存在或不是普通文件：{source}')
        if source.stat().st_size > MAX_SOURCE_BYTES:
            raise ValueError(
                f'文件超过 {MAX_SOURCE_BYTES // 1024 // 1024} MiB 上限，拒绝转换：{source.name}'
            )
        return source

    @staticmethod
    def _parse_slice(start_char: int, max_chars: int) -> tuple[int, int]:
        if isinstance(start_char, bool) or not isinstance(start_char, int) or start_char < 0:
            raise ValueError('start_char 必须是大于或等于 0 的整数')
        if isinstance(max_chars, bool) or not isinstance(max_chars, int):
            raise ValueError('max_chars 必须是整数')
        if not 1 <= max_chars <= MAX_RESULT_CHARS:
            raise ValueError(f'max_chars 必须在 1 到 {MAX_RESULT_CHARS} 之间')
        return start_char, max_chars

    def execute(
        self,
        path: str,
        start_char: int = 0,
        max_chars: int = DEFAULT_MAX_CHARS,
        result_consumer=None,
        __cwd__: str | None = None,
        **kwargs,
    ) -> dict:
        consumer = result_consumer or noop_consumer
        source = self._resolve_source(path, __cwd__)
        start, limit = self._parse_slice(start_char, max_chars)

        try:
            from markitdown import MarkItDown
        except Exception as exc:  # 依赖缺失或其可选模块导入失败均需给出可诊断提示
            raise RuntimeError(
                'MarkItDown 未正确安装；请执行 pip install -r server/requirements.txt'
            ) from exc

        converted = MarkItDown().convert(str(source))
        markdown = getattr(converted, 'text_content', None)
        if not isinstance(markdown, str):
            raise RuntimeError('MarkItDown 未返回有效的 Markdown 文本')

        total_chars = len(markdown)
        slice_start = min(start, total_chars)
        end = min(slice_start + limit, total_chars)
        content = markdown[slice_start:end]
        truncated = end < total_chars
        consumer(
            f'已将文档 {source.name} 转为 Markdown（{slice_start}-{end} / {total_chars} 字符）'
        )
        return {
            'ok': True,
            'path': str(source),
            'markdown': content,
            'start_char': slice_start,
            'end_char': end,
            'total_chars': total_chars,
            'truncated': truncated,
        }


CONVERT_TO_MARKDOWN_TOOL = ConvertToMarkdownTool()
