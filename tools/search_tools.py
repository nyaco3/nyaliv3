from .base_tool import Tool, noop_consumer
from typing import Any
import base64
from collections import deque
import fnmatch
import glob as glob_module
import json
import os
import shutil
import stat
import subprocess
import tempfile
import threading


class _ScanLimit(Exception):
    """无法保证 glob 结果完整。"""


def _real_directory(path):
    # Python 3.10/3.11 尚无 isjunction；Windows 保守地跳过目录重解析点。
    try:
        if isinstance(path, os.DirEntry):
            if not path.is_dir(follow_symlinks=False):
                return False
            if os.name != 'nt':
                return True
            info = path.stat(follow_symlinks=False)
        else:
            # lstat('link/') 会跟随链接；只去掉末尾分隔符，不折叠路径中的 ..。
            parent, name = os.path.split(path)
            info = os.lstat(path if name else parent)
    except OSError:
        return False
    if os.name == 'nt' and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    return stat.S_ISDIR(info.st_mode)


def _glob_paths(pattern, root, recursive, budget):
    """按路径段匹配。不能只过滤 iglob 的产出：零命中时它也可能无限下钻。"""
    if not glob_module.has_magic(pattern):
        for result in glob_module.iglob(pattern, root_dir=root):
            yield os.path.join(root, result)
        return

    drive, tail = os.path.splitdrive(pattern)
    if os.altsep:
        tail = tail.replace(os.altsep, os.sep)
    prefix = drive + tail[:len(tail) - len(tail.lstrip(os.sep))]
    parts = [part for part in tail.split(os.sep) if part]
    directory_only = tail.endswith(os.sep)
    no_links = recursive and '**' in parts
    base = os.path.join(root, prefix) if prefix else root or os.curdir
    if no_links and not _real_directory(base):
        return

    def entries(folder, part):
        nonlocal budget
        try:
            with os.scandir(folder) as it:
                for entry in it:
                    if budget <= 0:
                        raise _ScanLimit
                    budget -= 1  # 隐藏项、未匹配项和重复扫描也消耗预算
                    if entry.name.startswith('.') and not part.startswith('.'):
                        continue
                    if fnmatch.fnmatch(entry.name, part):
                        yield entry
        except OSError:
            return  # 与 glob 一致：忽略不可读目录

    def visit(folder, index, depth, continuing=False):
        if depth > 256:
            raise _ScanLimit
        part = parts[index]
        last = index == len(parts) - 1
        if recursive and part == '**':
            # ** 可匹配零层。裸 ** 不含根目录，而 dir/** 包含 dir 本身。
            if not last:
                yield from visit(folder, index + 1, depth + 1)
            elif not continuing and (prefix or folder != base):
                yield folder
            for entry in entries(folder, '*'):
                if last and (not directory_only or os.path.isdir(entry.path)):
                    yield entry.path
                if _real_directory(entry):
                    yield from visit(entry.path, index, depth + 1, continuing=True)
            return

        if glob_module.has_magic(part):
            paths = entries(folder, part)
        else:
            path = os.path.join(folder, part)
            paths = (path,) if os.path.lexists(path) else ()
        for path in paths:
            if last:
                if not directory_only or os.path.isdir(path):
                    yield os.fspath(path)
            elif (_real_directory(path) if no_links else os.path.isdir(path)):
                yield from visit(os.fspath(path), index + 1, depth + 1)

    if parts:
        yield from visit(base, 0, 0)


