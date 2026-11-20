"""浏览器工具协议测试：仅 mock runtime/input，不安装或启动真实浏览器。

依赖主代理提供 tools.browser_runtime 的两个约定入口；URL 策略与浏览器行为
由 runtime 自身测试覆盖，这里只验证归一化调用、授权、参数及作用域边界。
"""
from __future__ import annotations

import gc
import uuid
import weakref
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tools import browser_tools as browser


TOOL_CLASSES = (
    browser.BrowserOpenTool, browser.BrowserInspectTool, browser.BrowserActionTool,
    browser.BrowserScreenshotTool, browser.BrowserCloseTool,
)
CONFIRMED_CLASSES = (browser.BrowserOpenTool, browser.BrowserActionTool)
ACTION_CASES = (
    ('click', {'selector': '#submit'}),
    ('fill', {'selector': '#name', 'value': ''}),
    ('press', {'selector': '#name', 'value': 'Enter'}),
    ('select', {'selector': '#color', 'value': 'blue'}),
    ('check', {'selector': '#enabled', 'checked': False}),
    ('scroll', {'x': 0}),
    ('scroll', {'y': -5000}),
    ('scroll', {'x': 5000, 'y': -5000}),
    ('resize', {'width': 320, 'height': 240}),
    ('resize', {'width': 2560, 'height': 2160}),
    ('wait', {'selector': '#ready'}),
)


class _MessageSeq:
    def __init__(self):
        self.add_image_input = Mock()
        self.add_image_output = Mock()


class _UnhashableSeq:
    __hash__ = None


@pytest.fixture
def backend(monkeypatch):
    runtime = Mock()
    runtime.invoke.return_value = {'ok': True}
    factory = Mock(return_value=runtime)
    normalize = Mock(side_effect=lambda url: url)
    terminal_input = Mock(side_effect=AssertionError('不应在普通/Web 工具入口询问 CLI'))
    monkeypatch.setattr(browser, 'get_browser_runtime', factory)
    monkeypatch.setattr(browser, 'normalize_browser_url', normalize)
    monkeypatch.setattr(browser, '_CLI_SCOPES', weakref.WeakKeyDictionary())
    monkeypatch.setattr('builtins.input', terminal_input)
    return SimpleNamespace(
        runtime=runtime, factory=factory, normalize=normalize, input=terminal_input,
    )


def _public_args(tool):
    if isinstance(tool, browser.BrowserOpenTool):
        return {'url': 'http://127.0.0.1:3000', 'question': '允许打开本地测试页面吗？'}
    if isinstance(tool, browser.BrowserActionTool):
        return {'action': 'click', 'selector': '#save', 'question': '允许点击保存吗？'}
    return {}


def _call(tool, arguments=None, *, context=None, consumer=None):
    kwargs = _public_args(tool) if arguments is None else dict(arguments)
    kwargs.update({'__conversation_id__': 'test'} if context is None else context)
    if consumer is not None:
        kwargs['result_consumer'] = consumer
    if tool.confirm_interactive:
        return tool.resume_execute('允许', **kwargs)
    return tool.execute(**kwargs)


def _assert_invalid(result, backend):
    assert result['ok'] is False
    assert result['error'] == 'invalid_parameters'
    assert result['message']
    backend.factory.assert_not_called()
    backend.runtime.invoke.assert_not_called()
    backend.input.assert_not_called()
    assert len(browser._CLI_SCOPES) == 0


