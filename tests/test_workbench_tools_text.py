"""工具文本视图与文件读取的离线回归；仅 tmp_path，不创建默认数据库。"""
from copy import deepcopy
import ast
import io
import json
from pathlib import Path
import re

import pytest

import tool_result_text as text
from tools.read_tools import ReadFileTool


@pytest.mark.parametrize('name', sorted(text._DICT_TOOLS | text._TEXT_TOOLS))
def test_all_known_wrappers(name):
    source = {'ok': True, 'path': 'D:/原样/文件', 'output': '第一行\n第二行\n',
              'offset': 123, 'exit_code': 9, 'truncated': True,
              'data': {'ok': True, 'permission_note': '用户数据不能删除'}}
    before = deepcopy(source)
    rendered = text.format_tool_result(name, source)
    assert source == before
    assert not rendered.startswith('{')
    for token in ('D:/原样/文件', '第一行\n第二行\n', 'offset: 123', 'exit_code: 9',
                  'truncated: true', '用户数据不能删除', 'ok: true'):
        assert token in rendered


def test_all_builtin_static_tool_names_are_classified():
    names = set()
    for path in (Path(__file__).resolve().parents[1] / 'tools').glob('*.py'):
        if path.name.startswith('test_'):
            continue
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == 'name':
                for statement in node.body:
                    if isinstance(statement, ast.Return) and isinstance(statement.value, ast.Constant) and isinstance(statement.value.value, str):
                        names.add(statement.value.value)
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == '_tool_name' for t in node.targets):
                if isinstance(node.value, ast.Constant) and node.value.value:
                    names.add(node.value.value)
    assert names <= text._DICT_TOOLS | text._TEXT_TOOLS


def test_payload_text_and_unknown_json_are_not_reinterpreted():
    raw = '{"ok":true,"permission_note":"原文","body":"用户文档"}\n'
    for name in text._TEXT_TOOLS | {'custom_plugin'}:
        assert text.format_tool_result(name, raw) == raw
    assert text.format_tool_result('http_request', {'body': raw}) == json.dumps({'body': raw}, ensure_ascii=False, indent=2)
    assert text.format_tool_result('custom_plugin', raw) == raw


def test_command_http_error_permission_and_redirect_keep_semantics():
    raw_body = '{"ok":true,"permission_note":"响应原文"}\n'
    note = '⚠ 权限模式「完全放行」：已自动允许本次操作（未经人工确认）'
    payload = {'ok': True, 'permission_note': note, 'output': raw_body,
               'exit_code': 42, 'offset': 19, 'status': 'done'}
    rendered = text.format_tool_result('shell_get_output', json.dumps(payload))
    assert 'exit_code: 42' in rendered and raw_body in rendered and note in rendered
    rendered = text.format_tool_result('shell_exec', json.dumps(payload))
    assert note not in rendered and raw_body in rendered
    note = '🛡 审批模型（review-secret）已批准：review-reason'
    error = {'ok': False, 'permission_note': note, 'redirected': True,
             'msg': '无法读取', 'saved_path': '/完整/日志', 'hint': 'start_col=200',
             'preview': raw_body, 'preview_tail': f'错误尾部\n=== permission_note ===\n{note}\n',
             'exit_code': -1}
    rendered = text.format_tool_result('shell_exec', error)
    for token in ('失败', '无法读取', '/完整/日志', 'start_col=200', raw_body, '错误尾部\n', 'exit_code: -1'):
        assert token in rendered
    assert note not in rendered and '=== permission_note ===' not in rendered
    http = text.format_tool_result('http_request', {'ok': False, 'status_code': 503,
                    'headers': {'ok': 'server-header'}, 'body': raw_body, 'saved_to': '/response'})
    assert '503' in http and 'server-header' in http and raw_body in http and '/response' in http


