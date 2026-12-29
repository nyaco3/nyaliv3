from .base_tool import Tool, noop_consumer
from typing import Any
from bisect import bisect_right
import os
import re

from .file_snapshot import atomic_replace, canonical_path, file_lock, load_snapshot


class WriteFileTool(Tool):
    _display_name = '写入文件'

    @property
    def name(self) -> str:
        return 'write_file'

    @property
    def description(self) -> str:
        return (
            '写入一个文件，原样保留传入的换行符。若文件不存在则先创建文件（及其目录），'
            '使用 overwrite=True 可覆写现有文件'
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            'path': {'type': 'string', 'description': '目标文件的**绝对路径**。（必填）'},
            'content': {'type': 'string', 'description': '要写入的文件内容。（必填）'},
            'overwrite': {'type': 'boolean', 'description': '是否覆写已存在的文件，默认为 False。'},
            'encoding': {'type': 'string', 'description': '写入文件的编码，默认为utf-8'},
        }

    def execute(self, path, content, overwrite=False, encoding='utf-8', result_consumer=None, **kwargs) -> dict:
        result_consumer = result_consumer or noop_consumer
        if os.path.exists(path):
            if not overwrite:
                result_consumer(f'文件已存在且 overwrite=False，拒绝覆写：{os.path.basename(path)}', False)
                return {'ok': False, 'msg': f'文件已存在且 overwrite=False，拒绝覆写：{path}'}
            if os.path.isdir(path):
                result_consumer('目标路径是一个目录，无法写入', False)
                return {'ok': False, 'msg': f'目标路径是一个目录，无法写入：{path}'}
        parent = os.path.dirname(path)
        if parent and not os.path.exists(parent):
            try:
                os.makedirs(parent, exist_ok=True)
            except Exception as e:
                result_consumer(f'创建目录失败：{e}', False)
                return {'ok': False, 'msg': f'创建目录失败：{e}'}
        try:
            with open(path, 'w', encoding=encoding, newline='') as f:
                f.write(content)
        except Exception as e:
            result_consumer(f'写入文件失败：{e}', False)
            return {'ok': False, 'msg': f'写入文件失败：{e}'}
        result_consumer(f'写入文件: {os.path.basename(path)} (+{len(content)} -0)')
        return {'ok': True, 'msg': f'成功写入文件：{path}'}


def _source_lines(text: str) -> list[str]:
    """仅 CR/LF 是物理行界，与 read_file 的 universal-newline 行号一致。"""
    lines = []
    start = 0
    for match in re.finditer(r'\r\n|\r|\n', text):
        lines.append(text[start:match.end()])
        start = match.end()
    if start < len(text):
        lines.append(text[start:])
    return lines


def _newline(text: str, default='\n') -> str:
    # Windows 重复转换产生的 CRCRLF 仍按 CRLF 选取样式，不改变物理行号。
    found = re.search(r'\r*\n|\r', text)
    if not found:
        return default
    return '\r\n' if found.group().endswith('\r\n') else found.group()


def _with_newline_style(text: str, newline: str) -> str:
    return text.replace('\r\n', '\n').replace('\r', '\n').replace('\n', newline)