def test_exports_flags_and_strict_object_schemas():
    assert isinstance(browser.BROWSER_TOOLS, tuple)
    assert tuple(type(tool) for tool in browser.BROWSER_TOOLS) == TOOL_CLASSES
    assert [tool.name for tool in browser.BROWSER_TOOLS] == [
        'browser_open', 'browser_inspect', 'browser_action',
        'browser_screenshot', 'browser_close',
    ]
    for tool in browser.BROWSER_TOOLS:
        assert tool.main_scope_only is True
        assert tool.parallel_safe is False
        assert tool.read_only is False
        confirmed = isinstance(tool, CONFIRMED_CLASSES)
        assert tool.web_interactive is confirmed
        assert tool.confirm_interactive is confirmed
        assert tool.interactive is False
        schema = tool.to_dict()['function']['parameters']
        assert schema['type'] == 'object'
        assert schema['additionalProperties'] is False
        assert set(schema.get('required', [])) == set(tool.required_parameters)
        assert not any(key.startswith('__') for key in schema['properties'])
    assert browser.BrowserOpenTool.required_parameters == ('url', 'question')
    assert browser.BrowserActionTool.required_parameters == ('action', 'question')
    assert browser.BrowserInspectTool.required_parameters == ()
    assert browser.BrowserScreenshotTool.required_parameters == ()
    assert browser.BrowserCloseTool().parameters == {}


def test_schema_defaults_bounds_and_lengths():
    opening = browser.BrowserOpenTool().parameters
    for key, expected in {
        'width': (320, 2560, 1280), 'height': (240, 2160, 720),
        'timeout_ms': (1000, 30000, 10000),
    }.items():
        prop = opening[key]
        assert prop['type'] == 'integer'
        assert (prop['minimum'], prop['maximum'], prop['default']) == expected
    inspect = browser.BrowserInspectTool().parameters['limit']
    assert (inspect['minimum'], inspect['maximum'], inspect['default']) == (1, 100, 40)
    action = browser.BrowserActionTool().parameters
    assert action['selector']['maxLength'] == 1000
    assert action['value']['maxLength'] == 4000
    assert action['checked']['type'] == 'boolean'
    assert set(action['action']['enum']) == {
        'click', 'fill', 'press', 'select', 'check', 'scroll', 'resize', 'wait',
    }
    assert 'default' not in action['width']
    assert 'default' not in action['height']
    for axis in ('x', 'y'):
        assert (action[axis]['minimum'], action[axis]['maximum']) == (-5000, 5000)
    assert browser.BrowserScreenshotTool().parameters['full_page']['default'] is False


def test_system_guide_documents_workflow_and_security_boundaries():
    guide = browser.BROWSER_SYSTEM_GUIDE
    for fragment in (
        'shell_exec', 'browser_open', 'browser_inspect', 'browser_action',
        'browser_screenshot', 'read_image', 'browser_close', 'localhost',
        '安全沙箱', '无头 Chromium', '不可信', '授权控件', '自动重试', '上传', '下载',
    ):
        assert fragment in guide
    # 机制细节单一落在各工具 description，指引只保留流程与安全边界
    all_desc = ' '.join(t.description for t in browser.BROWSER_TOOLS)
    for duplicated in ('redirect_chain', 'final_url',
                       'click/fill/press/select/check/scroll/resize/wait'):
        assert duplicated not in guide
        assert duplicated in all_desc


@pytest.mark.parametrize('tool_class', CONFIRMED_CLASSES)
def test_web_allow_invokes_once_without_question_or_hidden_fields(tool_class, backend):
    tool = tool_class()
    seq = _MessageSeq()
    consumer = Mock()
    result = _call(tool, context={
        '__conversation_id__': 'conversation-a', '__message_seq__': seq,
        '__model__': 'test-model', '__state_store__': object(), '__cwd__': 'test-cwd',
    }, consumer=consumer)
    assert result is backend.runtime.invoke.return_value
    scope, operation, params = backend.runtime.invoke.call_args.args
    assert scope == 'web:conversation-a'
    assert operation == ('open' if isinstance(tool, browser.BrowserOpenTool) else 'action')
    assert 'question' not in params
    assert not any(key.startswith('__') for key in params)
    assert params['timeout_ms'] == 10000
    backend.runtime.invoke.assert_called_once()
    backend.factory.assert_called_once_with()
    backend.input.assert_not_called()
    consumer.assert_called_once_with(f'{tool.display_name}完成', True)
    assert len(browser._CLI_SCOPES) == 0


