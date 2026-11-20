"""工具结果的纯模型视图；不改执行结果、raw_json 或持久化消息。

仅识别已知工具的状态包装；文本工具和未知工具的原始 JSON 不解包。
嵌套用户数据保留全部字段（包括 ok），正文字符串从不尝试 JSON 解析。
"""
from __future__ import annotations

from copy import deepcopy
import json
import re
from typing import Any

__all__ = ['format_tool_result', 'model_tool_messages']

# 静态白名单，不导入 tools/client，保证转换离线且无初始化副作用。
_TEXT_TOOLS = frozenset({
    'read_file', 'read_image', 'subagent', 'schedule', 'todo', 'load_skill',
})
_DICT_TOOLS = frozenset({
    'testest', 'list_dir', 'glob', 'grep', 'file_info', 'write_file', 'edit_file',
    'create_dir', 'copy_file', 'move_file', 'delete_file',
    'shell_exec', 'shell_get_output', 'shell_kill', 'shell_send_input',
    'http_request', 'convert_to_markdown', 'generate_image', 'simple_question',
    'fold_context', 'visualize', 'browser_open', 'browser_inspect',
    'browser_action', 'browser_screenshot', 'browser_close',
    'read_memory', 'list_memories', 'search_memories', 'create_memory', 'append_memory',
    'minecraft_get_block', 'minecraft_set_block', 'minecraft_delete_block',
    'minecraft_fill', 'minecraft_copy', 'minecraft_move', 'minecraft_circle', 'minecraft_draw',
})
_RAW_FIELDS = frozenset({'body', 'output', 'content', 'markdown', 'preview', 'preview_tail'})
_FALSE_FLAGS = frozenset({'truncated', 'line_truncated', 'count_is_lower_bound'})
_NUMBERED_LINE = re.compile(r'^(\d+)([: -])(.*)$')
# 仅识别引擎历史注入的格式，不按字段名称过滤工具真实返回的数据。
_LEGACY_PERMISSION_NOTE = re.compile(
    r'(?:⚠ 权限模式「完全放行」：已自动允许本次操作（未经人工确认）'
    r'|🛡 审批模型（[^\n]*?）已(?:批准|拒绝)：.*)', re.DOTALL,
)
_DENIAL_MESSAGES = {
    'shell_exec': ('用户拒绝执行该命令', '用户拒绝了该命令，未执行'),
    'shell_kill': ('用户拒绝终止任务，未执行',),
    'shell_send_input': ('用户拒绝发送输入，未执行',),
    'http_request': ('用户拒绝发送该请求', '用户拒绝了该请求，未发送'),
    'delete_file': ('用户拒绝删除，未执行', '用户拒绝了删除操作，未执行'),
    'fold_context': ('用户拒绝了折叠上下文，历史保持不变',),
    'browser_open': ('用户未允许本次浏览器操作，未执行',),
    'browser_action': ('用户未允许本次浏览器操作，未执行',),
}
_PERMISSION_TOOLS = frozenset(_DENIAL_MESSAGES)
_NO_REPEAT = '不要原样重试；如需继续，请说明原因并确认下一步。'


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


def _indent(value: str) -> str:
    return '\n'.join('  ' + line for line in value.split('\n'))


def _plain(value: Any) -> str:
    """已确认工具包装内部的可读结构；保留对象层级和列表边界，不删除嵌套字段。"""
    if isinstance(value, dict):
        return '\n'.join(_field(str(key), item) for key, item in value.items()) or '（空对象）'
    if isinstance(value, list):
        if not value:
            return '（空列表）'
        if any(isinstance(item, (dict, list)) for item in value):
            items = []
            for item in value:
                first, separator, rest = _plain(item).partition('\n')
                items.append('- ' + first + ('\n' + _indent(rest) if separator else ''))
            return '\n'.join(items)
        return '\n'.join(_plain(item) for item in value)
    return _text(value)