@pytest.mark.parametrize('name,key,msg,extra', [
    ('shell_exec', 'msg', '用户拒绝了该命令，未执行', {'output': ''}),
    ('shell_kill', 'msg', '用户拒绝终止任务，未执行', {}),
    ('shell_send_input', 'msg', '用户拒绝发送输入，未执行', {}),
    ('http_request', 'msg', '用户拒绝了该请求，未发送', {'url': 'https://offline.invalid'}),
    ('delete_file', 'msg', '用户拒绝了删除操作，未执行', {}),
    ('browser_open', 'message', '用户未允许本次浏览器操作，未执行', {'error': 'user_denied'}),
    ('browser_action', 'message', '用户未允许本次浏览器操作，未执行', {'error': 'user_denied'}),
    ('fold_context', 'message', '用户拒绝了折叠上下文，历史保持不变', {'denied': True}),
])
def test_denial_keeps_fact_and_neutral_next_step(name, key, msg, extra):
    raw = {'ok': False, key: msg, **extra}
    got = text.format_tool_result(name, raw)
    assert '操作被拒绝，未执行' in got and '不要原样重试' in got
    assert '用户' not in got and 'user_denied' not in got
    assert raw[key] == msg
    if name == 'fold_context':
        assert '历史保持不变' in got and 'denied: true' in got
    elif name in ('browser_open', 'browser_action'):
        assert 'error: operation_denied' in got
    elif name == 'http_request':
        assert extra['url'] in got


def test_approval_shaped_business_data_remains_intact():
    got = text.format_tool_result('http_request', {
        'ok': True, 'permission_note': '有效业务字段', 'mode': 'auto',
        'approval_model': '用户字段', 'body': '用户拒绝了该请求，未发送',
    })
    assert all(token in got for token in ('有效业务字段', 'mode: auto', 'approval_model: 用户字段',
                                         '用户拒绝了该请求，未发送'))


def test_policy_failure_keeps_result_without_authorization_source():
    for name in ('custom', 'read_file', 'shell_exec'):
        disabled = {'ok': False, 'code': 'tool_disabled', 'error': f'工具 {name} 已被用户在本会话中禁用，本次未执行。'}
        got = text.format_tool_result(name, json.dumps(disabled, ensure_ascii=False))
        assert 'tool_disabled' in got and '本次未执行' in got and '已被用户' not in got
    got = text.format_tool_result('fold_context', {'ok': False, 'error': '折叠上下文需要用户批准，仅 Web 对话可用'})
    assert '历史保持不变' in got and '用户批准' not in got


def test_legacy_approval_history_replay_in_both_model_protocols():
    import client
    from message import MessageSeq

    seq = MessageSeq()
    seq.assistant('', tool_calls=[{'id': 'a', 'function': {'name': 'shell_exec'}},
                                 {'id': 'b', 'function': {'name': 'shell_exec'}}])
    note = '🛡 审批模型（review-secret）已批准：review-reason\n第二行'
    seq.tool(f'【{note}】\n恢复执行工具 shell_exec 发生异常：disk-error', 'a',
             tool_results=[{'content': note, 'ok': True}])
    seq.tool(json.dumps({'ok': False, 'msg': '用户拒绝了该命令，未执行',
                         'permission_note': note, 'output': 'actual-output'}, ensure_ascii=False), 'b')
    seq.append('subagent', json.dumps({'events': [{'type': 'tool_result', 'content': note}]}))
    saved = deepcopy(seq.to_list(include_tool_results=True))
    for view in (client.api_messages(seq), client._responses_input(seq)):
        encoded = json.dumps(view, ensure_ascii=False)
        for token in ('review-secret', 'review-reason', '审批模型', '用户拒绝', 'permission_note', 'tool_results'):
            assert token not in encoded
        for token in ('disk-error', 'actual-output', '操作被拒绝', '不要原样重试'):
            assert token in encoded
    assert seq.to_list(include_tool_results=True) == saved


def test_search_and_markdown_contents_not_escaped_or_stripped():
    raw = '9:ok=true\n10-permission_note=用户数据\n'
    got = text.format_tool_result('grep', {'ok': True, 'matches': [{'path': '/f', 'content': raw}], 'truncated': True})
    assert '/f\n9 ok=true\n10 permission_note=用户数据' in got
    got = text.format_tool_result('convert_to_markdown', {'ok': True, 'markdown': raw,
        'path': '/f.pdf', 'end_char': 88, 'total_chars': 120, 'truncated': True})
    assert raw in got and 'end_char: 88' in got and '/f.pdf' in got