@pytest.mark.parametrize('tool_class', CONFIRMED_CLASSES)
@pytest.mark.parametrize('answer', ['拒绝', '', None, 'y', 'yes', '执行', ' 允许', '允许 ', True])
def test_web_denial_has_zero_runtime_scope_or_normalizer_effects(tool_class, answer, backend):
    tool = tool_class()
    consumer = Mock()
    result = tool.resume_execute(
        answer, **_public_args(tool), __message_seq__=_MessageSeq(),
        result_consumer=consumer,
    )
    assert result['ok'] is False and result['error'] == 'user_denied'
    backend.factory.assert_not_called()
    backend.runtime.invoke.assert_not_called()
    backend.normalize.assert_not_called()
    backend.input.assert_not_called()
    assert len(browser._CLI_SCOPES) == 0
    consumer.assert_called_once_with(f'{tool.display_name}未完成', False)


@pytest.mark.parametrize('tool_class', CONFIRMED_CLASSES)
def test_web_denial_does_not_even_validate_arguments(tool_class, backend):
    result = tool_class().resume_execute('拒绝', unknown='ignored-on-denial')
    assert result['error'] == 'user_denied'
    backend.factory.assert_not_called()
    backend.normalize.assert_not_called()


@pytest.mark.parametrize('tool_class', CONFIRMED_CLASSES)
@pytest.mark.parametrize('answer', ['允许', 'y', 'YES', ' y '])
def test_cli_allows_only_after_input(tool_class, answer, backend, capsys):
    backend.input.side_effect = None
    backend.input.return_value = answer
    tool = tool_class()
    args = _public_args(tool)
    result = tool.execute(**args, __message_seq__=_MessageSeq())
    assert result['ok'] is True
    backend.input.assert_called_once()
    backend.runtime.invoke.assert_called_once()
    scope = backend.runtime.invoke.call_args.args[0]
    assert scope.startswith('cli:')
    assert uuid.UUID(hex=scope[4:]).hex == scope[4:]
    output = capsys.readouterr().out
    assert args['question'] in output
    assert '实际操作' in output
    assert 'question' not in backend.runtime.invoke.call_args.args[2]


@pytest.mark.parametrize('tool_class', CONFIRMED_CLASSES)
@pytest.mark.parametrize('answer', ['拒绝', 'n', '', 'maybe', None])
def test_cli_denial_does_not_create_runtime_or_cli_scope(tool_class, answer, backend):
    backend.input.side_effect = None
    backend.input.return_value = answer
    tool = tool_class()
    result = tool.execute(**_public_args(tool), __message_seq__=_MessageSeq())
    assert result['error'] == 'user_denied'
    backend.input.assert_called_once()
    backend.factory.assert_not_called()
    assert len(browser._CLI_SCOPES) == 0


@pytest.mark.parametrize('tool_class', CONFIRMED_CLASSES)
@pytest.mark.parametrize('interrupt', [EOFError, KeyboardInterrupt])
def test_cli_interrupted_confirmation_is_a_denial(tool_class, interrupt, backend):
    backend.input.side_effect = interrupt()
    tool = tool_class()
    result = tool.execute(**_public_args(tool), __message_seq__=_MessageSeq())
    assert result['error'] == 'user_denied'
    backend.factory.assert_not_called()
    assert len(browser._CLI_SCOPES) == 0


@pytest.mark.parametrize('tool_class', CONFIRMED_CLASSES)
def test_cli_validates_before_prompting(tool_class, backend):
    tool = tool_class()
    args = _public_args(tool)
    args['timeout_ms'] = True
    _assert_invalid(tool.execute(**args, __message_seq__=_MessageSeq()), backend)


@pytest.mark.parametrize('tool_class,key', [
    (browser.BrowserOpenTool, 'url'), (browser.BrowserOpenTool, 'question'),
    (browser.BrowserActionTool, 'action'), (browser.BrowserActionTool, 'question'),
])
def test_required_public_parameters_are_enforced_server_side(tool_class, key, backend):
    tool = tool_class()
    args = _public_args(tool)
    del args[key]
    _assert_invalid(_call(tool, args), backend)