class GlobTool(Tool):
    _display_name = '查找文件'
    read_only = True
    parallel_safe = True

    # 默认 / 上限返回条数：`**/*` 这类宽泛模式在大仓库里能命中数千个文件，
    # 全量返回会撑爆上下文（每轮请求都要重复携带）。
    DEFAULT_MAX_RESULTS = 100
    MAX_RESULTS_LIMIT = 1000
    # 限制实际目录条目扫描和命中计数，不依赖是否有匹配。
    SCAN_LIMIT = 20000

    @property
    def name(self) -> str:
        return 'glob'

    @property
    def description(self) -> str:
        return (
            '使用 glob 模式匹配查找文件/目录。支持 ** 递归匹配，不递归进入链接目录。'
            f'默认最多返回 {self.DEFAULT_MAX_RESULTS} 条，超出会标记 truncated；'
            '请优先用具体的模式（如 `server/**/*.py`）或限定 root_dir，避免 `**/*`。'
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            'pattern': {
                'type': 'string',
                'description': 'glob 匹配模式，如 `**/*.py` 或 `something/*.py`。（必填）'
            },
            'root_dir': {
                'type': 'string',
                'description': '搜索的根目录，默认使用本会话的工作目录。'
            },
            'recursive': {
                'type': 'boolean',
                'description': '是否递归搜索子目录（启用 ** 匹配），默认为 True。'
            },
            'max_results': {
                'type': 'number',
                'description': (
                    f'最多返回多少条，默认 {self.DEFAULT_MAX_RESULTS}，'
                    f'上限 {self.MAX_RESULTS_LIMIT}。'
                )
            }
        }

    def execute(self, pattern, root_dir=None, recursive=True, max_results=None,
                result_consumer=None, **kwargs) -> dict:
        result_consumer = result_consumer or noop_consumer
        if root_dir is None:
            # 会话工作目录缺省（引擎以隐藏参数 __cwd__ 注入）
            root_dir = kwargs.get('__cwd__') or os.getcwd()

        try:
            limit = int(max_results) if max_results is not None else self.DEFAULT_MAX_RESULTS
        except (TypeError, ValueError):
            limit = self.DEFAULT_MAX_RESULTS
        limit = max(1, min(limit, self.MAX_RESULTS_LIMIT))

        # 惰性遍历：只保留前 limit 条，其余仅计数。
        matches: list[str] = []
        total = 0
        scan_capped = False
        try:
            for path in _glob_paths(pattern, root_dir, recursive, self.SCAN_LIMIT):
                total += 1
                if len(matches) < limit:
                    matches.append(os.path.normpath(path))
                if total >= self.SCAN_LIMIT:
                    raise _ScanLimit
        except _ScanLimit:
            scan_capped = True

        truncated = scan_capped or total > len(matches)
        if scan_capped:
            result_consumer(f'按 {pattern} 扫描达到上限，已找到 {total} 个结果，返回 {len(matches)} 个')
        elif truncated:
            result_consumer(f'按 {pattern} 找到 {total} 个结果，仅返回前 {len(matches)} 个')
        else:
            result_consumer(f'按 {pattern} 找到 {total} 个结果')

        result: dict[str, Any] = {
            'ok': True,
            'matches': matches,
            'count': total,
            'returned': len(matches),
            'truncated': truncated,
        }
        if scan_capped:
            result['count_is_lower_bound'] = True
            result['hint'] = (
                f'扫描达到安全上限，结果不完整（已找到 {total} 个，返回 {len(matches)} 个）。'
                '请限定 root_dir 或指定更具体的子目录后重试。'
            )
        elif truncated:
            result['hint'] = (
                f'共 {total} 个匹配，仅返回前 {len(matches)} 个。'
                '请收窄 pattern（如指定子目录/扩展名）或限定 root_dir；'
                '确需更多时调大 max_results（上限 '
                f'{self.MAX_RESULTS_LIMIT}）。'
            )
        return result


