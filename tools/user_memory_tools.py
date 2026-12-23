"""用户画像记忆工具——共享记忆系统。

将用户的生活偏好、近期关注、经历与处境等信息抽象为「用户画像记忆」进行管理。
每条记忆有唯一的名称，内容以自然语言记录。
Agent 无需关心底层存储细节，只需通过记忆名存取即可。

本模块供角色共享用户画像记忆，存储目录：tools/user_memory/data/memories/
"""

from observability import emit
from tools.base_tool import Tool, noop_consumer

from typing import Any
import os
import glob as glob_module
import fnmatch
import re


# ── 记忆存储目录 ─────────────────────────────────────
_DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'user_memory', 'data')
MEMORY_DIR = os.path.join(_DATA_DIR, 'memories')


def _ensure_dir() -> None:
    """确保存储目录存在。"""
    os.makedirs(MEMORY_DIR, exist_ok=True)


def _path(name: str) -> str:
    """将记忆名转换为文件路径，自动处理后缀。"""
    return os.path.join(MEMORY_DIR, f"{name}.md")


# ── 工具类 ───────────────────────────────────────────


class ReadMemoryTool(Tool):
    """读取一条记忆的完整内容。"""

    _display_name = '读取记忆'
    read_only = True
    parallel_safe = True

    @property
    def name(self) -> str:
        return 'read_memory'

    @property
    def description(self) -> str:
        return '读取一条记忆的完整内容。'

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            'name': {
                'type': 'string',
                'description': '记忆的名称。（必填）'
            }
        }

    def execute(self, name, result_consumer=None, **kwargs) -> dict:
        result_consumer = result_consumer or noop_consumer
        _ensure_dir()
        path = _path(name)
        if not os.path.exists(path):
            result_consumer(f'未找到记忆「{name}」', False)
            return {'ok': False, 'msg': f'未找到名为「{name}」的记忆。'}
        try:
            with open(path, 'r', encoding='utf-8') as f:
                content = f.read()
            result_consumer(f'阅读了记忆「{name}」')
            return {'ok': True, 'name': name, 'content': content}
        except Exception as e:
            result_consumer(f'读取记忆失败：{e}', False)
            return {'ok': False, 'msg': f'读取记忆失败：{e}'}


class ListMemoryTool(Tool):
    """列出所有记忆的名称。"""

    _display_name = '列出记忆'
    read_only = True
    parallel_safe = True

    @property
    def name(self) -> str:
        return 'list_memories'

    @property
    def description(self) -> str:
        return '列出所有记忆的名称列表。'

    @property
    def parameters(self) -> dict[str, Any]:
        return {}

    def execute(self, result_consumer=None, **kwargs) -> dict:
        result_consumer = result_consumer or noop_consumer
        _ensure_dir()
        try:
            files = glob_module.glob(os.path.join(MEMORY_DIR, '*.md'))
            names = sorted(os.path.splitext(os.path.basename(f))[0] for f in files)
            result_consumer(f'找到 {len(names)} 条记忆')
            return {'ok': True, 'memories': names, 'count': len(names)}
        except Exception as e:
            result_consumer(f'列出记忆失败：{e}', False)
            return {'ok': False, 'msg': f'列出记忆失败：{e}'}


class CreateMemoryTool(Tool):
    """创建一条新的记忆。如已存在则拒绝，防止误覆写。"""

    _display_name = '创建记忆'

    @property
    def name(self) -> str:
        return 'create_memory'

    @property
    def description(self) -> str:
        return (
            '创建一条新的记忆。如果同名记忆已存在则拒绝执行，'
            '此时可使用 append_memory 添加内容。'
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            'name': {
                'type': 'string',
                'description': '记忆的名称。（必填）'
            },
            'content': {
                'type': 'string',
                'description': '记忆的内容。（必填）'
            }
        }

    def execute(self, name, content, result_consumer=None, **kwargs) -> dict:
        result_consumer = result_consumer or noop_consumer
        _ensure_dir()
        path = _path(name)
        if os.path.exists(path):
            result_consumer(f'名为「{name}」的记忆已存在', False)
            return {
                'ok': False,
                'msg': f'名为「{name}」的记忆已存在。如需追加内容请使用 append_memory。'
            }
        try:
            with open(path, 'w', encoding='utf-8') as f:
                f.write(content)
            result_consumer(f'记忆「{name}」已创建')
            return {'ok': True, 'msg': f'记忆「{name}」已创建。'}
        except Exception as e:
            result_consumer(f'创建记忆失败：{e}', False)
            return {'ok': False, 'msg': f'创建记忆失败：{e}'}