@pytest.mark.parametrize('key,value', [
    ('url', None), ('url', 1), ('url', ''), ('url', '  '),
    ('question', None), ('question', 1), ('question', ''), ('question', '\n '),
    ('width', 319), ('width', 2561), ('width', True), ('width', 1280.0),
    ('width', '1280'), ('width', None),
    ('height', 239), ('height', 2161), ('height', False),
    ('timeout_ms', 999), ('timeout_ms', 30001), ('timeout_ms', True),
    ('timeout_ms', 10000.0), ('timeout_ms', '10000'), ('timeout_ms', None),
])
def test_open_rejects_bad_types_empty_strings_and_out_of_bounds(key, value, backend):
    tool = browser.BrowserOpenTool()
    args = _public_args(tool)
    args[key] = value
    _assert_invalid(_call(tool, args), backend)


@pytest.mark.parametrize('width,height,timeout_ms', [(320, 240, 1000), (2560, 2160, 30000)])
def test_open_accepts_inclusive_bounds(width, height, timeout_ms, backend):
    tool = browser.BrowserOpenTool()
    args = {**_public_args(tool), 'width': width, 'height': height, 'timeout_ms': timeout_ms}
    assert _call(tool, args)['ok'] is True
    assert backend.runtime.invoke.call_args.args[2] == {
        'url': args['url'], 'width': width, 'height': height, 'timeout_ms': timeout_ms,
    }


def test_open_uses_normalized_url_and_default_viewport(backend):
    backend.normalize.side_effect = None
    backend.normalize.return_value = 'http://localhost:3000/'
    tool = browser.BrowserOpenTool()
    result = _call(tool)
    assert result['ok'] is True
    backend.normalize.assert_called_once_with('http://127.0.0.1:3000')
    backend.runtime.invoke.assert_called_once_with('web:test', 'open', {
        'url': 'http://localhost:3000/', 'width': 1280, 'height': 720, 'timeout_ms': 10000,
    })


@pytest.mark.parametrize('cli', [False, True])
def test_open_returns_normalizer_valueerror_without_runtime_or_prompt(cli, backend):
    backend.normalize.side_effect = ValueError('仅允许本地回环 HTTP(S) URL')
    tool = browser.BrowserOpenTool()
    args = {**_public_args(tool), 'url': 'https://example.invalid/'}
    if cli:
        result = tool.execute(**args, __message_seq__=_MessageSeq())
    else:
        result = _call(tool, args)
    _assert_invalid(result, backend)
    assert '本地回环' in result['message']


@pytest.mark.parametrize('tool_class', TOOL_CLASSES)
@pytest.mark.parametrize('unknown', ['unexpected', 'cwd', '__scope__', '__runtime__', '__page__'])
def test_only_declared_public_and_exact_hidden_parameters_are_accepted(tool_class, unknown, backend):
    tool = tool_class()
    args = {**_public_args(tool), unknown: 'must-not-reach-runtime'}
    _assert_invalid(_call(tool, args), backend)


@pytest.mark.parametrize('limit', [0, 101, True, 40.0, '40', None])
def test_inspect_limit_validation(limit, backend):
    _assert_invalid(_call(browser.BrowserInspectTool(), {'limit': limit}), backend)


@pytest.mark.parametrize('limit', [1, 100])
def test_inspect_accepts_inclusive_limit_bounds(limit, backend):
    assert _call(browser.BrowserInspectTool(), {'limit': limit})['ok'] is True
    backend.runtime.invoke.assert_called_once_with('web:test', 'inspect', {'limit': limit})


@pytest.mark.parametrize('full_page', [0, 1, 'false', None, []])
def test_screenshot_requires_real_boolean(full_page, backend):
    _assert_invalid(_call(browser.BrowserScreenshotTool(), {'full_page': full_page}), backend)


@pytest.mark.parametrize('action,fields', ACTION_CASES)
def test_all_supported_actions_accept_their_own_parameters(action, fields, backend):
    args = {'action': action, 'question': '允许执行本地验收动作吗？', **fields}
    assert _call(browser.BrowserActionTool(), args)['ok'] is True
    backend.runtime.invoke.assert_called_once_with('web:test', 'action', {
        'action': action, **fields, 'timeout_ms': 10000,
    })


