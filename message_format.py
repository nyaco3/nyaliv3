"""Workbench 消息视图：持久化保留原文，模型侧直出正文，内部可生成 XML。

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


_USER_TEXT_START = '<user>\n<text>'
_USER_TEXT_END = '</text>'


def user_metadata_offset(content: str) -> int:
    """模型视图中，服务端元数据从最后一个 </text> 后开始。"""
    if content.startswith(_USER_TEXT_START):
        # 后面的元数据都已转义，只有用户正文里可能出现同名结束标记。
        end = content.rfind(_USER_TEXT_END, len(_USER_TEXT_START))
        if end != -1:
            return end + len(_USER_TEXT_END)
    return 0


def user_xml(content: str, meta=None, *, folded=False, raw_text=False) -> str:
    text = content or ''
    if not raw_text:
        # 将 CDATA 结束符拆到相邻区段，供内部 XML 解析。
        text = '<![CDATA[' + text.replace(']]>', ']]]]><![CDATA[>') + ']]>'
    parts = [_USER_TEXT_START + text + _USER_TEXT_END]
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
            if file.get('media_kind') in ('audio', 'video'):
                attrs += ' attachment_id="' + escape(str(file.get('id') or ''), quote=True) + '"'
                if file['media_kind'] == 'video':
                    text = '（视频附件；使用 read_video 并传入 attachment_id 读取）'
                else:
                    text = '（音频附件；作为原生音频输入提供）' if not folded else '（音频输入已按上下文折叠）'
            else:
                text = file.get('content') if file.get('inline') else '（附件引用；需要时读取该路径）'
            parts.append('<file' + attrs + '>' + escape(str(text or ''), quote=False) + '</file>')
    return '\n'.join([*parts, '</user>'])


def model_user_messages(messages, *, prune_upto=0, raw_text=False):
    """默认生成可解析的 XML；模型 API 使用不转义的正文视图。"""
    result, index = [], 0
    for raw in messages:
        message = dict(raw)
        meta = message.pop('user_meta', None)
        message.pop('_audio_ids', None)
        if message.get('role') == 'user':
            folded = index < prune_upto
            message['content'] = user_xml(message.get('content') or '', meta,
                                          folded=folded, raw_text=raw_text)
            if not folded and valid_meta(meta):
                audio_ids = [file['id'] for file in meta.get('files') or []
                             if isinstance(file, dict) and file.get('media_kind') == 'audio'
                             and isinstance(file.get('id'), str) and file['id']]
                if audio_ids:
                    message['_audio_ids'] = audio_ids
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
