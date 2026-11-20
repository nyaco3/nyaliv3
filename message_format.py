"""Workbench 消息视图：持久化保留原文，模型侧使用确定性 XML。

user_meta 只由服务端创建；HTTP 历史必须先与数据库匹配，不相信客户端快照。
本模块没有网络/数据库副作用。
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path


def freeze_user_meta(*, timezone_offset: int | None = None, skill=None, files=None, now=None):
    instant = now or datetime.now(timezone.utc)
    local = (instant.astimezone(timezone(timedelta(minutes=-timezone_offset)))
             if timezone_offset is not None else instant.astimezone())
    return {'version': 1, 'time': local.strftime('%Y-%m-%d %H:%M:%S'),
            'skill': deepcopy(skill), 'files': deepcopy(files or [])}


def valid_meta(meta):
    return isinstance(meta, dict) and meta.get('version') == 1


def user_xml(content: str, meta=None, *, folded=False) -> str:
    parts = ['<user>', '<text>' + escape(content or '', quote=False) + '</text>']
    if valid_meta(meta):
        if meta.get('time'):
            parts.append('<time>' + escape(str(meta['time'])) + '</time>')
        skill = meta.get('skill')
        if isinstance(skill, dict):
            body = str(skill.get('content') or '')
            if folded:
                body = '（Skill 正文已按上下文折叠线折叠；原文仍保存在会话历史中）'
            parts.append('<skill title="' + escape(str(skill.get('title') or skill.get('name') or ''), quote=True)
                         + '">' + escape(body, quote=False) + '</skill>')
        for file in meta.get('files') or []:
            if not isinstance(file, dict):
                continue
            attrs = ' path="' + escape(str(file.get('path') or ''), quote=True) + '"'
            attrs += ' name="' + escape(str(file.get('name') or ''), quote=True) + '"'
            text = file.get('content') if file.get('inline') else '（附件引用；需要时读取该路径）'
            parts.append('<file' + attrs + '>' + escape(str(text or ''), quote=False) + '</file>')
    return '\n'.join([*parts, '</user>'])


def model_user_messages(messages, *, prune_upto=0):
    result, index = [], 0
    for raw in messages:
        message = dict(raw)
        meta = message.pop('user_meta', None)
        if message.get('role') == 'user':
            message['content'] = user_xml(message.get('content') or '', meta,
                                          folded=index < prune_upto)
        if message.get('role') != 'system':
            index += 1
        result.append(message)
    return result


def project_files(cwd=None):
    """只读 cwd 顶层的两个显式项目文件；全文注入，不静默截断。"""
    root = Path(cwd or Path.cwd()).expanduser().resolve()
    result = []
    for name in ('AGENTS.md', 'CLAUDE.md'):
        path = root / name
        if path.is_file():
            result.append({'name': name, 'path': str(path), 'content': path.read_text(encoding='utf-8-sig')})
    return result


def system_xml(blocks, files):
    sections = ['<system>']
    for name, body in blocks:
        if body:
            sections.append('<section name="' + escape(name, quote=True) + '">'
                            + escape(str(body), quote=False) + '</section>')
    for file in files:
        sections.append('<file path="' + escape(file['path'], quote=True)
                        + '" name="' + escape(file['name'], quote=True) + '">'
                        + escape(file['content'], quote=False) + '</file>')
    return '\n\n'.join([*sections, '</system>'])


def reconcile_user_meta(messages, saved_messages):
    """按角色/用户原文未改的前缀恢复快照；不依赖前端内部展示 JSON 排版。

    快照只来自同位置、同原文的数据库 user；编辑某条 user 后不沿用其后快照。
    """
    prefix = True
    for index, message in enumerate(messages):
        message.pop('user_meta', None)
        saved = saved_messages[index] if index < len(saved_messages) else None
        matches = bool(saved and message.get('role') == saved.get('role'))
        if matches and message.get('role') == 'user':
            matches = (message.get('content') or '') == (saved.get('content') or '')
        if matches and message.get('role') == 'tool':
            matches = message.get('tool_call_id') == saved.get('tool_call_id')
        prefix = prefix and matches
        if prefix and message.get('role') == 'user' and valid_meta(saved.get('user_meta')):
            message['user_meta'] = deepcopy(saved['user_meta'])
