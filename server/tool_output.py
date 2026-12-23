"""工具结果体积保护：超大结果落盘 + 重定向。

背景：工具结果会被写回对话历史，之后每一轮请求都要重复携带。一次 `glob **/*`
返回 500KB，就意味着后续每轮都多发 500KB，并且让提示词缓存整段失效。

策略：``spill_if_oversized()`` 在引擎把结果写回 ``seq.tool()`` **之前**调用——
结果超过阈值时，把全文保存到 ``<cwd>/<数据目录>/temp/``，写回历史的只是一段很短的
「重定向 JSON」（路径 / 总量 / 头部预览 / 读取提示）。持久化内容与前端 ``raw_json``
都使用重定向后的版本，刷新后的历史回放与实时展示保持一致。

约束：
- 重定向 JSON 的首键必须是 ``ok``，并保留原结果的 ``exit_code``——
  ``compaction.py`` 靠它们判断工具结果成败（折叠占位符 成功 / 失败）。
- 声明 ``spill_exempt = True`` 的工具跳过（read_file 落盘后还要靠它读，会死循环；
  文档转换 / Skill 加载自带分页或需要完整正文）。
- 任何落盘失败都不得抛异常，降级为头尾截断的内联文本。
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import Any

from data_dir import data_dir_name
from observability import emit

# 超过该字符数的结果落盘（默认约 6~10K token）。
# 解析优先级：调用方显式 threshold > 工具 `spill_threshold` 属性 > 环境变量 > 本默认值。
SPILL_THRESHOLD_CHARS = 24000
# 环境变量名：不改代码即可调整全局默认阈值（非法值 / 过小值回退到默认）。
SPILL_THRESHOLD_ENV = 'NYALIV3_SPILL_THRESHOLD'
MIN_SPILL_THRESHOLD = 1000
# 重定向 JSON 中携带的头 / 尾预览字符数（shell 日志等关键信息常在末尾，故带尾部）。
PREVIEW_CHARS = 1500
PREVIEW_TAIL_CHARS = 1500
# 落盘失败时内联保留的头 / 尾字符数。
FALLBACK_HEAD_CHARS = 3000
FALLBACK_TAIL_CHARS = 1000

_SAFE = re.compile(r'[^A-Za-z0-9_.-]+')


def temp_dir(cwd: str | None = None) -> str:
    """会话工作目录下的自动落盘目录（与 http_request 一致）。"""
    return os.path.join(os.path.abspath(cwd or os.getcwd()), data_dir_name(), 'temp')


def _readable(text: str) -> tuple[str, str]:
    """把结果渲染成「可按行阅读」的文本，返回 (内容, 扩展名)。

    工具结果多为单行 JSON：不展开的话 read_file 按行范围读取等于整个读回来。
    - dict：逐键分段；含换行的字符串值（命令输出等）原样还原换行。
    - 其他 JSON（list 等）：indent=2 展开，一项一行。
    - 非 JSON：原样。
    """
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return text, '.txt'
    if isinstance(parsed, dict):
        parts: list[str] = []
        for key, value in parsed.items():
            if isinstance(value, str):
                body = value
            else:
                body = json.dumps(value, ensure_ascii=False, indent=2)
            parts.append(f'=== {key} ===\n{body}')
        return '\n'.join(parts) + '\n', '.txt'
    if isinstance(parsed, list):
        return json.dumps(parsed, ensure_ascii=False, indent=2) + '\n', '.json'
    return text, '.txt'


def _inherit_status(text: str) -> dict[str, Any]:
    """从原结果继承 ok / exit_code，保持 compaction 对成败的判断不变。"""
    status: dict[str, Any] = {'ok': True}
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return status
    if isinstance(parsed, dict):
        if isinstance(parsed.get('ok'), bool):
            status['ok'] = parsed['ok']
        if isinstance(parsed.get('exit_code'), int) and not isinstance(parsed['exit_code'], bool):
            status['exit_code'] = parsed['exit_code']
    return status


def _fallback_inline(text: str, reason: str) -> str:
    """落盘失败的降级：头尾截断内联。保持 JSON 合法性不可能，故明确标注。"""
    omitted = len(text) - FALLBACK_HEAD_CHARS - FALLBACK_TAIL_CHARS
    return (
        f'{text[:FALLBACK_HEAD_CHARS]}\n\n'
        f'... [结果共 {len(text)} 字符，中间 {omitted} 字符已省略；落盘失败：{reason}] ...\n\n'
        f'{text[-FALLBACK_TAIL_CHARS:]}'
    )


def _valid_threshold(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n >= MIN_SPILL_THRESHOLD else None


def resolve_threshold(tool: Any = None, threshold: int | None = None) -> int:
    """显式参数 > 工具 spill_threshold > 环境变量 > 默认值。非法 / 过小的值逐级回退。"""
    for candidate in (threshold, getattr(tool, 'spill_threshold', None), os.environ.get(SPILL_THRESHOLD_ENV)):
        if candidate is None or candidate == '':
            continue
        valid = _valid_threshold(candidate)
        if valid is not None:
            return valid
    return SPILL_THRESHOLD_CHARS


def spill_if_oversized(
    text: str,
    *,
    tool: Any = None,
    tool_name: str = 'tool',
    call_id: str = '',
    cwd: str | None = None,
    threshold: int | None = None,
) -> str:
    """结果超阈值时落盘并返回重定向 JSON；否则原样返回。永不抛异常。"""
    if not isinstance(text, str):
        return text
    if getattr(tool, 'spill_exempt', False):
        return text
    if len(text) <= resolve_threshold(tool, threshold):
        return text

    try:
        content, ext = _readable(text)
        directory = temp_dir(cwd)
        os.makedirs(directory, exist_ok=True)
        stamp = time.strftime('%Y%m%d_%H%M%S')
        suffix = _SAFE.sub('', call_id)[-12:] or str(time.time_ns())[-8:]
        path = os.path.join(
            directory, f'tool_{_SAFE.sub("", tool_name) or "tool"}_{stamp}_{suffix}{ext}',
        )
        with open(path, 'w', encoding='utf-8') as f:
            f.write(content)
    except Exception as e:  # noqa: BLE001 —— 保护层绝不能把工具调用本身搞崩
        emit('tool.output.fallback', level='WARNING', operation='spill', reason='inline_truncate', exc=e)
        return _fallback_inline(text, str(e))

    total_lines = content.count('\n') + (0 if content.endswith('\n') else 1)
    redirect = _inherit_status(text)
    redirect.update({
        'redirected': True,
        'msg': (
            f'工具结果过大（{len(text)} 字符），未直接返回；'
            f'完整内容已保存到文件，请按需读取。'
        ),
        'saved_path': path,
        'total_chars': len(text),
        'total_lines': total_lines,
        'preview': content[:PREVIEW_CHARS],
    })
    if len(content) > PREVIEW_CHARS + PREVIEW_TAIL_CHARS:
        redirect['preview_tail'] = content[-PREVIEW_TAIL_CHARS:]
    redirect.update({
        'hint': (
            '用 read_file(path=saved_path, start_line, end_line) 分段读取，'
            '或用 grep 在该文件中检索；也可以收窄查询条件后重试。'
        ),
    })
    return json.dumps(redirect, ensure_ascii=False)