class AppendMemoryTool(Tool):
    """向已有记忆追加内容。记忆不存在时自动创建。"""

    _display_name = '追加记忆'

    @property
    def name(self) -> str:
        return 'append_memory'

    @property
    def description(self) -> str:
        return '向已有的记忆追加新的内容。如该记忆不存在则自动创建。'

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            'name': {
                'type': 'string',
                'description': '记忆的名称。（必填）'
            },
            'content': {
                'type': 'string',
                'description': '要追加的内容。（必填）'
            }
        }

    def execute(self, name, content, result_consumer=None, **kwargs) -> dict:
        result_consumer = result_consumer or noop_consumer
        _ensure_dir()
        path = _path(name)
        try:
            with open(path, 'a', encoding='utf-8') as f:
                f.write('\n' + content if os.path.exists(path) else content)
            result_consumer(f'记忆「{name}」已更新')
            return {'ok': True, 'msg': f'记忆「{name}」已更新。'}
        except Exception as e:
            result_consumer(f'追加内容失败：{e}', False)
            return {'ok': False, 'msg': f'追加内容失败：{e}'}


class SearchMemoryTool(Tool):
    """搜索记忆，可按名称和/或内容匹配。不指定条件则返回所有记忆名。"""

    _display_name = '搜索记忆'
    read_only = True
    parallel_safe = True

    @property
    def name(self) -> str:
        return 'search_memories'

    @property
    def description(self) -> str:
        return (
            '搜索记忆，可按记忆名称和/或内容关键词进行匹配。'
            '不指定任何条件则返回所有记忆的名称列表。'
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            'name_pattern': {
                'type': 'string',
                'description': '按记忆名称模糊搜索，支持通配符，如 `*生日*`。'
            },
            'content_pattern': {
                'type': 'string',
                'description': '按记忆内容关键词搜索，支持正则表达式。'
            },
            'max_results': {
                'type': 'number',
                'description': '最多返回多少条结果，默认为 20。'
            }
        }

    def execute(self, name_pattern=None, content_pattern=None, max_results=20, result_consumer=None, **kwargs) -> dict:
        result_consumer = result_consumer or noop_consumer
        _ensure_dir()
        try:
            all_files = glob_module.glob(os.path.join(MEMORY_DIR, '*.md'))
            matched = []
            skipped = 0

            for f in all_files:
                mem_name = os.path.splitext(os.path.basename(f))[0]

                # 按名称过滤
                if name_pattern:
                    if not fnmatch.fnmatch(mem_name, name_pattern):
                        continue

                # 按内容过滤
                if content_pattern:
                    try:
                        with open(f, 'r', encoding='utf-8') as fh:
                            content = fh.read()
                        if not re.search(content_pattern, content):
                            continue
                    except Exception:
                        skipped += 1
                        continue

                matched.append(mem_name)
                if len(matched) >= max_results:
                    break

            if skipped:
                emit('memory.search.partial', level='WARNING', count=skipped, reason='read_or_match')
            result_consumer(f'搜索到 {len(matched)} 条相关记忆')
            return {
                'ok': True,
                'matches': sorted(matched),
                'count': len(matched)
            }
        except Exception as e:
            result_consumer(f'搜索记忆失败：{e}', False)
            return {'ok': False, 'msg': f'搜索记忆失败：{e}'}
