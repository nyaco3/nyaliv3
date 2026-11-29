"""模型视图 UTF-8 分类字节快照；不是 token 估算，也不返回正文。

口径是协议适配前的规范消息视图（含图片 Artifact 引用、非图片 base64/HTTP JSON
转义开销）。response_items 与正文/tool_calls 是互斥回放视图，不重复计数。
"""
from __future__ import annotations
import json
import re
import time

from message_format import user_metadata_offset

NAMESPACE = 'context_usage'
KEY = 'latest'
LABELS = {'system': '系统指令', 'project_files': '项目文件', 'skills': 'Skill 正文',
          'tool_schema': '工具定义', 'tool_calls': '工具调用', 'tool_results': '工具结果',
          'user': '用户消息', 'assistant': '助手正文', 'reasoning': '推理状态',
          'images': '图片引用', 'protocol': '结构信息'}
# project_file 仅兼容改造早期的快照；新 system 与 user 统一采用 file。
_SPLIT = re.compile(r'<(project_file|file|skill)\b[^>]*>.*?</\1>', re.S)


def empty_snapshot():
    return {'basis': 'utf8', 'total_bytes': 0, 'categories': [], 'updated_at': 0,
            'available': False}


def snapshot(messages, tools=None):
    buckets = {key: {'key': key, 'label': label, 'bytes': 0, 'count': 0}
               for key, label in LABELS.items()}

    def add(key, value):
        if value is None or value == '' or value == []:
            return
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(',', ':'))
        buckets[key]['bytes'] += len(text.encode('utf-8'))
        buckets[key]['count'] += 1

    def content(key, text):
        if not isinstance(text, str):
            add(key, text)
            return
        start = 0
        scan_start = user_metadata_offset(text) if key == 'user' else 0
        for match in _SPLIT.finditer(text, scan_start):
            tag = match.group(1)
            add(key, text[start:match.start()])
            category = ('project_files' if key == 'system' and tag in ('file', 'project_file')
                        else 'skills' if key == 'user' and tag == 'skill' else key)
            add(category, match.group())
            start = match.end()
        add(key, text[start:])

    for raw in messages:
        if raw.get('role') == 'subagent':
            continue
        m = dict(raw)
        role = m.pop('role', '')
        add('protocol', role)
        # UI、来源信息及用户快照不进入请求，不计数。
        for key in ('tool_results', 'timing', 'response_origin', 'reasoning_summary', 'image_outputs', 'user_meta'):
            m.pop(key, None)
        add('images', m.pop('image_inputs', None))
        items = m.pop('response_items', None)
        if role == 'assistant' and items:
            for item in items:
                kind = item.get('type')
                add('reasoning' if kind == 'reasoning' else
                    'tool_calls' if kind == 'function_call' else 'assistant', item)
            for key in ('content', 'tool_calls', 'reasoning_content'):
                m.pop(key, None)
        else:
            content({'system': 'system', 'user': 'user', 'tool': 'tool_results',
                     'assistant': 'assistant'}.get(role, 'protocol'), m.pop('content', None))
            add('reasoning', m.pop('reasoning_content', None))
            add('tool_calls', m.pop('tool_calls', None))
        if m:
            add('protocol', m)
    add('tool_schema', tools)
    categories = list(buckets.values())
    return {'basis': 'utf8', 'total_bytes': sum(item['bytes'] for item in categories),
            'categories': categories, 'updated_at': time.time(), 'available': True}


def record(seq, messages, tools=None):
    data = snapshot(messages, tools)
    seq._context_usage = data
    callback = getattr(seq, '_context_usage_consumer', None)
    if callback is not None:
        callback(data)
    return data