class EditFileTool(Tool):
    _display_name = '编辑文件'
    required_parameters = ('path',)
    MAX_BATCH_EDITS = 100

    @property
    def name(self) -> str:
        return 'edit_file'

    @property
    def description(self) -> str:
        return (
            '编辑前先用 read_file 查看当前内容。支持两种互斥方式：'
            '①旧方式 old_content/new_content：默认精确文本替换，也保留 use_regex 正则和 multi_replace；'
            '使用最短且语义明确的唯一片段，勿为局部修改复制整段函数。多处匹配默认拒绝。'
            '旧模式中单个换行匹配可用显式 CRLF 替换，否则沿用原换行风格。'
            '②批量行方式 edits + expected_revision：revision 照抄 read_file 返回值；'
            '各区间均使用同一修改前文件的真实行号，首尾包含，不因前一处修改重新编号。'
            '区间必须非空且不重叠；new_content 为空表示删除。非空替换自动保持原区间的末尾换行边界。'
            '整批校验通过后写入一次；版本不符或任一项无效均不写入。两种方式不能混用。'
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            'path': {'type': 'string', 'description': '目标文件的绝对路径。（必填）'},
            'old_content': {
                'type': 'string',
                'description': '旧文本模式必填；最短且语义明确的唯一原文，或 use_regex=True 时的正则。行区间模式不要传。',
            },
            'new_content': {
                'type': 'string',
                'description': '旧文本模式必填；默认字面量，正则模式支持反向引用。行区间模式使用每个 edits 项内的 new_content。',
            },
            'use_regex': {'type': 'boolean', 'description': '仅旧模式：是否按正则替换（MULTILINE + DOTALL），默认 False。'},
            'multi_replace': {'type': 'boolean', 'description': '仅旧模式：是否替换全部匹配，默认 False；多处匹配且未开启时拒绝。'},
            'encoding': {'type': 'string', 'description': '文件编码，默认 utf-8；保留原 BOM 与未修改区域的换行。'},
            'expected_revision': {
                'type': 'string', 'pattern': '^sha256:[0-9a-f]{64}$',
                'description': '批量行模式必填：read_file 返回的完整 revision；旧模式也可选用。版本变化则整批拒绝。',
            },
            'edits': {
                'type': 'array', 'minItems': 1, 'maxItems': self.MAX_BATCH_EDITS,
                'description': '批量替换同一原始版本的不重叠行区间，最多100处；不要同时传顶层 old_content/new_content。',
                'items': {
                    'type': 'object', 'additionalProperties': False,
                    'required': ['start_line', 'end_line', 'new_content'],
                    'properties': {
                        'start_line': {'type': 'integer', 'minimum': 1, 'description': '起始行（包含），基于修改前版本。'},
                        'end_line': {'type': 'integer', 'minimum': 1, 'description': '结束行（包含），不能小于 start_line。'},
                        'new_content': {'type': 'string', 'description': '替换文本，不含展示行号；空字符串表示删除区间。'},
                    },
                },
            },
        }

    @staticmethod
    def _check_revision(value, required=False):
        if value is None and not required:
            return
        if not isinstance(value, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', value):
            raise ValueError('expected_revision 必须是 read_file 返回的完整 sha256 文件版本。')

    def _batch(self, text, edits):
        if not isinstance(edits, list) or not 1 <= len(edits) <= self.MAX_BATCH_EDITS:
            raise ValueError(f'edits 必须包含 1～{self.MAX_BATCH_EDITS} 个替换区间。')
        lines = _source_lines(text)
        checked = []
        for item in edits:
            if not isinstance(item, dict) or set(item) != {'start_line', 'end_line', 'new_content'}:
                raise ValueError('每个 edits 项只能包含 start_line、end_line、new_content，且均必填。')
            start, end, replacement = item['start_line'], item['end_line'], item['new_content']
            if type(start) is not int or type(end) is not int or not isinstance(replacement, str):
                raise ValueError('行号必须为整数，new_content 必须为字符串。')
            if not 1 <= start <= end <= len(lines):
                raise ValueError(f'区间 {start}～{end} 越界或为空；文件共 {len(lines)} 行，未修改。')
            checked.append((start, end, replacement))
        checked.sort(key=lambda item: item[0])
        for previous, current in zip(checked, checked[1:]):
            if current[0] <= previous[1]:
                raise ValueError('edits 区间重叠，整批未修改；请按原始行号提供不重叠区间。')
        parts = []
        cursor = 0
        default_eol = _newline(text)
        for start, end, replacement in checked:
            parts.extend(lines[cursor:start - 1])
            old = ''.join(lines[start - 1:end])
            eol = _newline(old, default_eol)
            replacement = _with_newline_style(replacement, eol)
            if replacement and old.endswith(('\r', '\n')) and not replacement.endswith(('\r', '\n')):
                replacement += eol
            parts.append(replacement)
            cursor = end
        parts.extend(lines[cursor:])
        return ''.join(parts), len(checked), len(checked)

    @staticmethod
    def _legacy(text, old_content, new_content, use_regex, multi_replace):
        if not isinstance(old_content, str) or not isinstance(new_content, str):
            raise ValueError('旧文本模式需要字符串 old_content 和 new_content。')
        if not old_content:
            raise ValueError('old_content 不能为空；请提供明确的定位原文。')
        # 旧 read_file 使用 universal newlines；保留其 LF 匹配语义，但仅改写命中的原始区间。
        normalized = text.replace('\r\n', '\n').replace('\r', '\n')
        pattern = re.compile(old_content if use_regex else re.escape(old_content), re.MULTILINE | re.DOTALL)
        matches = list(pattern.finditer(normalized))
        if not matches:
            raise ValueError('未找到匹配内容，文件未修改；请重新读取目标位置。')
        if len(matches) > 1 and not multi_replace:
            positions = ', '.join(str(normalized.count('\n', 0, match.start()) + 1) for match in matches[:5])
            extra = ' 等' if len(matches) > 5 else ''
            raise ValueError(f'找到 {len(matches)} 处匹配（行 {positions}{extra}），文件未修改；'
                             '请增加必要定位上下文，或明确设置 multi_replace=True。')
        crlf_ends = []
        removed = 0
        for match in re.finditer('\r\n', text):
            crlf_ends.append(match.end() - removed - 1)
            removed += 1
        def source_offset(offset):
            return offset + bisect_right(crlf_ends, offset)
        parts = []
        cursor = 0
        selected = matches if multi_replace else matches[:1]
        default_eol = _newline(text)
        for match in selected:
            start, end = source_offset(match.start()), source_offset(match.end())
            parts.append(text[cursor:start])
            replacement = match.expand(new_content) if use_regex else new_content
            if match.group() == '\n' and replacement == '\r\n':
                parts.append(replacement)
            else:
                parts.append(_with_newline_style(replacement, _newline(text[start:end], default_eol)))
            cursor = end
        parts.append(text[cursor:])
        return ''.join(parts), len(matches), len(selected)

    def execute(self, path, old_content=None, new_content=None, use_regex=False,
                multi_replace=False, encoding='utf-8', result_consumer=None,
                edits=None, expected_revision=None, **kwargs) -> dict:
        result_consumer = result_consumer or noop_consumer
        try:
            if not isinstance(use_regex, bool) or not isinstance(multi_replace, bool):
                raise ValueError('use_regex 和 multi_replace 必须为布尔值。')
            if edits is not None and (old_content is not None or new_content is not None or use_regex or multi_replace):
                raise ValueError('批量行模式不能与 old_content/new_content/use_regex/multi_replace 混用。')
            self._check_revision(expected_revision, required=edits is not None)
            if not os.path.isfile(path):
                raise ValueError(f'文件不存在或不是普通文件：{path}')
            target = canonical_path(path)
            with file_lock(target):
                snapshot = load_snapshot(target, encoding)
                if expected_revision is not None and expected_revision != snapshot.revision:
                    raise ValueError('文件版本不匹配，整批未修改；请重新 read_file 后更新区间与 revision。')
                if edits is not None:
                    new_text, matches, replaced = self._batch(snapshot.text, edits)
                else:
                    new_text, matches, replaced = self._legacy(
                        snapshot.text, old_content, new_content, use_regex, multi_replace,
                    )
                revision = atomic_replace(snapshot, new_text)
        except (OSError, ValueError, LookupError, re.error, IndexError) as exc:
            message = f'编辑失败：{exc}'
            result_consumer(message, False)
            return {'ok': False, 'msg': message}
        if revision == snapshot.revision:
            message = f'匹配 {matches} 处，但内容无变化，未修改文件：{path}'
            result_consumer(message)
            return {'ok': True, 'msg': message, 'matches': matches, 'replaced': 0, 'revision': revision}
        result_consumer(f'修改文件: {os.path.basename(path)} ({replaced}次修改)')
        return {'ok': True, 'msg': f'已修改 {path}：{replaced} 处',
                'matches': matches, 'replaced': replaced, 'revision': revision}