class GrepTool(Tool):
    _display_name = '搜索文本'
    read_only = True
    parallel_safe = True

    DEFAULT_MAX_LINE_CHARS = 300
    DEFAULT_MAX_TOTAL_CHARS = 8000
    MAX_RESULTS_LIMIT = 1000
    MAX_CONTEXT_LINES = 100
    MAX_LINE_CHARS_LIMIT = 16000
    MAX_TOTAL_CHARS_LIMIT = 60000
    SCAN_EVENT_LIMIT = 20000
    MAX_EVENT_CHARS = 1024 * 1024
    SEARCH_TIMEOUT = 30

    @property
    def name(self) -> str:
        return 'grep'

    @property
    def description(self) -> str:
        return (
            '使用 ripgrep 在文件或目录中递归搜索文本，遵循 .gitignore。'
            '结果按文件组织：路径仅显示一次，后续每行是“行号 原文”，保留缩进和空行；'
            '重叠或相邻上下文合并，不连续区间用 ... 分隔。'
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            'pattern': {'type': 'string', 'description': '要搜索的 ripgrep 正则表达式。（必填）'},
            'path': {'type': 'string', 'description': '目标文件或目录的**绝对路径**。（必填）'},
            'encoding': {'type': 'string', 'description': '文件编码（默认为 utf-8，支持 ripgrep 的编码标签）。'},
            'max_results': {'type': 'number', 'description': '最多返回多少个命中，默认 50，上限 1000。'},
            'context_lines': {'type': 'number', 'description': '每个命中行前后各 N 行上下文，默认 0，上限 100；重叠或相邻窗口合并。'},
            'max_line_chars': {'type': 'number', 'description': '单行原文字符上限，默认 300，范围 50~16000。'},
            'max_total_chars': {'type': 'number', 'description': '去重后源码展示的字符预算（含路径、行号、分隔符），默认 8000，范围 200~60000；超出停止并标记截断。'},
        }

    @staticmethod
    def _bounded_int(value, default: int, low: int, high: int) -> int:
        try:
            value = int(value)
        except (ValueError, TypeError, OverflowError):
            value = default
        return max(low, min(value, high))

    def execute(self, pattern, path, encoding='utf-8', max_results=50,
                context_lines=0, max_line_chars=300, max_total_chars=8000,
                result_consumer=None, **kwargs) -> dict:
        result_consumer = result_consumer or noop_consumer
        if not os.path.exists(path):
            msg = f'路径不存在：{path}'
            result_consumer(msg, False)
            return {'ok': False, 'msg': msg}
        if not os.path.isfile(path) and not os.path.isdir(path):
            msg = f'路径既不是文件也不是目录：{path}'
            result_consumer(msg, False)
            return {'ok': False, 'msg': msg}
        rg = shutil.which('rg')
        if rg is None:
            msg = '未找到 ripgrep（rg），请按 docs/grep-ripgrep.md 安装并确保 rg 位于 PATH。'
            result_consumer(msg, False)
            return {'ok': False, 'msg': msg}

        max_results = self._bounded_int(max_results, 50, 1, self.MAX_RESULTS_LIMIT)
        context_lines = self._bounded_int(context_lines, 0, 0, self.MAX_CONTEXT_LINES)
        max_line_chars = self._bounded_int(max_line_chars, 300, 50, self.MAX_LINE_CHARS_LIMIT)
        max_total_chars = self._bounded_int(max_total_chars, 8000, 200, self.MAX_TOTAL_CHARS_LIMIT)
        command = [rg, '--json', '--color', 'never', '--encoding', encoding]
        if context_lines:
            command.extend(['--context', str(context_lines)])
        command.extend(['--', pattern, path])

        # 内部 matches 现在每文件一项；content 已是最终源码展示，不再复制命中窗口。
        files: dict[str, dict] = {}
        total_chars = 0
        matched_count = 0
        truncated = False
        line_truncated = False
        stopped_early = False
        warnings = []
        history = deque(maxlen=context_lines)
        current_path = None
        tail_line = -1
        extra_match = False
        timed_out = threading.Event()

        def window_cost(result_path, rows):
            entry = files.get(result_path)
            last = entry['last_line'] if entry else None
            cost = 0
            for number, original in rows:
                if last is not None and number <= last:
                    continue
                text = original[:max_line_chars] + '…[截断]' if len(original) > max_line_chars else original
                if last is None:
                    prefix = ('\n' if files else '') + result_path + '\n'
                else:
                    prefix = '\n...\n' if number > last + 1 else '\n'
                cost += len(prefix) + len(f'{number} {text}')
                last = number
            return cost

        def add_line(result_path, lineno, original):
            nonlocal total_chars, line_truncated
            entry = files.get(result_path)
            if entry is not None and lineno <= entry['last_line']:
                return True
            clipped = len(original) > max_line_chars
            text = original[:max_line_chars] + '…[截断]' if clipped else original
            prefix = ''
            if entry is None:
                prefix = ('\n' if files else '') + result_path + '\n'
            else:
                prefix = '\n...\n' if lineno > entry['last_line'] + 1 else '\n'
            fragment = prefix + f'{lineno} {text}'
            if total_chars + len(fragment) > max_total_chars:
                return False
            if entry is None:
                entry = {'path': result_path, 'parts': [], 'last_line': 0}
                files[result_path] = entry
                # 文件标题由格式器添加；预算中已将其计入。
                entry['parts'].append(f'{lineno} {text}')
            else:
                entry['parts'].append(prefix + f'{lineno} {text}')
            entry['last_line'] = lineno
            total_chars += len(fragment)
            line_truncated = line_truncated or clipped
            return True

        try:
            with tempfile.TemporaryFile() as stderr_file:
                process = subprocess.Popen(
                    command, stdout=subprocess.PIPE, stderr=stderr_file,
                    text=True, encoding='utf-8', errors='replace',
                )

                def expire():
                    if process.poll() is None:
                        timed_out.set()
                        try:
                            process.terminate()
                        except OSError:
                            pass

                timer = threading.Timer(self.SEARCH_TIMEOUT, expire)
                timer.daemon = True
                timer.start()
                try:
                    assert process.stdout is not None
                    events = 0
                    while True:
                        raw = process.stdout.readline(self.MAX_EVENT_CHARS + 1)
                        if not raw:
                            break
                        events += 1
                        if len(raw) > self.MAX_EVENT_CHARS or events > self.SCAN_EVENT_LIMIT:
                            warnings.append('ripgrep 输出达到扫描安全上限，请收窄搜索范围。')
                            truncated = stopped_early = True
                            break
                        try:
                            event = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(event, dict):
                            continue
                        event_type = event.get('type')
                        if event_type in ('begin', 'end'):
                            history.clear()
                            current_path = None
                            tail_line = -1
                            if extra_match and event_type == 'end':
                                stopped_early = True
                                break
                            continue
                        if event_type not in ('match', 'context'):
                            continue
                        data = event.get('data', {})
                        if not isinstance(data, dict):
                            continue
                        lineno = data.get('line_number')
                        if not isinstance(lineno, int) or lineno < 1:
                            continue
                        original = self._rg_value(data.get('lines', {}))
                        # 只去掉一个行结束符，不 strip 原文缩进、空白行或多余 CR。
                        if original.endswith('\n'):
                            original = original[:-1]
                            if original.endswith('\r'):
                                original = original[:-1]
                        result_path = self._rg_value(data.get('path', {})) or path
                        if result_path != current_path:
                            history.clear()
                            current_path = result_path
                            tail_line = -1

                        selected = event_type == 'match' and matched_count < max_results
                        if event_type == 'match' and not selected:
                            extra_match = truncated = True
                        if selected:
                            window = [(number, source) for number, source in history
                                      if 0 < lineno - number <= context_lines]
                            window.append((lineno, original))
                            # 优先保住命中行，不能把剩余预算全花在前文后只返回无命中的片段。
                            while len(window) > 1 and total_chars + window_cost(result_path, window) > max_total_chars:
                                window.pop(0)
                                truncated = True
                            if total_chars + window_cost(result_path, window) > max_total_chars:
                                truncated = stopped_early = True
                                break
                            for number, source in window:
                                add_line(result_path, number, source)
                            matched_count += 1
                            tail_line = lineno + context_lines
                        elif lineno <= tail_line:
                            if not add_line(result_path, lineno, original):
                                truncated = stopped_early = True
                                break
                        if extra_match and lineno >= tail_line:
                            stopped_early = True
                            break
                        # history 仅保留有界、已按单行上限裁剪的前文。
                        if context_lines:
                            history.append((lineno, original[:max_line_chars + 1]))
                finally:
                    timer.cancel()
                    process.stdout.close()
                    if stopped_early and process.poll() is None:
                        process.terminate()
                    try:
                        return_code = process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        return_code = process.wait()
                stderr_file.seek(0)
                stderr_bytes = stderr_file.read(4001)
                stderr = stderr_bytes[:4000].decode('utf-8', errors='replace').strip()
                if len(stderr_bytes) > 4000:
                    stderr += '\n…[stderr 已截断]'
        except OSError as e:
            msg = f'无法启动 ripgrep：{e}'
            result_consumer(msg, False)
            return {'ok': False, 'msg': msg}

        if timed_out.is_set():
            # Keep the partial-result protocol, but distinguish a timeout from a normal result cap.
            from observability import emit
            emit('tool.search.timeout', level='WARNING', count=matched_count, error_code='timeout')
            truncated = stopped_early = True
            warnings.append(f'ripgrep 搜索超过 {self.SEARCH_TIMEOUT} 秒，请收窄搜索范围。')
        if not stopped_early and return_code not in (0, 1):
            msg = stderr or f'ripgrep 搜索失败（退出码 {return_code}）'
            result_consumer(msg, False)
            return {'ok': False, 'msg': msg, 'exit_code': return_code}
        if stderr:
            warnings.append(stderr[:1000] + ('\n…[stderr 已截断]' if len(stderr) > 1000 else ''))
        matches = [{'path': entry['path'], 'content': ''.join(entry['parts'])}
                   for entry in files.values()]
        result = {'ok': True, 'matches': matches, 'count': matched_count,
                  'truncated': truncated, 'line_truncated': line_truncated}
        if warnings:
            result['warning'] = '\n'.join(warnings)
        result_consumer(f'在 {path} 中返回 {matched_count} 个命中'
                        + ('，已截断' if truncated else ''))
        return result

    @staticmethod
    def _rg_value(value) -> str:
        if not isinstance(value, dict):
            return ''
        if isinstance(value.get('text'), str):
            return value['text']
        if 'bytes' in value:
            try:
                return base64.b64decode(value['bytes']).decode('utf-8', errors='replace')
            except (ValueError, TypeError):
                return ''
        return ''
