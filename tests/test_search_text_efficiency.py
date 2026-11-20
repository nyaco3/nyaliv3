"""搜索去重预算和工具模型文本专项回归；假 rg 流，无数据库/网络。"""
from copy import deepcopy
import base64
import io
import json

import pytest

import tool_result_text as text
from tools import search_tools
from tools.search_tools import GrepTool


def event(kind, number=None, source='', path='/a.py'):
    data = {'path': {'text': path}}
    if number is not None:
        data.update(line_number=number, lines={'text': source + '\n'})
    return {'type': kind, 'data': data}


@pytest.fixture
def fake_rg(monkeypatch, tmp_path):
    target = tmp_path / 'target'
    target.mkdir()
    calls = []

    class BoundedStream(io.StringIO):
        def readline(self, size=-1):
            assert 0 < size <= GrepTool.MAX_EVENT_CHARS + 1
            return super().readline(size)

    class Timer:
        def __init__(self, *args):
            pass
        def start(self):
            pass
        def cancel(self):
            pass

    def run(events, *, code=0, stderr='', **kwargs):
        raw = ''.join(json.dumps(item, ensure_ascii=False) + '\n' for item in events)

        class Process:
            def __init__(self, command, **options):
                self.stdout = BoundedStream(raw)
                self.returncode = None
                calls.append(command)
                options['stderr'].write(stderr.encode('utf-8'))
            def poll(self):
                return self.returncode
            def terminate(self):
                self.returncode = -15
            def kill(self):
                self.returncode = -9
            def wait(self, timeout=None):
                if self.returncode is None:
                    self.returncode = code
                return self.returncode

        monkeypatch.setattr(search_tools.subprocess, 'Popen', Process)
        monkeypatch.setattr(search_tools.shutil, 'which', lambda _: '/bin/rg')
        monkeypatch.setattr(search_tools.threading, 'Timer', Timer)
        return GrepTool().execute('needle', str(target), **kwargs)

    run.calls = calls
    run.target = target
    return run


def render(result):
    return text.format_tool_result('grep', result)


def test_overlap_adjacent_windows_keep_indentation_blank_lines_and_one_path(fake_rg):
    result = fake_rg([
        event('begin'), event('context', 1, 'def f():'),
        event('match', 2, '    needle = 1'), event('match', 3, '    needle += 1'),
        event('context', 4, ''), event('context', 5, '\treturn needle'), event('end'),
    ], context_lines=2)
    assert result['count'] == 2 and not result['truncated']
    assert render(result) == '/a.py\n1 def f():\n2     needle = 1\n3     needle += 1\n4 \n5 \treturn needle'
    assert render(result).count('/a.py') == 1


def test_multiple_files_and_disjoint_windows(fake_rg):
    result = fake_rg([
        event('begin'), event('match', 2, 'needle'), event('context', 3, ''),
        event('context', 9, 'before'), event('match', 10, 'needle'),
        event('context', 11, 'after'), event('end'),
        event('begin', path='/b.py'), event('match', 1, '  needle', path='/b.py'),
        event('end', path='/b.py'),
    ], context_lines=1)
    assert render(result) == '/a.py\n2 needle\n3 \n...\n9 before\n10 needle\n11 after\n/b.py\n1   needle'


def test_tight_budget_keeps_hit_instead_of_only_unmatched_prefix(fake_rg):
    result = fake_rg([event('context', 1, 'a' * 110),
                      event('context', 2, 'b' * 110),
                      event('match', 3, 'needle')], context_lines=2, max_total_chars=200)
    assert result['truncated'] and result['count'] == 1
    assert '3 needle' in render(result)
    assert len(text._grep_source(result['matches'])) <= 200


def test_compact_directory_glob_and_edit_results():
    assert text.format_tool_result('list_dir', {'ok': True, 'path': '/repo',
        'result': ['a.py', 'b.py'], 'count': 2}) == '/repo\na.py\nb.py'
    assert text.format_tool_result('glob', {'ok': True, 'matches': ['/a', '/b'],
        'count': 2, 'returned': 2, 'truncated': False}) == '/a\n/b'
    edited = text.format_tool_result('edit_file', {'ok': True, 'msg': '已修改：2 处',
        'matches': 2, 'replaced': 2, 'revision': 'sha256:example'})
    assert edited == '已修改：2 处\nrevision: sha256:example'


def test_adjacent_nonoverlapping_windows_have_no_gap_marker(fake_rg):
    result = fake_rg([event('context', 1, 'before'), event('match', 2, 'needle'),
                      event('context', 3, 'after'), event('context', 4, 'before'),
                      event('match', 5, 'needle'), event('context', 6, 'after')],
                     context_lines=1)
    assert render(result) == '/a.py\n1 before\n2 needle\n3 after\n4 before\n5 needle\n6 after'
    assert '...' not in render(result)


def test_dedup_precedes_budget(fake_rg):
    result = fake_rg([event('context', 1, 'a' * 55), event('match', 2, 'b' * 55),
                      event('match', 3, 'c' * 55), event('end')],
                     context_lines=1, max_total_chars=200)
    assert result['count'] == 2
    assert not result['truncated']
    assert len(render(result)) <= 200
    assert render(result).count('2 ' + 'b' * 55) == 1