def _field(key: str, value: Any) -> str:
    if key in {'msg', 'message'} and isinstance(value, str):
        return value
    # 业务正文是不可解释的原文；即使是 JSON 字符串也不解析/删字段。
    if key in _RAW_FIELDS:
        return f'{key}:\n{_text(value)}'
    if isinstance(value, (dict, list)):
        return f'{key}:\n{_indent(_plain(value))}'
    return f'{key}: {_text(value)}'


def _grep_source(matches: list) -> str | None:
    """新文件聚合结构 / 旧逐命中窗口兼容；不触及历史存储。"""
    files: dict[str, dict] = {}
    for item in matches:
        if (not isinstance(item, dict) or set(item) != {'path', 'content'}
                or not isinstance(item['path'], str) or not isinstance(item['content'], str)):
            return None
        path, content = item['path'], item['content']
        entry = files.setdefault(path, {'lines': {}, 'raw': []})
        rows = []
        for row in content.split('\n'):
            if row == '...':
                continue
            parsed = _NUMBERED_LINE.fullmatch(row)
            if parsed is None:
                # 旧记录中最后的换行不是额外源码行。
                if not row and content.endswith('\n'):
                    continue
                entry['raw'].append(content)
                rows = []
                break
            rows.append((int(parsed[1]), parsed[2], parsed[3]))
        for number, delimiter, original in rows:
            # 旧重叠窗口优先采用命中行，其余完全相同的行只保留一次。
            if number not in entry['lines'] or delimiter == ':':
                entry['lines'][number] = (delimiter, original)
    parts = []
    for path, entry in files.items():
        lines = [path]
        previous = None
        for number, (_, original) in sorted(entry['lines'].items()):
            if previous is not None and number > previous + 1:
                lines.append('...')
            lines.append(f'{number} {original}')
            previous = number
        lines.extend(entry['raw'])
        parts.append('\n'.join(lines))
    return '\n'.join(parts)


def _without_legacy_prefix(content: str) -> str:
    if content.startswith('【'):
        prefix, separator, result = content[1:].partition('】\n')
        if separator and _LEGACY_PERMISSION_NOTE.fullmatch(prefix):
            return result
    return content


def _neutral_denial(name: str) -> str:
    detail = '历史保持不变。' if name == 'fold_context' else ''
    return f'操作被拒绝，未执行。{detail}{_NO_REPEAT}'


def _permission_result(name: str, data: dict) -> dict:
    """仅转换已知的授权包装；不扫描业务正文、嵌套数据和错误细节。"""
    if data.get('ok') is False and data.get('code') == 'tool_disabled' and data.get('error') == (
        f'工具 {name} 已被用户在本会话中禁用，本次未执行。'
    ):
        return {**data, 'error': f'工具 {name} 当前不可用，本次未执行。{_NO_REPEAT}'}
    if name not in _PERMISSION_TOOLS:
        return data
    note = data.get('permission_note')
    if isinstance(note, str) and _LEGACY_PERMISSION_NOTE.fullmatch(note):
        data = {key: value for key, value in data.items() if key != 'permission_note'}
    if data.get('redirected') is True:
        # 老引擎把审批备注连同正文落盘；历史重定向的预览也可能带有包装。
        for key in ('preview', 'preview_tail'):
            preview = data.get(key)
            if not isinstance(preview, str):
                continue
            cleaned = _without_legacy_prefix(preview) if key == 'preview' else preview
            head, sep, trailer = cleaned.rpartition('\n=== permission_note ===\n')
            if sep and _LEGACY_PERMISSION_NOTE.fullmatch(trailer.removesuffix('\n')):
                cleaned = head + '\n'
            if key == 'preview' and data.get('ok') is False:
                for denial in _DENIAL_MESSAGES[name]:
                    prefix = f'=== ok ===\nfalse\n=== msg ===\n{denial}\n'
                    if cleaned.startswith(prefix):
                        cleaned = cleaned.replace(prefix, f'=== ok ===\nfalse\n=== msg ===\n{_neutral_denial(name)}\n', 1)
                        break
            if cleaned != preview:
                data = {**data, key: cleaned}
    if data.get('ok') is False:
        if name == 'fold_context' and data.get('error') == '折叠上下文需要用户批准，仅 Web 对话可用':
            return {**data, 'error': '当前环境无法折叠上下文，历史保持不变。'}
        for key in ('msg', 'message'):
            if data.get(key) in _DENIAL_MESSAGES[name]:
                data = {**data, key: _neutral_denial(name)}
                if name in {'browser_open', 'browser_action'} and data.get('error') == 'user_denied':
                    data['error'] = 'operation_denied'
                break
    return data