@pytest.mark.parametrize('action,fields', ACTION_CASES)
def test_action_specific_required_parameters(action, fields, backend):
    # scroll 任一轴即可：删除所有已提供轴。其他动作逐个删除必填字段。
    if action == 'scroll':
        _assert_invalid(_call(browser.BrowserActionTool(), {
            'action': action, 'question': '确认测试',
        }), backend)
        return
    for field in fields:
        partial = {key: value for key, value in fields.items() if key != field}
        _assert_invalid(_call(browser.BrowserActionTool(), {
            'action': action, 'question': '确认测试', **partial,
        }), backend)


@pytest.mark.parametrize('action,fields,extra', [
    ('click', {'selector': '#a'}, {'value': 'unexpected'}),
    ('fill', {'selector': '#a', 'value': 'x'}, {'checked': True}),
    ('press', {'selector': '#a', 'value': 'Enter'}, {'y': 1}),
    ('select', {'selector': '#a', 'value': 'x'}, {'height': 720}),
    ('check', {'selector': '#a', 'checked': True}, {'value': 'x'}),
    ('scroll', {'x': 1}, {'selector': '#a'}),
    ('resize', {'width': 1280, 'height': 720}, {'x': 1}),
    ('wait', {'selector': '#a'}, {'value': 'x'}),
])
def test_action_fields_are_mutually_exclusive(action, fields, extra, backend):
    _assert_invalid(_call(browser.BrowserActionTool(), {
        'action': action, 'question': '确认测试', **fields, **extra,
    }), backend)


@pytest.mark.parametrize('args', [
    {'action': 'evaluate'}, {'action': ''}, {'action': None}, {'action': []},
    {'action': True},
    {'action': 'click', 'selector': ''},
    {'action': 'click', 'selector': '  '},
    {'action': 'click', 'selector': 'x' * 1001},
    {'action': 'click', 'selector': None},
    {'action': 'click', 'selector': 1},
    {'action': 'fill', 'selector': '#a', 'value': 'x' * 4001},
    {'action': 'fill', 'selector': '#a', 'value': None},
    {'action': 'fill', 'selector': '#a', 'value': 42},
    {'action': 'check', 'selector': '#a', 'checked': 1},
    {'action': 'check', 'selector': '#a', 'checked': 'true'},
    {'action': 'check', 'selector': '#a', 'checked': None},
    {'action': 'scroll', 'x': -5001},
    {'action': 'scroll', 'y': 5001},
    {'action': 'scroll', 'x': True},
    {'action': 'scroll', 'y': 1.0},
    {'action': 'resize', 'width': 319, 'height': 720},
    {'action': 'resize', 'width': 2561, 'height': 720},
    {'action': 'resize', 'width': 1280, 'height': 239},
    {'action': 'resize', 'width': 1280, 'height': 2161},
    {'action': 'resize', 'width': '1280', 'height': 720},
    {'action': 'click', 'selector': '#a', 'timeout_ms': 999},
    {'action': 'click', 'selector': '#a', 'timeout_ms': 30001},
    {'action': 'click', 'selector': '#a', 'timeout_ms': True},
    {'action': 'click', 'selector': '#a', 'question': '  '},
])
def test_action_server_side_type_range_and_length_validation(args, backend):
    _assert_invalid(_call(browser.BrowserActionTool(), {'question': '确认测试', **args}), backend)


def test_action_accepts_exact_string_length_and_timeout_bounds(backend):
    args = {
        'action': 'fill', 'question': '确认测试', 'selector': 'x' * 1000,
        'value': '文' * 4000, 'timeout_ms': 30000,
    }
    assert _call(browser.BrowserActionTool(), args)['ok'] is True
    assert backend.runtime.invoke.call_args.args[2]['timeout_ms'] == 30000