def test_budget_counts_headers_numbers_separators_and_exact_boundary(fake_rg):
    events = [event('match', 1, 'a' * 95), event('match', 10, 'b' * 95)]
    exact = '/a.py\n1 ' + 'a' * 95 + '\n...\n10 ' + 'b' * 95
    assert len(exact) > 200
    full = fake_rg(events, max_total_chars=len(exact))
    assert render(full) == exact and not full['truncated']
    limited = fake_rg(events, max_total_chars=len(exact) - 1)
    assert limited['truncated'] and '[结果已截断：' in render(limited)
    source = text._grep_source(limited['matches'])
    assert len(source) <= len(exact) - 1 and '10 ' not in source


def test_budget_counts_each_file_header(fake_rg):
    result = fake_rg([event('match', 1, 'a' * 90), event('end'),
                      event('match', 1, 'b' * 90, path='/' + 'x' * 30)],
                     max_total_chars=200)
    assert result['truncated'] and len(result['matches']) == 1
    assert len(text._grep_source(result['matches'])) <= 200


def test_exact_max_results_is_not_truncated_and_later_hit_is(fake_rg):
    exact = [event('match', 2, 'needle'), event('context', 3, 'tail'), event('end'),
             event('begin', path='/empty'), event('end', path='/empty')]
    result = fake_rg(exact, max_results=1, context_lines=1)
    assert not result['truncated'] and '3 tail' in render(result)
    later = fake_rg(exact + [event('match', 8, 'needle', path='/other')],
                    max_results=1, context_lines=1)
    assert later['truncated'] and '/other' not in render(later)


def test_extra_hit_inside_tail_does_not_extend_context(fake_rg):
    result = fake_rg([event('match', 2, 'needle'), event('match', 3, 'needle again'),
                      event('context', 4, 'tail'), event('context', 5, 'not selected')],
                     max_results=1, context_lines=2)
    assert result['truncated'] and result['count'] == 1
    assert '3 needle again' in render(result) and '4 tail' in render(result)
    assert 'not selected' not in render(result)


def test_line_clipping_visible_and_warning_retained(fake_rg):
    result = fake_rg([event('context', 1, ' ' * 60), event('match', 2, 'x' * 60)],
                     context_lines=1, max_line_chars=50, stderr='permission denied')
    got = render(result)
    assert result['line_truncated'] and '[部分长行已截断：' in got
    assert '1 ' + ' ' * 50 + '…[截断]' in got
    assert '2 ' + 'x' * 50 + '…[截断]' in got
    assert 'permission denied' in got


def test_no_match_and_errors(fake_rg, monkeypatch):
    assert render(fake_rg([], code=1)) == '无匹配。'
    failed = fake_rg([], code=2, stderr='regex parse error')
    assert failed['ok'] is False
    assert '失败' in render(failed) and 'regex parse error' in render(failed)
    assert 'exit_code: 2' in render(failed)
    monkeypatch.setattr(search_tools.shutil, 'which', lambda _: None)
    missing = GrepTool().execute('x', str(fake_rg.target))
    assert not missing['ok'] and '未找到 ripgrep' in render(missing)
    absent = GrepTool().execute('x', str(fake_rg.target / 'missing'))
    assert not absent['ok'] and '路径不存在' in render(absent)


def test_large_stderr_has_explicit_clipping_marker(fake_rg):
    result = fake_rg([event('match', 1, 'needle')], stderr='warning ' * 1000)
    assert 'stderr 已截断' in result['warning']
    assert len(result['warning']) < 1100
    error = fake_rg([], code=2, stderr='error ' * 1000)
    assert not error['ok'] and 'stderr 已截断' in error['msg']


def test_rg_start_failure_is_explicit(fake_rg, monkeypatch):
    fake_rg([])

    def fail(*args, **kwargs):
        raise OSError('launch denied')

    monkeypatch.setattr(search_tools.subprocess, 'Popen', fail)
    result = GrepTool().execute('x', str(fake_rg.target))
    assert not result['ok']
    assert '无法启动 ripgrep' in render(result) and 'launch denied' in render(result)


def test_rg_command_keeps_ignore_encoding_and_option_separator(fake_rg):
    fake_rg([], context_lines=999999, encoding='gbk')
    command = fake_rg.calls[-1]
    assert command == ['/bin/rg', '--json', '--color', 'never', '--encoding', 'gbk',
                       '--context', '100', '--', 'needle', str(fake_rg.target)]
    assert '--no-ignore' not in command and '--hidden' not in command


@pytest.mark.parametrize('value', [None, 'invalid', float('inf'), float('nan'), {}, 10 ** 100])
def test_numeric_parameters_are_bounded_and_do_not_raise(fake_rg, value):
    result = fake_rg([], max_results=value, context_lines=value,
                     max_line_chars=value, max_total_chars=value)
    assert result['ok']
    assert GrepTool._bounded_int(value, 50, 1, 1000) <= 1000


