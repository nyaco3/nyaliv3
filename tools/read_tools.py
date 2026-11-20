from .base_tool import Tool, noop_consumer
from typing import Any
import os


class ReadFileTool(Tool):
    _display_name = '读取文件'
    read_only = True
    parallel_safe = True
    # 超大结果落盘后正是靠本工具分段读取，豁免以免循环落盘
    spill_exempt = True

    @property
    def name(self) -> str:
        return 'read_file'

    # 单次返回的字符预算：只按行限量挡不住「一行 500KB」的压缩 JS / 单行 JSON / 日志。
    DEFAULT_MAX_CHARS = 16000
    MAX_CHARS_LIMIT = 60000
    MIN_CHARS = 200
    # 流式读取的分块大小（跳过行 / 统计行长时用，内存占用与文件大小无关）
    _CHUNK = 65536

    @property
    def description(self) -> str:
        return (
            '读取文件，默认返回路径、revision 文件版本指纹及“行号 原文”；行号从 1 开始，区间首尾均包含。'
            '可把 revision 原样传给 edit_file 的 expected_revision，按原始行区间批量编辑而无需重复旧内容。'
            'line_numbers=False 返回不加行号和版本头的原文模式。'
            f'正文最多 max_chars 字符（默认 {self.DEFAULT_MAX_CHARS}，上限 {self.MAX_CHARS_LIMIT}，不含展示前缀）。'
            '未到文件末尾会给出总行数与续读提示；超长单行用 start_col 从原文第 N 个字符继续，'
            '偏移从 0 计且不包含展示行号。截断片段不是完整行，编辑前应读全目标内容。'
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            'path': {
                'type': 'string',
                'description': '目标文件的**绝对路径**。（必填）'
            },
            'start_line': {
                'type': 'number',
                'description': '起始行号（从1开始计数），默认为1。'
            },
            'end_line': {
                'type': 'number',
                'description': '结束行号（包含该行），默认为(start_line + 100)，若超出文件总行数将自动修正为最大行数。'
            },
            'encoding': {
                'type': 'string',
                'description': '读取时的编码格式（默认为utf-8）'
            },
            'max_chars': {
                'type': 'number',
                'description': (
                    f'本次最多返回的字符数，默认 {self.DEFAULT_MAX_CHARS}，上限 {self.MAX_CHARS_LIMIT}。'
                )
            },
            'start_col': {
                'type': 'number',
                'description': (
                    '仅对 start_line 那一行生效：从原文第 N 个字符（从 0 计）开始读，默认 0；'
                    '不计展示行号。用于续读超长单行，数值取自截断提示。'
                )
            },
            'line_numbers': {
                'type': 'boolean',
                'description': '默认 True：显示真实行号及 revision；False：保留原文模式，不加行号和版本头。'
            },
        }

    @staticmethod
    def _to_int(value, default: int) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    def _discard_rest_of_line(self, f, limit: int | None = None) -> tuple[int, str]:
        """丢弃当前行剩余部分（不保存内容），返回 (丢弃字符数, 结束原因)。

        结束原因：'newline'（读到并丢弃了行尾换行，计入字符数）/ 'eof' / 'limit'
        （达到 limit 个字符仍未结束）。limit 为 None 表示不设上限。
        """
        dropped = 0
        while limit is None or dropped < limit:
            want = self._CHUNK if limit is None else min(self._CHUNK, limit - dropped)
            chunk = f.readline(want)
            if not chunk:
                return dropped, 'eof'
            dropped += len(chunk)
            if chunk.endswith('\n'):
                return dropped, 'newline'
        return dropped, 'limit'

    def _count_lines(self, f) -> int:
        """从当前位置起统计剩余行数（流式，不保存内容）。"""
        count = 0
        while True:
            dropped, why = self._discard_rest_of_line(f)
            if why == 'eof':
                return count + (1 if dropped > 0 else 0)
            count += 1

    def _read_page(self, f, start_line, end_line, budget, start_col):
        """有界保留正文、流式扫描余下行；分页坐标始终基于原文而非显示文本。"""
        if end_line < start_line:
            raise ValueError('start_line 不能大于 end_line。')
        for skipped in range(start_line - 1):
            dropped, why = self._discard_rest_of_line(f)
            if why == 'eof':
                total = skipped + (1 if dropped > 0 else 0)
                raise ValueError(f'start_line={start_line} 超过文件最大行数（{total} 行）。')
        parts = []
        used = 0
        line_no = start_line
        col = start_col
        last_read = start_line - 1
        note = ''
        if start_col:
            _, why = self._discard_rest_of_line(f, start_col)
            if why != 'limit':
                raise ValueError(f'start_col={start_col} 超出第 {start_line} 行长度。')
        while line_no <= end_line and used < budget:
            piece = f.readline(budget - used)
            if not piece:
                break
            parts.append(piece)
            used += len(piece)
            last_read = line_no
            col += len(piece)
            if piece.endswith('\n'):
                line_no += 1
                col = 0
        if last_read < start_line:
            if start_col:
                raise ValueError(f'start_col={start_col} 超出第 {start_line} 行长度。')
            raise ValueError(f'start_line={start_line} 超过文件最大行数或文件为空。')
        if col:
            rest, why = self._discard_rest_of_line(f)
            total_lines = line_no + (self._count_lines(f) if why == 'newline' else 0)
            if rest > 0:
                line_total = col + rest - (1 if why == 'newline' else 0)
                begin_col = start_col if line_no == start_line else 0
                note = (
                    f'[已截断：文件共 {total_lines} 行，第 {line_no} 行共 {line_total} 字符，'
                    f'本次返回该行第 {begin_col}~{col} 个字符（结束位置不含）。'
                    f'续读：read_file(path, start_line={line_no}, start_col={col})]'
                )
        else:
            remaining_lines = self._count_lines(f)
            total_lines = line_no - 1 + remaining_lines
            if remaining_lines:
                note = (
                    f'[尚未到文件末尾：文件共 {total_lines} 行，本次返回 {start_line}~{last_read} 行。'
                    f'续读：read_file(path, start_line={line_no})]'
                )
        return ''.join(parts), note, last_read

    @staticmethod
    def _numbered(body, start_line):
        # TextIOWrapper 只把 CR/LF 归一化；不能用 splitlines() 误拆 U+2028 等源码字符。
        lines = body.split('\n')
        ended = body.endswith('\n')
        if ended:
            lines.pop()
        rendered = '\n'.join(
            f'{start_line + i}' + (f' {line}' if line else '')
            for i, line in enumerate(lines)
        )
        return rendered + ('\n' if ended else '')

    def execute(self, path, start_line=1, end_line=None, encoding='utf-8',
                max_chars=None, start_col=0, result_consumer=None,
                line_numbers=True, **kwargs) -> str:
        result_consumer = result_consumer or noop_consumer
        start_line = self._to_int(start_line, 1)
        end_line = start_line + 100 if end_line is None else self._to_int(end_line, start_line + 100)
        budget = max(self.MIN_CHARS, min(self._to_int(max_chars, self.DEFAULT_MAX_CHARS), self.MAX_CHARS_LIMIT))
        start_col = max(0, self._to_int(start_col, 0))
        try:
            if not isinstance(line_numbers, bool):
                raise ValueError('line_numbers 必须为布尔值。')
            if start_line <= 0:
                raise ValueError('start_line 必须大于 0。')
            if line_numbers:
                from .file_snapshot import numbered_source
                # 哈希与文本来自同一次流式读取，不额外读取三遍文件，也不缓存整个文件。
                with numbered_source(path, encoding) as source:
                    body, note, last_read = self._read_page(
                        source.text, start_line, end_line, budget, start_col,
                    )
                    revision = source.revision()
                header = f'{os.path.abspath(path)}\nrevision: {revision}\n'
                if start_col:
                    header += f'[第 {start_line} 行从 start_col={start_col} 开始，以下是部分行]\n'
                body = header + '\n' + self._numbered(body, start_line)
            else:
                with open(path, 'r', encoding=encoding) as f:
                    body, note, last_read = self._read_page(f, start_line, end_line, budget, start_col)
        except (OSError, ValueError, LookupError) as exc:
            message = f'读取失败：{exc}'
            result_consumer(message, False)
            return message
        if note:
            body += ('' if body.endswith('\n') or not body else '\n') + note
        tail = '（已截断）' if note else ''
        result_consumer(f'读取了文件 {os.path.basename(path)} {start_line}-{last_read} 行{tail}')
        return body

class ListDirTool(Tool):
    _display_name = '列出目录'
    read_only = True
    parallel_safe = True

    @property
    def name(self) -> str:
        return 'list_dir'

    @property
    def description(self) -> str:
        return '列出指定目录下的内容。'

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            'path': {
                'type': 'string',
                'description': '目录的**绝对路径**。（必填）'
            }
        }

    def execute(self, path, result_consumer=None, **kwargs) -> dict:
        result_consumer = result_consumer or noop_consumer
        if not os.path.exists(path):
            result_consumer('目录不存在！', False)
            return {'ok': False, 'msg': '目录不存在！'}

        if not os.path.isdir(path):
            result_consumer('该路径不是目录！', False)
            return {'ok': False, 'msg': '该路径不是目录！'}
        
        ls = os.listdir(path)
        pname = os.path.basename(path)
        result_consumer(f'读取了目录 {pname}，共 {len(ls)} 项')
        return {'ok': True, 'path': path, 'result': ls, 'count': len(ls)}