def format_tool_result(name: str, content: Any) -> str:
    """已知包装 → 可读文本；其他原始字符串不重新包装，除去明确的授权元数据。"""
    known = name in _DICT_TOOLS or name in _TEXT_TOOLS
    data = content
    preserve_text = isinstance(content, str) and (name in _TEXT_TOOLS or not known)
    if isinstance(content, str):
        if preserve_text and '"tool_disabled"' not in content:
            return content
        if name in _PERMISSION_TOOLS:
            content = _without_legacy_prefix(content)
        try:
            data = json.loads(content)
        except (ValueError, TypeError):
            return content
    if not isinstance(data, dict):
        return content if isinstance(content, str) else _text(content)
    projected = _permission_result(name, data)
    if preserve_text or not known or (not isinstance(projected.get('ok'), bool)
                                      and not (name == 'simple_question' and 'answer' in projected)):
        if projected is not data:
            return _text(projected)
        return content if isinstance(content, str) else _text(content)
    data = projected
    success = data.get('ok') is True
    parts = [] if data.get('ok') is not False else ['失败']
    handled = {'ok'}
    if name == 'grep' and success and isinstance(data.get('matches'), list):
        source = _grep_source(data['matches'])
        if source is not None:
            handled.update({'matches', 'count', 'returned', 'truncated', 'line_truncated'})
            if source:
                parts.append(source)
            elif not data.get('truncated'):
                parts.append('无匹配。')
            if data.get('truncated'):
                parts.append('[结果已截断：达到预算或搜索上限，请缩小范围或调整参数。]')
            if data.get('line_truncated'):
                parts.append('[部分长行已截断：需要完整原文时请用 read_file 定位读取。]')
    if success and name == 'list_dir' and isinstance(data.get('path'), str):
        entries = data.get('result')
        if isinstance(entries, list) and all(isinstance(item, str) for item in entries):
            handled.update({'path', 'result'})
            parts.append(data['path'] + '\n' + ('\n'.join(entries) if entries else '（空目录）'))
    if success and name == 'glob' and isinstance(data.get('matches'), list):
        if all(isinstance(item, str) for item in data['matches']):
            handled.add('matches')
            parts.append('\n'.join(data['matches']) or '无匹配。')
    if success and name == 'edit_file' and isinstance(data.get('msg'), str):
        handled.update({'matches', 'replaced'})
    for key, value in data.items():
        if key in handled:
            continue
        if key in _FALSE_FLAGS and value is False:
            continue
        if (success and name in {'glob', 'list_dir'} and key in {'count', 'returned'}
                and not data.get('truncated') and not data.get('count_is_lower_bound')):
            continue
        parts.append(_field(key, value))
    return '\n'.join(parts) or '完成'


def model_tool_messages(messages: list[dict]) -> list[dict]:
    """独立副本，按 tool_call_id 找工具名；只替换 role=tool 的 content。

    一次顺序遍历避免后文复用 ID 污染前文，历史缺失的调用保留原样；图片、
    response_items、tool_results（含前端 raw_json）等元数据不做改写。
    """
    result = deepcopy(messages)
    names: dict[str, str] = {}
    for message in result:
        if message.get('role') == 'assistant':
            for call in message.get('tool_calls') or []:
                if not isinstance(call, dict):
                    continue
                function = call.get('function')
                if isinstance(function, dict) and call.get('id') and isinstance(function.get('name'), str):
                    names[call['id']] = function['name']
        elif message.get('role') == 'tool':
            name = names.get(message.get('tool_call_id'))
            if name is not None:
                message['content'] = format_tool_result(name, message.get('content', ''))
    return result
