"""浏览器运行时与框架接入回归：默认不启动真实浏览器或网络。"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from message import MessageSeq
from prompt.base_prompt import ScenarioPrompt
from server import engine
from server.registry import default_registry
from server.subagent import make_fork_prompt, make_subagent_prompt, subagent_tools
from tools import browser_tools
from tools.browser_runtime import BrowserRuntime, _Session, normalize_browser_url


@pytest.mark.parametrize('url,expected', [
    ('http://localhost:5173', 'http://localhost:5173/'),
    ('http://127.0.0.1/a?x=1#view', 'http://127.0.0.1/a?x=1#view'),
    ('https://[::1]:8443', 'https://[::1]:8443/'),
    ('http://127.2.3.4', 'http://127.2.3.4/'),
    ('https://example.com/docs', 'https://example.com/docs'),
    ('http://192.168.1.1', 'http://192.168.1.1/'),
    ('http://localhost.evil.test', 'http://localhost.evil.test/'),
    ('https://例子.测试', 'https://xn--fsqu00a.xn--0zwm56d/'),
])
def test_local_url_normalization(url, expected):
    assert normalize_browser_url(url) == expected


@pytest.mark.parametrize('url', [
    'file:///C:/a.html', 'C:\\a.html', 'javascript:alert(1)', 'data:text/html,x',
    'http://[::1%25x]', 'http://%65xample.com', 'http://[not-ipv6]',
    'http://u:p@localhost', 'http://localhost:0', 'http://localhost:65536',
    'http://localhost:abc', ' http://localhost', 'http://localhost/\n',
    'http://localhost\\@example.com', '', None, 123,
])
def test_invalid_urls_fail_closed(url):
    with pytest.raises(ValueError):
        normalize_browser_url(url)


def test_construction_and_absent_session_do_not_start_worker():
    runtime = BrowserRuntime()
    assert runtime._thread is None
    assert runtime.invoke('one', 'inspect', {})['error'] == 'no_browser_session'
    assert runtime.invoke('one', 'close', {}) == {'ok': True, 'closed': False}
    assert runtime._thread is None
    runtime.shutdown()


def test_worker_owns_and_serializes_calls(monkeypatch):
    runtime = BrowserRuntime()
    active = 0
    peak = 0
    threads = set()

    async def dispatch(scope, operation, params):
        nonlocal active, peak
        active += 1
        peak = max(active, peak)
        threads.add(threading.get_ident())
        await asyncio.sleep(.02)
        active -= 1
        return {'ok': True, 'scope': scope}

    monkeypatch.setattr(runtime, '_dispatch', dispatch)
    try:
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(lambda i: runtime.invoke(str(i), 'open', {}), range(4)))
        assert all(r['ok'] for r in results)
        assert peak == 1
        assert threads == {runtime._thread.ident}
        assert threading.get_ident() not in threads
    finally:
        runtime.shutdown()
    assert not runtime._thread.is_alive()


def test_bounded_call_queue():
    runtime = BrowserRuntime()
    for _ in range(8):
        assert runtime._slots.acquire(blocking=False)
    assert runtime.invoke('one', 'open', {})['error'] == 'browser_busy'
    assert runtime._thread is None
    for _ in range(8):
        runtime._slots.release()
    runtime.shutdown()


def test_idle_expiry_and_idempotent_close():
    async def exercise():
        runtime = BrowserRuntime(idle_seconds=1)
        context = SimpleNamespace(close=AsyncMock())
        runtime._sessions['old'] = _Session(context=context, touched=0)
        await runtime._expire()
        context.close.assert_awaited_once()
        assert runtime._sessions == {}
        assert await runtime._close_session('old') is False
    asyncio.run(exercise())


def test_cancelled_close_keeps_cleanup_ownership():
    async def exercise():
        runtime = BrowserRuntime()
        entered = asyncio.Event()
        async def closing():
            entered.set()
            await asyncio.Event().wait()
        context = SimpleNamespace(close=closing)
        session = _Session(context=context)
        runtime._sessions['one'] = session
        task = asyncio.create_task(runtime._close_session('one'))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert runtime._sessions['one'] is session
        context.close = AsyncMock()
        assert await runtime._close_session('one')
        assert not runtime._sessions
    asyncio.run(exercise())


def test_crashed_browser_is_cleared_before_capacity_check():
    async def exercise():
        runtime = BrowserRuntime(max_sessions=1)
        runtime._browser = SimpleNamespace(is_connected=lambda: False, close=AsyncMock())
        runtime._sessions['old'] = _Session(context=None)
        page = SimpleNamespace(set_default_timeout=lambda n: None,
                               set_default_navigation_timeout=lambda n: None, on=lambda *a: None)
        context = SimpleNamespace(route=AsyncMock(), route_web_socket=AsyncMock(),
                                  new_page=AsyncMock(return_value=page), on=lambda *a: None, close=AsyncMock())
        async def start():
            assert not runtime._sessions
            runtime._browser = SimpleNamespace(new_context=AsyncMock(return_value=context))
        runtime._ensure_browser = start
        await runtime._new_session('new', 1280, 720)
        assert set(runtime._sessions) == {'new'}
    asyncio.run(exercise())


def test_screenshot_clip_and_postcheck(tmp_path):
    import struct
    async def exercise():
        runtime = BrowserRuntime()
        # PNG IHDR 声明的高度超过限制，即使字节数很小也必须拒绝写入。
        image = b'\x89PNG\r\n\x1a\n' + b'\0' * 8 + struct.pack('>II', 100, 20000)
        page = SimpleNamespace(evaluate=AsyncMock(return_value={'width':100,'height':200}),
                               screenshot=AsyncMock(return_value=image))
        with pytest.raises(ValueError, match='实际截图尺寸'):
            await runtime._screenshot('one', _Session(context=None, page=page),
                                      {'full_page':True,'cwd':str(tmp_path)})
        assert page.screenshot.call_args.kwargs['clip'] == {'x':0,'y':0,'width':100,'height':200}
        assert not list(tmp_path.glob('**/*.png'))
    asyncio.run(exercise())


def test_event_ring_is_bounded():
    session = _Session(context=None)
    for i in range(200):
        session.record('console', message='x' * 1000)
    assert session.event_count == 200
    assert len(session.events) == 80
    assert len(session.events[-1]['message']) == 700


def test_redirect_reporting_includes_cross_origin_and_is_bounded():
    runtime = BrowserRuntime()
    frame = object()
    session = _Session(context=None, page=SimpleNamespace(main_frame=frame, url='https://example.com/final'),
                       requested_url='http://localhost/start')
    previous = SimpleNamespace(url='http://localhost/start')
    for i in range(25):
        request = SimpleNamespace(is_navigation_request=lambda: True, frame=frame,
                                  redirected_from=previous, url=f'https://example.com/{i}')
        runtime._record_request(session, request)
        previous = request
    report = runtime._navigation_report(session)
    assert report['redirected']
    assert report['redirect_count'] == 25
    assert report['redirect_chain_truncated']
    assert len(report['redirect_chain']) == 20
    assert report['final_url'] == 'https://example.com/final'
    assert runtime._navigation_report(session, 24)['redirect_count'] == 1
    request.frame = object()  # iframe 不能冒充主页面重定向。
    runtime._record_request(session, request)
    assert session.redirect_count == 25


def test_four_roles_opt_in_other_roles_default_off():
    registry = default_registry()
    enabled = []
    for key in registry.keys():
        prompt = registry.get(key)
        if prompt.enable_browser:
            enabled.append(key)
            names = [t.name for t in prompt._effective_tools()]
            assert len([n for n in names if n.startswith('browser_')]) == 5
            assert len(names) == len(set(names))
            assert '# 浏览器开发验收' in prompt.build()
    assert set(enabled) == {'nyaliv3_code', 'frontend_designer', 'nyaliv3_frontend_designer', 'backend_designer'}
    assert not ScenarioPrompt.enable_browser


def test_read_work_removed_fork_refuses():
    prompt = ScenarioPrompt()
    prompt.enable_browser = True
    for kind in ('read', 'work'):
        assert not any(t.name.startswith('browser_') for t in subagent_tools(prompt, kind, allow_pending=True))
        child = make_subagent_prompt(prompt, 'test', agent_type=kind, allow_pending=True)
        assert 'browser_open' not in child.build()
        assert '# 浏览器开发验收' not in child.build()
        assert not child.enable_browser
    assert prompt.enable_browser  # 不得污染主角色。
    fork = make_fork_prompt(prompt)
    assert any(t['function']['name'] == 'browser_open' for t in fork.build_tools())
    refused = fork.get_tool_by_name('browser_open')
    assert not refused.web_interactive
    assert 'browser_open' in refused.execute()


def test_engine_confirm_and_resume_preserves_scope(monkeypatch):
    prompt = ScenarioPrompt()
    prompt.enable_browser = True
    prompt = engine.prepare_prompt(prompt)
    called = []
    fake = SimpleNamespace(invoke=lambda *a: called.append(a) or {'ok': True})
    monkeypatch.setattr(browser_tools, 'get_browser_runtime', lambda: fake)
    monkeypatch.setattr(engine, 'current_permission', lambda: {'mode': 'ask'})
    call = {'id': 'browser-test', 'function': {'name': 'browser_open', 'arguments': json.dumps({
        'url': 'http://localhost:3000', 'question': '打开本地测试页？',
    })}}
    seq = MessageSeq()
    seq.assistant('', tool_calls=[call])
    events = list(engine._execute_one_tool(seq, prompt, call, conversation_id='conv'))
    assert [e['type'] for e in events] == ['confirm']
    assert not called
    engine._apply_pending_answer(seq, prompt, call, '允许', None, conversation_id='conv')
    assert called[0][0] == 'web:conv'
    assert called[0][1] == 'open'
    assert called[0][2]['url'] == 'http://localhost:3000/'


def test_engine_rejection_never_executes(monkeypatch):
    prompt = ScenarioPrompt()
    prompt.enable_browser = True
    monkeypatch.setattr(browser_tools, 'get_browser_runtime', lambda: pytest.fail('rejected operation executed'))
    call = {'id': 'denied', 'function': {'name': 'browser_open', 'arguments': json.dumps({
        'url': 'http://localhost', 'question': '打开？',
    })}}
    seq = MessageSeq()
    seq.assistant('', tool_calls=[call])
    engine._apply_pending_answer(seq, prompt, call, '拒绝', None, conversation_id='conv')
    messages = seq.to_list(include_tool_results=True)
    assert any('user_denied' in str(m.get('content')) for m in messages if m['role'] == 'tool')
