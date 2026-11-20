"""工具 schema -> Responses payload -> 引擎执行：仅临时文件、离线模型流。

不能只调用 EditFileTool.execute()：Responses 未显式 strict=false 时可能
把所有 properties 归一为必填，使两种互斥模式都无法正确发参。
"""
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest
import requests

import client
from message import MessageSeq
from server import engine
from tool_result_text import format_tool_result
from tools.read_tools import ReadFileTool
from tools.write_tools import EditFileTool


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('工具契约测试禁止网络与默认生产 store')
    monkeypatch.setattr(requests.sessions.Session, 'request', forbidden)
    import model_sources
    monkeypatch.setattr(model_sources, 'get_default_model_source_store', forbidden)


def revision(path):
    return 'sha256:' + hashlib.sha256(path.read_bytes()).hexdigest()


def test_response_tools_explicitly_preserve_optional_parameters():
    original = [EditFileTool().to_dict(), ReadFileTool().to_dict()]
    saved = deepcopy(original)
    converted = client._response_tools(original)
    editor, reader = converted
    assert editor['strict'] is False
    assert reader['strict'] is False
    assert editor['parameters']['required'] == ['path']
    assert not {'old_content', 'new_content', 'edits', 'expected_revision'} & set(editor['parameters']['required'])
    assert editor['parameters']['properties']['edits']['items']['required'] == [
        'start_line', 'end_line', 'new_content',
    ]
    assert original == saved  # 不能改写缓存/注册表持有的 schema。


@pytest.mark.parametrize('strict', [True, False])
def test_explicit_function_strict_setting_is_not_lost(strict):
    tool = {'type': 'function', 'function': {
        'name': 'probe', 'description': 'offline', 'strict': strict,
        'parameters': {'type': 'object', 'properties': {}},
    }}
    assert client._response_tools([tool])[0]['strict'] is strict


def test_no_function_tools_still_returns_none():
    assert client._response_tools(None) is None
    assert client._response_tools([]) is None
    assert client._response_tools([{'type': 'other'}]) is None


class FakeResponse:
    status_code = 200
    headers = {}
    def __init__(self, item):
        self.item = item
    def iter_lines(self):
        yield ('data: ' + json.dumps({
            'type': 'response.completed', 'response': {'output': [self.item]},
        })).encode('utf-8')


def invoke_through_transport(monkeypatch, path, args):
    """捕获真实出站 payload，流解析后经引擎执行；不直接调用编辑实现。"""
    editor = EditFileTool()
    tools = [editor.to_dict(), ReadFileTool().to_dict()]
    schema_before = deepcopy(tools)
    sent = []
    item = {'type': 'function_call', 'id': 'fc-edit', 'call_id': 'call-edit',
            'name': 'edit_file', 'arguments': json.dumps({'path': str(path), **args})}

    @contextmanager
    def open_stream(url, **kwargs):
        payload = kwargs['json']
        sent.append(deepcopy(payload))
        outbound = next(tool for tool in payload['tools'] if tool['name'] == 'edit_file')
        assert outbound['strict'] is False  # 未声明时 Responses 严格归一化会造成互斥字段冲突。
        required = outbound['parameters'].get('required', [])
        assert required == ['path']
        provided = json.loads(item['arguments'])
        assert set(required) <= provided.keys()
        assert provided.keys() <= outbound['parameters']['properties'].keys()
        yield FakeResponse(item)

    monkeypatch.setattr(client, 'model_config', lambda _: {
        'id': 'offline-contract', 'api_model': 'offline-contract', 'source_id': 99,
        'reasoning_revision': 'contract-1', 'reasoning_compatibility_group': '',
        'endpoint': 'https://offline.invalid/v1', 'api_type': 'responses',
        'api_key': '', 'supports_vision': True,
    })
    monkeypatch.setattr(client, '_open_stream', open_stream)
    seq = MessageSeq()
    seq.user('offline tool contract')
    events = list(client._stream_responses_once(seq, tools=tools, model='offline-contract'))
    assert len(sent) == 1 and tools == schema_before
    raw_items = next(event['items'] for event in events if event['type'] == '_response_items')
    assert raw_items == [item]
    assert any(event['type'] == 'tool' and event['name'] == 'edit_file' for event in events)
    call = {'type': 'function', 'id': item['call_id'],
            'function': {'name': item['name'], 'arguments': item['arguments']}}
    seq.assistant('', tool_calls=[call])
    prompt = SimpleNamespace(get_tool_by_name=lambda name: editor if name == 'edit_file' else None)
    result_events = list(engine._execute_one_tool(seq, prompt, call, cwd=str(path.parent)))
    tool_message = seq.to_list(include_tool_results=True)[-1]
    assert tool_message['role'] == 'tool'
    assert tool_message['tool_call_id'] == 'call-edit'
    assert result_events and all(event['tool_call_id'] == 'call-edit' for event in result_events)
    assert all(event['raw_json'] == tool_message['content'] for event in result_events)
    return json.loads(tool_message['content']), result_events, client.api_messages(seq)[-1]['content']