@pytest.mark.parametrize('tool_class,operation,expected', [
    (browser.BrowserInspectTool, 'inspect', {'limit': 40}),
    (browser.BrowserScreenshotTool, 'screenshot', {'full_page': False}),
    (browser.BrowserCloseTool, 'close', {}),
])
def test_ordinary_tools_do_not_prompt_and_forward_only_runtime_params(
    tool_class, operation, expected, backend,
):
    consumer = Mock()
    seq = _MessageSeq()
    assert _call(tool_class(), context={
        '__conversation_id__': 'plain', '__message_seq__': seq,
        '__cwd__': 'session-cwd', '__model__': 'model', '__state_store__': object(),
    }, consumer=consumer)['ok'] is True
    if operation == 'screenshot':
        expected = {**expected, 'cwd': 'session-cwd'}
    backend.runtime.invoke.assert_called_once_with('web:plain', operation, expected)
    backend.input.assert_not_called()
    consumer.assert_called_once()
    seq.add_image_input.assert_not_called()
    seq.add_image_output.assert_not_called()


@pytest.mark.parametrize('cid', [None, '', '   '])
def test_missing_context_has_no_shared_default_scope(cid, backend):
    result = _call(browser.BrowserInspectTool(), context={'__conversation_id__': cid})
    assert result['ok'] is False and result['error'] == 'missing_scope'
    backend.factory.assert_not_called()
    assert len(browser._CLI_SCOPES) == 0


@pytest.mark.parametrize('tool_class', TOOL_CLASSES)
def test_each_tool_requires_a_scope(tool_class, backend):
    result = _call(tool_class(), context={})
    assert result['error'] == 'missing_scope'
    backend.factory.assert_not_called()
    backend.input.assert_not_called()


@pytest.mark.parametrize('context', [
    {'__conversation_id__': 123}, {'__conversation_id__': False},
    {'__message_seq__': object()}, {'__message_seq__': []},
    {'__message_seq__': _UnhashableSeq()},
])
def test_invalid_context_is_rejected_not_replaced_with_default(context, backend):
    result = _call(browser.BrowserInspectTool(), context=context)
    assert result['ok'] is False and result['error'] == 'invalid_scope'
    backend.factory.assert_not_called()


def test_web_conversation_takes_precedence_over_cli_context(backend):
    assert _call(browser.BrowserInspectTool(), context={
        '__conversation_id__': 'abc', '__message_seq__': [],
    })['ok'] is True
    backend.runtime.invoke.assert_called_once_with('web:abc', 'inspect', {'limit': 40})
    assert len(browser._CLI_SCOPES) == 0


def test_web_scopes_are_stable_and_conversations_are_isolated(backend):
    for cid in ('a', 'b', 'a'):
        assert _call(browser.BrowserInspectTool(), context={'__conversation_id__': cid})['ok']
    assert [call.args[0] for call in backend.runtime.invoke.call_args_list] == [
        'web:a', 'web:b', 'web:a',
    ]


def test_cli_scope_is_stable_across_tools_and_isolated_between_message_sequences(backend):
    first, second = _MessageSeq(), _MessageSeq()
    assert _call(browser.BrowserInspectTool(), context={'__message_seq__': first})['ok']
    assert _call(browser.BrowserCloseTool(), context={'__message_seq__': second})['ok']
    assert _call(browser.BrowserCloseTool(), context={'__message_seq__': first})['ok']
    scopes = [call.args[0] for call in backend.runtime.invoke.call_args_list]
    assert scopes[0] == scopes[2]
    assert scopes[0] != scopes[1]
    assert all(scope.startswith('cli:') for scope in scopes)
    assert len(browser._CLI_SCOPES) == 2


def test_empty_web_id_can_use_valid_cli_context(backend):
    seq = _MessageSeq()
    assert _call(browser.BrowserInspectTool(), context={
        '__conversation_id__': '', '__message_seq__': seq,
    })['ok'] is True
    assert backend.runtime.invoke.call_args.args[0].startswith('cli:')


def test_cli_scope_mapping_uses_weak_references(backend):
    seq = _MessageSeq()
    reference = weakref.ref(seq)
    assert _call(browser.BrowserInspectTool(), context={'__message_seq__': seq})['ok']
    assert len(browser._CLI_SCOPES) == 1
    del seq
    gc.collect()
    assert reference() is None
    assert len(browser._CLI_SCOPES) == 0