def test_model_messages_map_ids_nonmutating_and_preserve_metadata():
    messages = [{'role': 'assistant', 'tool_calls': [
        {'id': 'a', 'function': {'name': 'shell_exec'}},
        {'id': 'b', 'function': {'name': 'read_file'}}]},
        {'role': 'tool', 'tool_call_id': 'a', 'content': '{"ok":true,"output":"A\\nB","exit_code":7}',
         'image_inputs': [{'path': 'image'}], 'tool_results': [{'raw_json': '{"ok":true}'}]},
        {'role': 'tool', 'tool_call_id': 'b', 'content': '{"ok":true}'},
        {'role': 'tool', 'tool_call_id': 'missing', 'content': '{"ok":true}'},
        {'role': 'user', 'content': '{"ok":true}'}]
    saved = deepcopy(messages)
    model = text.model_tool_messages(messages)
    assert messages == saved and model is not messages
    assert 'A\nB' in model[1]['content'] and 'exit_code: 7' in model[1]['content']
    assert model[1]['tool_results'] == saved[1]['tool_results']
    assert model[2:] == saved[2:]
    model[1]['image_inputs'][0]['path'] = 'changed'
    assert messages == saved


@pytest.mark.parametrize('ending', ['', '\n'])
def test_read_not_eof_has_total_and_next_line(tmp_path, ending):
    path = tmp_path / 'a.txt'
    path.write_text('one\ntwo\nthree' + ending, encoding='utf-8')
    result = ReadFileTool().execute(str(path), line_numbers=False, start_line=1, end_line=1)
    assert result.startswith('one\n')
    assert '文件共 3 行' in result and 'start_line=2' in result
    assert ReadFileTool().execute(str(path), line_numbers=False, start_line=3) == 'three' + ending


@pytest.mark.parametrize('length', [200, 201, 400, 401, 65537])
@pytest.mark.parametrize('ending', ['', '\n后续\n'])
def test_long_line_resume_no_loss(tmp_path, length, ending):
    raw = ''.join(chr(0x4e00 + n % 500) for n in range(length))
    path = tmp_path / 'long.json'
    path.write_text(raw + ending, encoding='utf-8')
    tool = ReadFileTool()
    col = 0
    rebuilt = ''
    while True:
        page = tool.execute(str(path), start_line=1, end_line=1, max_chars=200, start_col=col, line_numbers=False)
        assert isinstance(page, str)
        marker = page.find('[已截断：')
        if marker < 0:
            rebuilt += page.split('[尚未到文件末尾：')[0].rstrip('\n')
            break
        body = page[:marker]
        # 工具仅在原文没有换行时，在提示前补一个换行。
        if body.endswith('\n') and not raw[col:col + 200].endswith('\n'):
            body = body[:-1]
        rebuilt += body
        assert f'文件共 {2 if ending else 1} 行' in page
        match = re.search(r'start_col=(\d+)', page)
        assert match and int(match[1]) == col + len(body)
        col = int(match[1])
    assert rebuilt == raw


def test_read_budget_at_line_boundary_and_no_full_file_read(monkeypatch):
    class Bounded(io.StringIO):
        def read(self, size=-1):
            assert size >= 0, '禁止整文件 read'
            return super().read(size)
        def readline(self, size=-1):
            assert 0 < size <= 65536, '禁止无界 readline'
            return super().readline(size)
        def readlines(self, *args):
            raise AssertionError('禁止整文件 readlines')
    monkeypatch.setattr('builtins.open', lambda *a, **k: Bounded('x' * 199 + '\ny\nz'))
    result = ReadFileTool().execute('/virtual', max_chars=200, line_numbers=False)
    assert '文件共 3 行' in result and 'start_line=2' in result


def test_read_empty_and_out_of_range(tmp_path):
    path = tmp_path / 'empty'
    path.write_text('', encoding='utf-8')
    assert ReadFileTool().execute(str(path)).startswith('读取失败：')
    path.write_text('abc\ndef', encoding='utf-8')
    assert ReadFileTool().execute(str(path), line_numbers=False, start_line=9).startswith('读取失败：')
    assert ReadFileTool().execute(str(path), line_numbers=False, start_col=9).startswith('读取失败：')