def test_batch_omits_legacy_fields_through_actual_transport_and_engine(monkeypatch, tmp_path):
    path = tmp_path / 'probe.txt'
    path.write_bytes(b'HEADER\nalpha = 1\nkeep\nbeta = 2\nFOOTER\n')
    read = ReadFileTool().execute(str(path))
    rev = revision(path)
    assert rev in read
    result, events, model_text = invoke_through_transport(monkeypatch, path, {
        'expected_revision': rev,
        'edits': [
            {'start_line': 2, 'end_line': 2, 'new_content': 'alpha = 10\nextra'},
            {'start_line': 4, 'end_line': 4, 'new_content': 'beta = 20'},
        ],
    })
    assert result['ok'] is True and all(event['ok'] for event in events)
    assert path.read_bytes() == b'HEADER\nalpha = 10\nextra\nkeep\nbeta = 20\nFOOTER\n'
    assert result['revision'] == revision(path)
    assert result['revision'] in model_text and '"ok"' not in model_text


@pytest.mark.parametrize('extra,new_content,expected', [
    ({}, 'changed', b'changed\nother\nvalue = 1\n'),
    ({'multi_replace': True}, '', b'\nother\n\n'),
    ({'use_regex': True}, r'value = \1\1', b'value = 11\nother\nvalue = 1\n'),
])
def test_legacy_omits_batch_fields_and_remains_compatible(monkeypatch, tmp_path, extra, new_content, expected):
    path = tmp_path / 'probe.txt'
    path.write_bytes(b'value = 1\nother\nvalue = 1\n')
    regex = extra.get('use_regex')
    old = r'value = (1)' if regex else 'value = 1'
    # 非 multi_replace 的用例使用唯一的带换行/邻接锚点，避免歧义。
    if not extra.get('multi_replace'):
        old += r'(?=\nother)' if regex else '\nother'
        if not regex:
            new_content += '\nother'
    result, events, model_text = invoke_through_transport(monkeypatch, path, {
        'old_content': old, 'new_content': new_content, **extra,
    })
    assert result['ok'] is True and all(event['ok'] for event in events)
    assert path.read_bytes() == expected
    assert model_text == format_tool_result('edit_file', result)


def test_stale_revision_and_mixed_modes_still_reject_without_writing(monkeypatch, tmp_path):
    path = tmp_path / 'probe.txt'
    original = b'value = 1\n'
    path.write_bytes(original)
    for args, reason in [
        ({'expected_revision': 'sha256:' + '0' * 64,
          'edits': [{'start_line': 1, 'end_line': 1, 'new_content': 'changed'}]}, '版本不匹配'),
        ({'expected_revision': revision(path), 'old_content': '', 'new_content': '',
          'edits': [{'start_line': 1, 'end_line': 1, 'new_content': 'changed'}]}, '不能与'),
    ]:
        result, events, _ = invoke_through_transport(monkeypatch, path, args)
        assert result['ok'] is False and reason in result['msg']
        assert all(event['ok'] is False for event in events)
        assert path.read_bytes() == original


def test_frontend_and_model_grep_projection_match_exactly():
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node 不可用；需在 JS 测试环境验证跨语言展示一致性')
    rows = [
        {'ok': True, 'matches': []},
        {'ok': True, 'matches': [], 'truncated': True, 'line_truncated': True},
        {'ok': True, 'matches': [
            {'path': '/a.py', 'content': '1 head\n2     line\n3 \n...\n10 tail'},
            {'path': '/b.py', 'content': '1 <script>alert(1)</script>'},
        ], 'count': 4, 'returned': 2, 'truncated': False},
        {'ok': True, 'matches': [
            {'path': '/a.py', 'content': '3-    before\n4:    hit\n5-\n'},
            {'path': '/a.py', 'content': '4-    context\n5:\n6-\ttail\n'},
        ], 'line_truncated': True},
        {'ok': True, 'matches': [], 'warning': {'ok': False, 'rows': []},
         'message': 'notice', 'count_is_lower_bound': False, 'output': '{"ok": false}'},
    ]
    root = Path(__file__).resolve().parents[1]
    js = r"""
const fs = require('node:fs'), vm = require('node:vm');
const context = {window: {}};
vm.createContext(context);
vm.runInContext(fs.readFileSync('server/static/js/wb/tool-output.js', 'utf8'), context);
const rows = JSON.parse(fs.readFileSync(0, 'utf8'));
process.stdout.write(JSON.stringify(rows.map(raw => context.window.NyaWorkbench.toolOutput.sourceView('grep', JSON.stringify(raw)))));
"""
    completed = subprocess.run([node, '-e', js], cwd=root,
        input=json.dumps(rows, ensure_ascii=False), capture_output=True,
        text=True, encoding='utf-8', timeout=15, check=True)
    assert json.loads(completed.stdout) == [format_tool_result('grep', row) for row in rows]