def test_cli_scope_assignment_is_locked_for_concurrent_callers(backend):
    seq = _MessageSeq()

    def inspect(_):
        return _call(browser.BrowserInspectTool(), context={'__message_seq__': seq})

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(inspect, range(32)))
    assert all(result['ok'] is True for result in results)
    assert len({call.args[0] for call in backend.runtime.invoke.call_args_list}) == 1
    assert len(browser._CLI_SCOPES) == 1


def test_screenshot_uses_session_cwd_returns_path_and_does_not_inject_image(backend, tmp_path, monkeypatch):
    cwd = str(tmp_path / 'session')
    path = str(tmp_path / 'session' / 'screenshot.png')
    getcwd = Mock(return_value=str(tmp_path))
    monkeypatch.setattr(browser.os, 'getcwd', getcwd)
    backend.runtime.invoke.return_value = {'ok': True, 'path': path}
    seq = _MessageSeq()
    result = _call(browser.BrowserScreenshotTool(), {'full_page': True}, context={
        '__conversation_id__': 'picture', '__cwd__': cwd, '__message_seq__': seq,
    })
    assert result == {'ok': True, 'path': path}
    backend.runtime.invoke.assert_called_once_with('web:picture', 'screenshot', {
        'full_page': True, 'cwd': cwd,
    })
    getcwd.assert_not_called()
    seq.add_image_input.assert_not_called()
    seq.add_image_output.assert_not_called()
    assert not (tmp_path / 'session').exists()


@pytest.mark.parametrize('cwd', [None, ''])
def test_screenshot_falls_back_to_process_cwd(cwd, backend, tmp_path, monkeypatch):
    getcwd = Mock(return_value=str(tmp_path))
    monkeypatch.setattr(browser.os, 'getcwd', getcwd)
    assert _call(browser.BrowserScreenshotTool(), context={
        '__conversation_id__': 'picture', '__cwd__': cwd,
    })['ok'] is True
    backend.runtime.invoke.assert_called_once_with('web:picture', 'screenshot', {
        'full_page': False, 'cwd': str(tmp_path),
    })
    getcwd.assert_called_once_with()


def test_invalid_hidden_cwd_is_rejected(backend):
    _assert_invalid(_call(browser.BrowserScreenshotTool(), context={
        '__conversation_id__': 'picture', '__cwd__': 123,
    }), backend)


def test_runtime_error_dict_is_passed_through_with_one_brief_consumer_message(backend):
    failure = {'ok': False, 'error': 'timeout', 'message': '页面内容或动作状态未知'}
    backend.runtime.invoke.return_value = failure
    consumer = Mock()
    result = _call(browser.BrowserActionTool(), consumer=consumer)
    assert result is failure
    backend.runtime.invoke.assert_called_once()
    consumer.assert_called_once_with('操作浏览器页面未完成', False)
    assert failure['message'] not in consumer.call_args.args[0]


def test_runtime_exception_is_structured_and_never_retried(backend):
    backend.runtime.invoke.side_effect = TimeoutError('动作可能已经提交')
    consumer = Mock()
    result = _call(browser.BrowserActionTool(), consumer=consumer)
    assert result['ok'] is False and result['error'] == 'runtime_error'
    assert '不要自动重试' in result['message']
    backend.runtime.invoke.assert_called_once()
    backend.factory.assert_called_once()
    consumer.assert_called_once_with('操作浏览器页面未完成', False)


def test_runtime_initialization_failure_is_structured(backend):
    backend.factory.side_effect = RuntimeError('Playwright 尚未安装')
    result = _call(browser.BrowserInspectTool())
    assert result['ok'] is False and result['error'] == 'runtime_error'
    assert 'Playwright 尚未安装' in result['message']
    backend.runtime.invoke.assert_not_called()


def test_invalid_runtime_return_is_structured(backend):
    backend.runtime.invoke.return_value = None
    result = _call(browser.BrowserInspectTool())
    assert result['ok'] is False and result['error'] == 'runtime_error'


def test_validation_failure_emits_exactly_one_brief_consumer_result(backend):
    consumer = Mock()
    result = _call(browser.BrowserInspectTool(), {'limit': False}, consumer=consumer)
    _assert_invalid(result, backend)
    consumer.assert_called_once_with('检查浏览器页面未完成', False)