def test_event_scan_and_event_size_limits_are_visible(fake_rg, monkeypatch):
    monkeypatch.setattr(GrepTool, 'SCAN_EVENT_LIMIT', 2)
    result = fake_rg([event('begin'), event('context', 1), event('match', 2)])
    assert result['truncated'] and '安全上限' in result['warning']
    monkeypatch.setattr(GrepTool, 'MAX_EVENT_CHARS', 100)
    result = fake_rg([event('match', 1, 'x' * 1000)])
    assert result['truncated'] and len(render(result)) < 200
    assert '无匹配' not in render(result)


def test_base64_rg_values_and_crlf_preserve_original_whitespace(fake_rg):
    hit = event('match', 1)
    hit['data']['lines'] = {'bytes': base64.b64encode(b'  needle\t\r\n').decode()}
    assert render(fake_rg([hit])) == '/a.py\n1   needle\t'


def test_old_history_windows_merge_without_mutating_source():
    data = {'ok': True, 'matches': [
        {'path': '/a', 'content': '2-before\n3:  needle\n4-\n5-tail'},
        {'path': '/a', 'content': '3-  needle\n4:\n5-tail\n6-next'},
        {'path': '/a', 'content': '10:other'},
        {'path': '/b', 'content': '1:  last'},
    ], 'count': 4, 'truncated': False, 'line_truncated': False}
    before = deepcopy(data)
    assert render(data) == '/a\n2 before\n3   needle\n4 \n5 tail\n6 next\n...\n10 other\n/b\n1   last'
    assert data == before
    assert render(json.loads(json.dumps(data))) == render(data)


def test_known_nested_wrapper_is_plain_text_but_user_ok_is_not_deleted():
    data = {'ok': True, 'result': [{'path': '/file', 'size': 9}],
            'data': {'ok': True, 'permission_note': 'user data'},
            'task_id': 'task-1', 'offset': 128, 'exit_code': 7, 'saved_to': '/full',
            'truncated': False}
    before = deepcopy(data)
    got = text.format_tool_result('shell_get_output', data)
    for token in ('path: /file', 'size: 9', 'data:\n  ok: true', 'user data',
                  'task_id: task-1', 'offset: 128', 'exit_code: 7', 'saved_to: /full'):
        assert token in got
    assert 'truncated: false' not in got and '"path"' not in got
    assert data == before


def test_nested_objects_keep_list_and_parent_boundaries_without_json():
    got = text.format_tool_result('browser_inspect', {'ok': True, 'elements': [
        {'selector': '#a', 'attributes': {'role': 'button'}},
        {'selector': '#b', 'attributes': {'role': 'link'}},
    ]})
    assert got == ('elements:\n'
                   '  - selector: #a\n'
                   '    attributes:\n'
                   '      role: button\n'
                   '  - selector: #b\n'
                   '    attributes:\n'
                   '      role: link')


def test_json_documents_unknown_tools_and_statusless_json_are_opaque():
    raw = '{"ok":true,"data":{"ok":false},"body":"原文"}\n'
    for name in text._TEXT_TOOLS | {'unknown_tool'}:
        assert text.format_tool_result(name, raw) == raw
    statusless = '{ "body": {"ok": true}, "answer": 3 }\n'
    assert text.format_tool_result('http_request', statusless) == statusless
    for field in text._RAW_FIELDS:
        got = text.format_tool_result('http_request', {'ok': True, field: raw})
        assert got == field + ':\n' + raw
    error_json = '{"ok":false,"msg":"path not found"}\n'
    assert text.format_tool_result('read_file', error_json) == error_json


def test_failures_permission_and_nested_business_fields_are_retained():
    result = {'ok': False, 'msg': 'failure', 'permission_note': 'denied',
              'exit_code': -1, 'task_id': 'task-2', 'output': '{"ok": true}\n',
              'data': {'ok': False, 'truncated': False}, 'saved_path': '/log'}
    got = text.format_tool_result('shell_exec', result)
    for token in ('失败', 'failure', 'denied', 'exit_code: -1', 'task-2',
                  '{"ok": true}\n', 'data:\n  ok: false\n  truncated: false', '/log'):
        assert token in got


def test_model_message_conversion_is_nonmutating_and_history_only():
    messages = [{'role': 'assistant', 'tool_calls': [
        {'id': 'g', 'function': {'name': 'grep'}}]},
        {'role': 'tool', 'tool_call_id': 'g',
         'content': json.dumps({'ok': True, 'matches': [{'path': '/f', 'content': '1:x'}]}),
         'tool_results': [{'raw_json': '{"ok":true}'}], 'image_inputs': [{'path': '/image'}]},
        {'role': 'tool', 'tool_call_id': 'missing', 'content': '{"ok":true}'}]
    before = deepcopy(messages)
    converted = text.model_tool_messages(messages)
    assert converted[1]['content'] == '/f\n1 x'
    assert converted[1]['tool_results'] == before[1]['tool_results']
    assert converted[2] == before[2]
    converted[1]['image_inputs'][0]['path'] = 'changed'
    assert messages == before
