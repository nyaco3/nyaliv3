"""模型错误挂起/恢复回归：全离线，不触碰默认 DB、服务或真实模型。

python -m pytest -q tests/test_model_retry_pending.py
依赖同批 MessageSeq.response_origin / client 回放策略协作变更。
"""
from __future__ import annotations

from collections import Counter, deque
from copy import deepcopy
import json
import threading
import time
from types import SimpleNamespace

import pytest
from flask import Flask

from client import ModelAPIError, ModelStreamIncomplete
from message import MessageSeq
from prompt.base_prompt import ScenarioPrompt
from tools import SubagentTool, Tool
from server import api, engine
from server.pending import PendingQuestionStore
from server.runtime.manager import RunManager


class Prompt(ScenarioPrompt):
    enable_subagent = False
    enable_read_image = False
    enable_image_generation = False
    enable_document_conversion = False
    enable_browser = False
    enable_visualization = False
    enable_context_fold = False
    subagent_models = ({'model': 'offline', 'note': ''},)

    def __init__(self, tag='root', tools=()):
        self.tag = tag
        self.tools = list(tools)

    def build(self, **kwargs):
        return self.tag


class CountingTool(Tool):
    name = 'count_once'
    description = 'offline counter'
    parameters = {}
    read_only = True

    def __init__(self):
        self.count = 0

    def execute(self, **kwargs):
        self.count += 1
        return 'counted'


class Store:
    def __init__(self):
        self.messages = []
        self.usage = []
        self.lock = threading.Lock()

    def get(self, cid):
        return {'id': cid, 'role': 'test'} if cid == 'cid' else None

    def get_state(self, *args):
        return None

    def get_sampling(self, *args):
        return {}

    def save_messages(self, cid, messages):
        self.messages = deepcopy(messages)

    def save_unknown_usage(self, cid, **kwargs):
        with self.lock:
            self.usage.append(kwargs)
        return None

    def save_usage(self, cid, raw, **kwargs):
        with self.lock:
            self.usage.append(kwargs)
        return None

    def contains(self, cid):
        return True


class Script:
    """按 system 标签分配请求，支持真实并行子线程和有界 barrier。"""
    def __init__(self, **scripts):
        self.scripts = {key: deque(value) for key, value in scripts.items()}
        self.counts = Counter()
        self.requests = []
        self.lock = threading.Lock()

    def __call__(self, seq, **kwargs):
        key = seq.to_list()[0]['content']
        with self.lock:
            self.counts[key] += 1
            self.requests.append((key, deepcopy(seq.to_list()),
                                  seq.reasoning_replay_cutoff))
            assert self.scripts.get(key), f'unexpected request: {key}'
            events = self.scripts[key].popleft()
        if callable(events):
            events = events()
        for item in events:
            if isinstance(item, BaseException):
                raise item
            yield item


def rejected():
    return ModelAPIError('invalid request / unmetered_context', status=400)


def text(value):
    return {'type': 'content', 'content': value}


def done(value='done'):
    return [text(value), {'type': 'finish', 'content': 'stop'}]


def tools(*specs):
    return [*[
        {'type': 'tool', 'id': cid, 'index': index, 'name': name,
         'content': json.dumps(args), 'new': True}
        for index, (cid, name, args) in enumerate(specs)
    ], {'type': 'finish', 'content': 'tool_calls'}]


def sub(cid, task, kind='work'):
    return cid, 'subagent', {'type': kind, 'task': task, 'model': 'offline'}


def question(events):
    values = [e for e in events if e.get('type') == 'question']
    assert len(values) == 1
    assert values[0]['tool'] == '__model_retry__'
    assert not any(e.get('type') == 'error' for e in events)
    return values[0]


@pytest.fixture
def env(monkeypatch):
    pending = PendingQuestionStore()
    monkeypatch.setattr(engine, 'pending_store', pending)
    monkeypatch.setattr(api, 'pending_store', pending)
    monkeypatch.setattr(engine, 'prepare_prompt', lambda prompt, *a, **kw: prompt)
    monkeypatch.setattr(engine, 'model_config', lambda model: {'id': model})
    monkeypatch.setattr(engine.compaction, 'attach_validated', lambda *a, **kw: None)
    monkeypatch.setattr(engine, 'compute_cost_known', lambda *a, **kw: 0.0)
    monkeypatch.setattr(engine, 'clear_subagent_state', lambda *a, **kw: None)
    monkeypatch.setattr(engine, 'make_subagent_prompt',
                        lambda parent, task, *a, **kw: Prompt('child:' + task, parent.tools))
    monkeypatch.setattr(engine.model_retry, 'sleep_for_retry', lambda *a, **kw: None)
    monkeypatch.setenv('NYALIV3_PARALLEL_TOOLS', '2')
    store = Store()
    prompt = Prompt(tools=[SubagentTool()])
    reg = SimpleNamespace(get=lambda role: prompt)

    def start(script, p=None):
        nonlocal prompt
        if p is not None:
            prompt = p
        monkeypatch.setattr(engine, 'stream_completions', script)
        seq = MessageSeq()
        seq.system(prompt.build())
        seq.user('task')
        events = list(engine.run_agent(seq, prompt, 'offline', role='test',
                                      conversation_store=store, conversation_id='cid'))
        return events, seq

    def resume(qid, action='retry', cancel=None):
        return list(engine.resume_agent(qid, action, reg, store, cancel_event=cancel))

    return SimpleNamespace(pending=pending, store=store, prompt=prompt, reg=reg,
                           start=start, resume=resume, monkeypatch=monkeypatch)


def test_ultra_keeps_normal_tool_loop_and_stops_after_recovery(env):
    tool = CountingTool()
    prompt = Prompt(tools=[tool])
    script = Script(root=[tools(('call-1', tool.name, {})), [rejected()], done()])
    requests = []

    def stream(seq, **kwargs):
        requests.append((kwargs['effort'], kwargs['tools']))
        yield from script(seq, **kwargs)

    env.monkeypatch.setattr(engine, 'stream_completions', stream)
    seq = MessageSeq()
    seq.system(prompt.build())
    seq.user('task')
    events = list(engine.run_agent(seq, prompt, 'offline', effort='ultra', role='test',
                                  conversation_store=env.store, conversation_id='cid'))
    restored = env.resume(question(events)['id'])
    assert requests == [('ultra', prompt.build_tools())] * 3
    assert script.counts['root'] == 3
    assert tool.count == 1
    assert env.pending.size() == 0
    assert not any(event['type'] == 'question' for event in restored)
    assert env.store.messages[-1]['content'] == 'done'


def test_400_origin_hidden_same_round_partial_continuation(env):
    origin = {'protocol': 'responses', 'model': 'offline', 'source_id': 'trusted'}
    script = Script(root=[[
        {'type': '_response_origin', 'origin': origin},
        {'type': '_reasoning_item', 'item': {'type': 'reasoning', 'encrypted_content': 'opaque'}},
        text('first'), rejected(),
    ], [{ 'type': '_response_origin', 'origin': origin}, *done('second')]])
    events, _ = env.start(script)
    q = question(events)
    assert script.counts['root'] == 1
    assert env.pending.size() == 1
    assert [a['value'] for a in q['retry_actions']] == ['retry', 'retry_without_reasoning', 'stop']
    assert not any(e['type'].startswith('_') for e in events)
    restored = env.resume(q['id'])
    assert not any(e['type'] == 'round_start' for e in restored)
    assert env.pending.size() == 0
    assistants = [m for m in env.store.messages if m['role'] == 'assistant']
    assert len(assistants) == 1
    assert assistants[0]['content'] == 'firstsecond'
    assert assistants[0]['response_origin'] == origin
    assert any(m['content'] == 'first' for m in script.requests[1][1])
    assert len({u['invocation_id'] for u in env.store.usage}) == 2


def test_internal_origin_does_not_change_before_output_phase(env):
    events, _ = env.start(Script(root=[[
        {'type': '_response_origin', 'origin': {'source_id': 'x'}}, rejected(),
    ]]))
    q = question(events)
    assert q['phase'] == engine.PHASE_BEFORE_OUTPUT
    assert [a['value'] for a in q['retry_actions']] == ['retry', 'stop']
    assert env.resume(q['id'], 'retry_without_reasoning')[0]['type'] == 'error'
    assert env.pending.contains(q['id'])


def test_retry_batches_are_finite_and_can_pause_again(env):
    script = Script(root=[[ModelAPIError('busy', status=503)] for _ in range(2 * (engine.MAX_RETRIES + 1))])
    events, _ = env.start(script)
    first = question(events)
    assert script.counts['root'] == engine.MAX_RETRIES + 1
    second = question(env.resume(first['id']))
    assert first['id'] != second['id']
    assert not env.pending.contains(first['id'])
    assert env.pending.contains(second['id'])
    assert script.counts['root'] == 2 * (engine.MAX_RETRIES + 1)
    assert second['round'] == first['round'] == 1


def test_downgrade_does_not_erase_visible_reasoning_or_affinity(env):
    script = Script(root=[[
        {'type': '_reasoning_item', 'item': {'type': 'reasoning', 'encrypted_content': 'opaque'}},
        {'type': 'reasoning', 'content': 'visible'}, text('partial'), rejected(),
    ], [rejected()], done('tail')])
    events, _ = env.start(script)
    first = question(events)
    key = env.pending.get(first['id'])['prompt_cache_key']
    second = question(env.resume(first['id'], 'retry_without_reasoning'))
    saved = env.pending.get(second['id'])
    assert saved['reasoning_replay_cutoff'] == 0  # 只有中断草稿，没有历史 assistant
    assert saved['prompt_cache_key'] == key
    assert saved['model_retry']['outcome'].reasoning_items == []
    assert [a['value'] for a in second['retry_actions']] == ['retry', 'stop']
    env.resume(second['id'])
    assert all(not m.get('response_items') for _, messages, _ in script.requests[1:]
               for m in messages)
    last = env.store.messages[-1]
    assert last['reasoning_content'] == 'visible'
    assert last['content'] == 'partialtail'



def test_retry_without_reasoning_preserves_post_cutoff_responses_replay(env):
    from client import _responses_input
    from reasoning_state import origin_for

    config = {'id': 'offline', 'api_model': 'offline-upstream', 'api_type': 'responses',
              'source_id': 7, 'reasoning_revision': 'r1'}
    env.monkeypatch.setattr(engine, 'model_config', lambda model: config)
    origin = origin_for(config)
    counter = CountingTool()

    def thinking_tool_round(call_id):
        raw = [
            {'type': 'reasoning', 'encrypted_content': call_id},
            {'type': 'function_call', 'call_id': call_id, 'name': counter.name, 'arguments': '{}'},
        ]
        return [{'type': '_response_origin', 'origin': origin},
                {'type': '_response_items', 'items': raw}, *tools((call_id, counter.name, {}))]

    script = Script(root=[thinking_tool_round('old'), [rejected()],
                          thinking_tool_round('new'), [rejected()], [rejected()], done()])
    requests = []

    def stream(seq, **kwargs):
        requests.append(_responses_input(seq, target_origin=origin))
        yield from script(seq, **kwargs)

    events, _ = env.start(stream, Prompt(tools=[counter]))
    first = question(events)
    second = question(env.resume(first['id'], 'retry_without_reasoning'))
    assert env.pending.get(second['id'])['reasoning_replay_cutoff'] == 1
    assert 'retry_without_reasoning' in {a['value'] for a in second['retry_actions']}
    third = question(env.resume(second['id']))
    assert env.pending.get(third['id'])['reasoning_replay_cutoff'] == 1
    env.resume(third['id'], 'retry_without_reasoning')

    assert [[m['encrypted_content'] for m in items if m.get('type') == 'reasoning']
            for items in requests] == [[], ['old'], [], ['new'], ['new'], []]
    for items in requests[3:]:
        assert [m['call_id'] for m in items if m.get('type') == 'function_call'] == ['old', 'new']
        assert [m['call_id'] for m in items if m.get('type') == 'function_call_output'] == ['old', 'new']
    assert counter.count == 2
    # 独立回合从原始落库历史重建，不继承本次执行的断点。
    restored = engine._restore_messages(env.store.messages)
    assert [m['encrypted_content'] for m in _responses_input(restored, target_origin=origin)
            if m.get('type') == 'reasoning'] == ['old', 'new']

def test_stop_does_not_request_again_and_keeps_partial(env):
    script = Script(root=[[text('progress'), rejected()]])
    events, _ = env.start(script)
    cancel = threading.Event()
    result = env.resume(question(events)['id'], 'stop', cancel)
    assert cancel.is_set()
    assert script.counts['root'] == 1
    assert result[-1]['type'] == 'tool_result'
    assert env.store.messages[-1]['content'] == 'progress'
    assert env.pending.size() == 0


@pytest.mark.parametrize('failure', [ValueError('bug'), OSError('local disk')])
def test_local_accounting_errors_never_become_model_pending(env, failure):
    def fail(*args, **kwargs):
        raise failure
    env.monkeypatch.setattr(engine._UsageRecorder, 'record', fail)
    with pytest.raises(type(failure)):
        env.start(Script(root=[[text('partial'), {'type': 'usage', 'usage': {}}]]))
    assert env.pending.size() == 0


def test_failure_of_unknown_usage_accounting_is_not_hidden(env):
    def fail(*args, **kwargs):
        raise OSError('billing disk unavailable')
    env.monkeypatch.setattr(engine._UsageRecorder, 'record_unknown', fail)
    with pytest.raises(OSError):
        env.start(Script(root=[[rejected()]]))
    assert env.pending.size() == 0


def test_program_error_from_adapter_is_not_pending(env):
    with pytest.raises(ValueError):
        env.start(Script(root=[[ValueError('adapter bug')]]))
    assert env.pending.size() == 0


def test_completed_tools_are_not_executed_again(env):
    tool = CountingTool()
    script = Script(root=[tools(('count', tool.name, {})), [rejected()], done()])
    events, _ = env.start(script, Prompt(tools=[tool]))
    assert tool.count == 1
    env.resume(question(events)['id'])
    assert tool.count == 1
    assert sum(m.get('tool_call_id') == 'count' for m in env.store.messages) == 1


def test_serial_child_keeps_id_billing_tools_and_parent_waits(env):
    tool = CountingTool()
    env.prompt.tools.append(tool)
    script = Script(**{
        'root': [tools(sub('child-call', 'A')), done('parent done')],
        'child:A': [tools(('child-count', tool.name, {})), [text('child progress'), rejected()], done('tail')],
    })
    events, _ = env.start(script)
    q = question(events)
    assert script.counts['root'] == 1
    meta = env.pending.get(q['id'])['subagent']
    sub_id = meta['id']
    assert tool.count == 1
    assert meta['billing']['invocations'] == 2
    restored = env.resume(q['id'])
    assert tool.count == 1
    assert script.counts == {'root': 2, 'child:A': 3}
    completed = [e for e in restored if e.get('state') == 'done']
    assert completed[0]['id'] == sub_id
    record = next(json.loads(m['content']) for m in env.store.messages if m['role'] == 'subagent')
    assert record['id'] == sub_id
    assert record['result'] == 'child progresstail'
    assert record['unknown_cost_attempts'] == 3
    assert sum(m.get('tool_call_id') == 'child-call' for m in env.store.messages) == 1


def test_serial_child_stop_never_resumes_parent(env):
    script = Script(**{'root': [tools(sub('c', 'A'))], 'child:A': [[text('work'), rejected()]]})
    events, _ = env.start(script)
    env.resume(question(events)['id'], 'stop')
    assert script.counts == {'root': 1, 'child:A': 1}
    record = next(json.loads(m['content']) for m in env.store.messages if m['role'] == 'subagent')
    assert record['aborted']
    assert 'work' in record['result']


def _barrier_events(barrier, events):
    def factory():
        barrier.wait(timeout=5)
        return events
    return factory


def test_parallel_completed_sibling_is_not_replayed(env):
    barrier = threading.Barrier(2)
    script = Script(**{
        'root': [tools(sub('a', 'A', 'read'), sub('b', 'B', 'read')), done('parent')],
        'child:A': [_barrier_events(barrier, [text('A partial'), rejected()]), done(' A tail')],
        'child:B': [_barrier_events(barrier, done('B done'))],
    })
    events, _ = env.start(script)
    q = question(events)
    assert script.counts['root'] == 1
    assert any(m.get('tool_call_id') == 'b' for m in env.store.messages)
    env.resume(q['id'])
    assert script.counts == {'root': 2, 'child:A': 2, 'child:B': 1}
    assert sorted(m['tool_call_id'] for m in env.store.messages if m['role'] == 'tool') == ['a', 'b']


def test_parallel_multiple_pending_queued_not_overwritten(env):
    barrier = threading.Barrier(2)
    script = Script(**{
        'root': [tools(sub('a', 'A', 'read'), sub('b', 'B', 'read'), sub('c', 'C', 'read')), done('parent')],
        'child:A': [_barrier_events(barrier, [rejected()]), done('A')],
        'child:B': [_barrier_events(barrier, [rejected()]), done('B')],
        'child:C': [done('C')],
    })
    events, _ = env.start(script)
    first = question(events)
    assert env.pending.size() == 1
    data = env.pending.get(first['id'])
    assert data['subagent']['task'] == 'A'
    assert data['remaining_calls'][0]['_pending_subagent']['subagent']['task'] == 'B'
    assert script.counts['child:C'] == 0
    second = question(env.resume(first['id']))
    assert second['id'] != first['id']
    assert env.pending.size() == 1
    assert script.counts['root'] == 1
    env.resume(second['id'])
    assert script.counts == {'root': 2, 'child:A': 2, 'child:B': 2, 'child:C': 1}


def test_parallel_stop_saves_all_waiting_children(env):
    barrier = threading.Barrier(2)
    script = Script(**{
        'root': [tools(sub('a', 'A', 'read'), sub('b', 'B', 'read'))],
        'child:A': [_barrier_events(barrier, [text('progress A'), rejected()])],
        'child:B': [_barrier_events(barrier, [text('progress B'), rejected()])],
    })
    events, _ = env.start(script)
    env.resume(question(events)['id'], 'stop')
    records = [json.loads(m['content']) for m in env.store.messages if m['role'] == 'subagent']
    assert len(records) == 2
    assert all(m['aborted'] for m in records)
    assert 'progress A' in records[0]['result']
    assert 'progress B' in records[1]['result']
    assert script.counts['root'] == 1


def _await(run, status):
    deadline = time.monotonic() + 5
    while run.status != status and time.monotonic() < deadline:
        time.sleep(0.005)
    assert run.status == status, run.snapshot()


@pytest.mark.parametrize('allow_orphan', [False, True])
def test_runtime_qid_mismatch_duplicate_and_waiting_cancel(env, allow_orphan):
    script = Script(**{'root': [tools(sub('c', 'A'))], 'child:A': [[text('saved work'), rejected()]]})
    env.monkeypatch.setattr(engine, 'stream_completions', script)
    runtime = RunManager(max_workers=1, pending_probe=env.pending.contains,
                         pending_drop=lambda qid: engine.cancel_pending(qid, env.store))
    seq = MessageSeq()
    seq.system('root')
    seq.user('task')
    try:
        run, err = runtime.submit('cid', lambda run: engine.run_agent(
            seq, env.prompt, 'offline', role='test', conversation_store=env.store,
            conversation_id='cid', cancel_event=run.cancel))
        assert not err
        _await(run, 'waiting_input')
        qid = run.pending_qid
        bad, err = runtime.submit('cid', lambda run: iter(()), kind='answer', resume_qid='wrong',
                                  allow_orphan_resume=allow_orphan)
        assert bad is None and err
        assert env.pending.contains(qid)
        assert runtime.cancel('cid') == (True, None)
        _await(run, 'cancelled')
        assert not env.pending.contains(qid)
        # 即使旧 pending 意外残留，显式 orphan 开关也不能复活已取消的 Run。
        env.pending.put(qid, {'conversation_id': 'cid'})
        bad, err = runtime.submit('cid', lambda run: iter(()), kind='answer', resume_qid=qid,
                                  allow_orphan_resume=allow_orphan)
        assert bad is None and err
        record = next(json.loads(m['content']) for m in env.store.messages if m['role'] == 'subagent')
        assert 'saved work' in record['result']
        assert script.counts['root'] == 1
    finally:
        runtime.shutdown(wait=True)


def test_pending_atomic_take_validates_without_consuming(env):
    env.pending.put('q', {'value': 1})
    with pytest.raises(ValueError):
        env.pending.take('q', lambda data: 'invalid')
    assert env.pending.contains('q')
    barrier = threading.Barrier(2)
    results = []
    def claim():
        barrier.wait(timeout=5)
        results.append(env.pending.take('q'))
    threads = [threading.Thread(target=claim) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()
    assert sum(item is not None for item in results) == 1


def test_answer_api_rejects_invalid_action_without_consuming(env):
    events, _ = env.start(Script(root=[[rejected()]]))
    qid = question(events)['id']
    app = Flask(__name__)
    app.register_blueprint(api.bp, url_prefix='/api')
    app.config.update(PROMPT_REGISTRY=env.reg, CONVERSATION_STORE=env.store, SKILL_CATALOG=None)
    with app.test_client() as client:
        assert client.post('/api/answer', json={'question_id': qid, 'answer': 'invented'}).status_code == 400
        assert client.post('/api/answer', json={'question_id': qid, 'answer': 'retry_without_reasoning'}).status_code == 400
        assert client.post('/api/answer', json={'question_id': 'missing', 'answer': 'retry'}).status_code == 409
    assert env.pending.contains(qid)


def test_serial_retry_pauses_again_without_restarting_child(env):
    script = Script(**{
        'root': [tools(sub('a', 'A')), done('parent')],
        'child:A': [[text('one'), rejected()], [text('two'), rejected()], done('three')],
    })
    events, _ = env.start(script)
    first = question(events)
    sub_id = env.pending.get(first['id'])['subagent']['id']
    second_events = env.resume(first['id'])
    second = question(second_events)
    meta = env.pending.get(second['id'])['subagent']
    assert meta['id'] == sub_id
    assert meta['billing']['invocations'] == 2
    assert meta['model_retry']['outcome'].content == 'onetwo'
    assert not any(e.get('state') == 'start' for e in second_events)
    assert script.counts['root'] == 1
    env.resume(second['id'])
    assert script.counts == {'root': 2, 'child:A': 3}
    assert any(m.get('content') == 'onetwothree' for m in env.store.messages if m['role'] == 'tool')


def test_parallel_downgrade_scoped_to_selected_child(env):
    barrier = threading.Barrier(2)
    script = Script(**{
        'root': [tools(sub('a', 'A', 'read'), sub('b', 'B', 'read')), done('parent')],
        'child:A': [_barrier_events(barrier, [
            *tools(('inner', 'count_once', {})),
        ]), [
            {'type': '_reasoning_item', 'item': {'type': 'reasoning', 'encrypted_content': 'opaque'}},
            text('partial'), rejected(),
        ], done('tail')],
        'child:B': [_barrier_events(barrier, done('B'))],
    })
    events, _ = env.start(script, Prompt(tools=[SubagentTool(), CountingTool()]))
    env.resume(question(events)['id'], 'retry_without_reasoning')
    assert [cutoff for key, _, cutoff in script.requests if key == 'child:A'] == [0, 0, 1]
    assert not any(cutoff for key, _, cutoff in script.requests if key in ('root', 'child:B'))


def test_close_at_subagent_question_saves_partial(env):
    script = Script(**{'root': [tools(sub('a', 'A'))], 'child:A': [[text('progress'), rejected()]]})
    env.monkeypatch.setattr(engine, 'stream_completions', script)
    seq = MessageSeq()
    seq.system('root')
    seq.user('task')
    source = engine.run_agent(seq, env.prompt, 'offline', role='test',
                              conversation_store=env.store, conversation_id='cid')
    for event in source:
        if event.get('type') == 'question':
            source.close()
            break
    record = next(json.loads(m['content']) for m in env.store.messages if m['role'] == 'subagent')
    assert 'progress' in record['result']
    assert record['aborted']
    assert env.pending.size() == 0
    assert script.counts['root'] == 1


@pytest.mark.parametrize('allow_orphan', [False, True])
def test_runtime_duplicate_answers_and_cancel_before_resume(env, allow_orphan):
    script = Script(root=[[text('progress'), rejected()]])
    env.monkeypatch.setattr(engine, 'stream_completions', script)
    runtime = RunManager(max_workers=1, pending_probe=env.pending.contains,
                         pending_drop=lambda qid: engine.cancel_pending(qid, env.store))
    seq = MessageSeq()
    seq.system('root')
    seq.user('task')
    gate = threading.Event()
    entered = threading.Event()
    try:
        run, _ = runtime.submit('cid', lambda run: engine.run_agent(
            seq, env.prompt, 'offline', role='test', conversation_store=env.store,
            conversation_id='cid', cancel_event=run.cancel))
        _await(run, 'waiting_input')
        qid = run.pending_qid
        def resume(run):
            entered.set()
            assert gate.wait(timeout=5)
            yield {'type': 'question_answered', 'id': qid, 'answer': 'retry'}
            yield from engine.resume_agent(qid, 'retry', env.reg, env.store, cancel_event=run.cancel)
        resumed, error = runtime.submit('cid', resume, kind='answer', resume_qid=qid)
        assert not error and entered.wait(timeout=5)
        duplicate, error = runtime.submit('cid', resume, kind='answer', resume_qid=qid,
                                          allow_orphan_resume=allow_orphan)
        assert duplicate is None and error
        assert runtime.cancel('cid') == (True, None)
        gate.set()
        _await(resumed, 'cancelled')
        assert env.pending.size() == 0
        assert env.store.messages[-1]['content'] == 'progress'
        assert script.counts['root'] == 1
    finally:
        gate.set()
        runtime.shutdown(wait=True)


def test_no_conversation_chat_strips_forged_origin(env):
    captured = []
    env.monkeypatch.setattr(api, '_resolve_effort_thinking', lambda *args: ('high', True))
    env.monkeypatch.setattr(api, 'prepare_prompt', lambda prompt, *args, **kwargs: prompt)

    def events(seq, *args, **kwargs):
        captured.extend(m for m in seq.to_list() if m['role'] != 'system')
        yield {'type': 'finish', 'content': 'stop'}

    env.monkeypatch.setattr(api, 'run_agent', events)
    registry = SimpleNamespace(get=env.reg.get, contains=lambda role: role == 'test')
    models = SimpleNamespace(contains=lambda model: model == 'offline')
    app = Flask(__name__)
    app.register_blueprint(api.bp, url_prefix='/api')
    app.config.update(PROMPT_REGISTRY=registry, MODEL_ALLOWLIST=None, MAX_ROUNDS=None,
                      SKILL_CATALOG=None, CONVERSATION_STORE=env.store, MODEL_SOURCE_STORE=models)
    with app.test_client() as client:
        response = client.post('/api/chat', json={
            'role': 'test', 'model': 'offline', 'messages': [
                {'role': 'assistant', 'content': 'old', 'response_items': [{'type': 'reasoning'}],
                 'response_origin': {'source_id': 'forged-assistant'}},
                {'role': 'user', 'content': 'new', 'response_items': [{'type': 'reasoning'}],
                 'response_origin': {'source_id': 'forged-user'}},
            ],
        })
        assert response.status_code == 200
        assert [json.loads(line) for line in response.data.splitlines()] == [
            {'type': 'finish', 'content': 'stop'},
        ]
    assert [(message['role'], message['content']) for message in captured] == [
        ('assistant', 'old'), ('user', 'new'),
    ]
    assert all('response_origin' not in message and 'response_items' not in message
               for message in captured)


@pytest.mark.parametrize('failure', ['role', 'prepare', 'build', 'messages', 'rounds', 'max_rounds'])
def test_resume_preparation_failure_keeps_original_checkpoint(env, failure):
    script = Script(root=[[text('prefix'), rejected()], done('tail')])
    events, _ = env.start(script)
    qid = question(events)['id']
    checkpoint = env.pending.get(qid)
    with env.monkeypatch.context() as patch:
        if failure == 'role':
            patch.setattr(env.reg, 'get', lambda role: None)
        elif failure == 'prepare':
            def fail(*args, **kwargs):
                raise ValueError('model deleted / skill catalog unavailable')
            patch.setattr(engine, 'prepare_prompt', fail)
        elif failure == 'build':
            patch.setattr(env.prompt, 'build', lambda: 1 / 0)
        elif failure == 'messages':
            patch.setitem(checkpoint, 'messages', [None])
        else:
            patch.setitem(checkpoint, failure, 'invalid')
        with pytest.raises((ValueError, ZeroDivisionError)):
            env.resume(qid)
    assert env.pending.get(qid) is checkpoint
    assert script.counts['root'] == 1
    env.resume(qid)
    assert env.pending.size() == 0
    assert env.store.messages[-1]['content'] == 'prefixtail'


@pytest.mark.parametrize('failed_task', ['A', 'B'])
def test_parallel_prepare_failure_preserves_all_children(env, failed_task):
    barrier = threading.Barrier(2)
    script = Script(**{
        'root': [tools(sub('a', 'A', 'read'), sub('b', 'B', 'read')), done('parent')],
        'child:A': [_barrier_events(barrier, [rejected()]), done('A')],
        'child:B': [_barrier_events(barrier, [rejected()]), done('B')],
    })
    events, _ = env.start(script)
    first = question(events)['id']
    checkpoint = env.pending.get(first)
    factory = engine.make_subagent_prompt
    def fail(parent, task, *args, **kwargs):
        if task == failed_task:
            raise ValueError('child preparation unavailable')
        return factory(parent, task, *args, **kwargs)
    with env.monkeypatch.context() as patch:
        patch.setattr(engine, 'make_subagent_prompt', fail)
        with pytest.raises(ValueError, match='child preparation'):
            env.resume(first)
    assert env.pending.get(first) is checkpoint
    assert script.counts == {'root': 1, 'child:A': 1, 'child:B': 1}
    second = question(env.resume(first))['id']
    env.resume(second)
    assert script.counts == {'root': 2, 'child:A': 2, 'child:B': 2}


def test_execution_error_does_not_reopen_consumed_checkpoint(env):
    counter = CountingTool()
    script = Script(root=[[rejected()], tools(('once', counter.name, {})), [ValueError('execution bug')]])
    events, _ = env.start(script, Prompt(tools=[counter]))
    qid = question(events)['id']
    with pytest.raises(ValueError, match='execution bug'):
        env.resume(qid)
    assert counter.count == 1
    assert not env.pending.contains(qid)
    assert env.resume(qid)[0]['type'] == 'error'
    assert counter.count == 1


@pytest.mark.parametrize('method', ['cancel', 'stop'])
def test_cancel_save_failure_preserves_checkpoint_for_retry(env, method):
    script = Script(root=[[text('progress'), rejected()]])
    events, _ = env.start(script)
    qid = question(events)['id']
    action = (lambda: engine.cancel_pending(qid, env.store)) if method == 'cancel' else (lambda: env.resume(qid, 'stop'))
    with env.monkeypatch.context() as patch:
        def fail(*args, **kwargs):
            raise OSError('disk unavailable')
        patch.setattr(env.store, 'save_messages', fail)
        with pytest.raises(OSError, match='disk unavailable'):
            action()
    assert env.pending.contains(qid)
    action()
    assert env.pending.size() == 0
    assert env.store.messages[-1]['content'] == 'progress'
    assert script.counts['root'] == 1


def test_claim_excludes_take_cancel_and_duplicate_answer_until_release(env):
    events, _ = env.start(Script(root=[[rejected()], done('resumed')]))
    qid = question(events)['id']
    token, checkpoint = env.pending.claim(qid)
    assert env.pending.claim(qid) is None
    assert env.pending.take(qid) is None
    assert env.pending.pop(qid) is None
    with pytest.raises(RuntimeError, match='正在恢复'):
        engine.cancel_pending(qid, env.store)
    assert env.resume(qid)[0]['type'] == 'error'
    env.pending.release(qid, object())
    assert env.pending.claim(qid) is None
    env.pending.release(qid, token)
    assert env.pending.get(qid) is checkpoint
    env.resume(qid)
    assert env.pending.size() == 0


def _runtime_pending(env):
    script = Script(root=[[text('prefix'), rejected()], done('tail')])
    env.monkeypatch.setattr(engine, 'stream_completions', script)
    runtime = RunManager(max_workers=1, pending_probe=env.pending.contains,
                         pending_drop=lambda qid: engine.cancel_pending(qid, env.store))
    seq = MessageSeq()
    seq.system('root')
    seq.user('task')
    run, error = runtime.submit('cid', lambda run: engine.run_agent(
        seq, env.prompt, 'offline', role='test', conversation_store=env.store,
        conversation_id='cid', cancel_event=run.cancel), initial_messages=seq.to_list())
    assert not error
    _await(run, 'waiting_input')
    return runtime, run, script


@pytest.mark.parametrize('failure', ['prepare', 'factory', 'context', 'submit'])
def test_runtime_preparation_failures_restore_answerable_card(env, failure):
    runtime, waiting, script = _runtime_pending(env)
    qid = waiting.pending_qid
    def resume(run):
        yield {'type': 'question_answered', 'id': qid, 'answer': 'retry'}
        yield from engine.resume_agent(qid, 'retry', env.reg, env.store, cancel_event=run.cancel)
    def fail(*args, **kwargs):
        raise ValueError('preparation unavailable')
    try:
        with env.monkeypatch.context() as patch:
            factory = resume
            if failure == 'prepare':
                patch.setattr(engine, 'prepare_prompt', fail)
            elif failure == 'factory':
                factory = fail
            elif failure == 'context':
                patch.setattr(runtime, '_context_factory', fail)
            else:
                patch.setattr(runtime._executor, 'submit', fail)
            run, error = runtime.submit('cid', factory, kind='answer', resume_qid=qid)
            if failure == 'submit':
                assert run is None and error
                run = waiting
            else:
                assert not error
                _await(run, 'waiting_input')
        assert env.pending.contains(qid)
        assert run.pending_qid == qid
        assert run.pending_question['id'] == qid
        assert runtime.status('cid')['run']['pending']['id'] == qid
        assert not run.cancel.is_set()
        if failure != 'submit':
            # _finalize 置状态后才发布卡片，先等待 worker 退出以免读事件竞态。
            runtime._executor.submit(lambda: None).result(timeout=5)
            replay = list(runtime.subscribe('cid', since=run.first_seq, stop_on_waiting=True, ping=False))
            assert any(e.get('type') == 'question' and e.get('id') == qid for e in replay)
        resumed, error = runtime.submit('cid', resume, kind='answer', resume_qid=qid)
        assert not error
        _await(resumed, 'done')
        assert script.counts['root'] == 2
        assert not env.pending.contains(qid)
    finally:
        runtime.shutdown(wait=True)


def test_runtime_cancel_save_failure_remains_waiting_and_reports_failure(env):
    runtime, run, script = _runtime_pending(env)
    qid = run.pending_qid
    try:
        with env.monkeypatch.context() as patch:
            def fail(*args, **kwargs):
                raise OSError('disk offline')
            patch.setattr(env.store, 'save_messages', fail)
            ok, error = runtime.cancel('cid')
            assert not ok and 'disk offline' in error
        assert run.status == 'waiting_input'
        assert run.pending_qid == qid and run.pending_question['id'] == qid
        assert not run.cancel.is_set() and env.pending.contains(qid)
        assert runtime.cancel('cid') == (True, None)
        assert run.status == 'cancelled' and env.pending.size() == 0
        assert script.counts['root'] == 1
    finally:
        runtime.shutdown(wait=True)


@pytest.mark.parametrize('manual', [False, True])
@pytest.mark.parametrize('tool_tail', [False, True])
def test_responses_continuation_replays_full_content_and_only_complete_tools(env, manual, tool_tail):
    from client import _responses_input
    from reasoning_state import compatible, origin_for
    origin = origin_for({'id': 'offline', 'api_model': 'offline-upstream',
                         'source_id': 7, 'reasoning_revision': 'revision-1'})
    assert compatible(origin, origin)  # 必须真正命中 raw_items 快速回放分支
    counter = CountingTool()
    raw = [{'type': 'message', 'id': 'msg_tail', 'role': 'assistant', 'status': 'completed',
            'content': [{'type': 'output_text', 'text': 'tail', 'annotations': []}]}]
    finish = 'stop'
    tail = [text('tail')]
    if tool_tail:
        finish = 'tool_calls'
        tail.extend(tools(('complete', counter.name, {}))[:-1])
        raw.append({'type': 'function_call', 'id': 'fc_tail', 'call_id': 'complete',
                    'name': counter.name, 'arguments': '{}', 'status': 'completed'})
    script = Script(root=[[
        {'type': '_response_origin', 'origin': origin}, text('prefix'),
        {'type': 'tool', 'id': 'partial', 'index': 0, 'name': counter.name,
         'content': '{', 'new': True},
        rejected() if manual else ModelAPIError('busy', status=503),
    ], [
        {'type': '_response_origin', 'origin': origin}, *tail,
        {'type': '_response_items', 'items': raw}, {'type': 'finish', 'content': finish},
    ], *([done('final')] if tool_tail else [])])
    events, _ = env.start(script, Prompt(tools=[counter]))
    if manual:
        env.resume(question(events)['id'])
    seq = engine._restore_messages(env.store.messages)
    view = _responses_input(seq, target_origin=origin)
    assistants = [m['content'] for m in view if m.get('role') == 'assistant']
    assert assistants.count('prefixtail') == 1
    assert 'prefix' not in assistants and 'tail' not in assistants
    calls = [m for m in view if m.get('type') == 'function_call']
    assert [m['call_id'] for m in calls] == (['complete'] if tool_tail else [])
    assert counter.count == int(tool_tail)
    # 若有工具后续请求，验证真实传给适配器的历史，而不只检查最终数据库。
    if tool_tail:
        request = engine._restore_messages(script.requests[-1][1])
        replay = _responses_input(request, target_origin=origin)
        assert any(m.get('content') == 'prefixtail' for m in replay)


@pytest.mark.parametrize('known_usage', [False, True])
def test_close_resumed_partial_records_one_new_invocation(env, known_usage):
    tail = [text('tail')]
    if known_usage:
        tail.insert(0, {'type': 'usage', 'usage': {'completion_tokens': 2, 'total_tokens': 2}})
    script = Script(root=[[text('prefix'), rejected()], tail])
    events, _ = env.start(script)
    qid = question(events)['id']
    assert len(env.store.usage) == 1
    source = engine.resume_agent(qid, 'retry', env.reg, env.store)
    for event in source:
        if event.get('type') == 'content':
            source.close()
            source.close()
            break
    assert len(env.store.usage) == 2
    assert len({u['invocation_id'] for u in env.store.usage}) == 2
    assert ('reason' in env.store.usage[-1]) is (not known_usage)
    assert env.store.messages[-1]['content'] == 'prefixtail'
    assert env.pending.size() == 0


def test_cancel_before_adapter_request_does_not_add_unknown_usage(env):
    def cancel_before_http():
        yield {'type': '_response_origin', 'origin': {'source_id': 'metadata-only'}}
        raise engine.RunCancelled('before HTTP')
    events, _ = env.start(Script(root=[[rejected()], cancel_before_http]))
    env.resume(question(events)['id'])
    assert len(env.store.usage) == 1


def test_run_cancelled_after_resumed_content_records_unknown_once(env):
    events, _ = env.start(Script(root=[[rejected()], [text('work'), engine.RunCancelled('cancelled')]]))
    env.resume(question(events)['id'])
    assert len(env.store.usage) == 2
    assert 'reason' in env.store.usage[-1]
    assert len({u['invocation_id'] for u in env.store.usage}) == 2


def test_close_after_unknown_usage_does_not_record_it_again(env):
    events, _ = env.start(Script(root=[[rejected()], done('tail')]))
    source = engine.resume_agent(question(events)['id'], 'retry', env.reg, env.store)
    for event in source:
        if event.get('type') == 'usage':
            source.close()
            break
    assert len(env.store.usage) == 2


def test_child_deleted_model_is_checked_before_consumption(env):
    script = Script(**{'root': [tools(sub('a', 'A')), done('parent')],
                       'child:A': [[rejected()], done('child')]})
    events, _ = env.start(script)
    qid = question(events)['id']
    meta = env.pending.get(qid)['subagent']
    with env.monkeypatch.context() as patch:
        patch.setitem(meta, 'model', 'deleted')
        def config(model):
            if model == 'deleted':
                raise ValueError('deleted model')
            return {'id': model}
        patch.setattr(engine, 'model_config', config)
        with pytest.raises(ValueError, match='deleted model'):
            env.resume(qid)
    assert env.pending.contains(qid)
    assert script.counts == {'root': 1, 'child:A': 1}
    env.resume(qid)
    assert script.counts == {'root': 2, 'child:A': 2}


def test_parallel_cancel_save_failure_does_not_lose_child_checkpoints(env):
    barrier = threading.Barrier(2)
    script = Script(**{
        'root': [tools(sub('a', 'A', 'read'), sub('b', 'B', 'read')), done('parent')],
        'child:A': [_barrier_events(barrier, [text('A'), rejected()]), done('tailA')],
        'child:B': [_barrier_events(barrier, [text('B'), rejected()]), done('tailB')],
    })
    events, _ = env.start(script)
    qid = question(events)['id']
    with env.monkeypatch.context() as patch:
        def fail(*args, **kwargs):
            raise OSError('disk unavailable')
        patch.setattr(env.store, 'save_messages', fail)
        with pytest.raises(OSError):
            engine.cancel_pending(qid, env.store)
    second = question(env.resume(qid))['id']
    env.resume(second)
    records = [json.loads(m['content']) for m in env.store.messages if m['role'] == 'subagent']
    assert [r['result'] for r in records] == ['AtailA', 'BtailB']
    assert all(not r['aborted'] for r in records)
    assert script.counts == {'root': 2, 'child:A': 2, 'child:B': 2}


def test_concurrent_resume_claim_blocks_cancel_and_duplicate_execution(env):
    script = Script(root=[[rejected()], done('only once')])
    events, _ = env.start(script)
    qid = question(events)['id']
    entered, release = threading.Event(), threading.Event()
    results, errors = [], []
    def prepare(prompt, *args, **kwargs):
        entered.set()
        assert release.wait(timeout=5)
        return prompt
    def worker():
        try:
            results.extend(env.resume(qid))
        except BaseException as exc:
            errors.append(exc)
    with env.monkeypatch.context() as patch:
        patch.setattr(engine, 'prepare_prompt', prepare)
        thread = threading.Thread(target=worker)
        thread.start()
        try:
            assert entered.wait(timeout=5)
            assert env.resume(qid)[0]['type'] == 'error'
            with pytest.raises(RuntimeError, match='正在恢复'):
                engine.cancel_pending(qid, env.store)
        finally:
            release.set()
            thread.join(timeout=5)
        assert not thread.is_alive() and not errors
    assert script.counts['root'] == 2
    assert any(e.get('content') == 'only once' for e in results)
    assert env.pending.size() == 0


def test_cancel_during_preparation_never_starts_resume_request(env):
    script = Script(root=[[text('prefix'), rejected()]])
    events, _ = env.start(script)
    cancel = threading.Event()
    def prepare(prompt, *args, **kwargs):
        cancel.set()
        return prompt
    env.monkeypatch.setattr(engine, 'prepare_prompt', prepare)
    env.resume(question(events)['id'], cancel=cancel)
    assert env.pending.size() == 0 and script.counts['root'] == 1
    assert env.store.messages[-1]['content'] == 'prefix'


def test_runtime_execution_error_clears_old_question_without_reopening(env):
    runtime, waiting, script = _runtime_pending(env)
    qid = waiting.pending_qid
    script.scripts['root'].clear()
    script.scripts['root'].append([ValueError('after execution boundary')])
    try:
        run, error = runtime.submit('cid', lambda run: engine.resume_agent(
            qid, 'retry', env.reg, env.store, cancel_event=run.cancel),
            kind='answer', resume_qid=qid)
        assert not error
        _await(run, 'failed')
        assert run.pending_qid is None and run.pending_question is None
        assert not env.pending.contains(qid)
        assert runtime.submit('cid', lambda run: iter(()), kind='answer', resume_qid=qid)[1]
    finally:
        runtime.shutdown(wait=True)


def test_completed_response_without_continuation_keeps_raw_items(env):
    from reasoning_state import origin_for
    origin = origin_for({'id': 'offline', 'api_model': 'upstream',
                         'source_id': 7, 'reasoning_revision': 'revision-1'})
    raw = [{'type': 'message', 'id': 'msg', 'role': 'assistant',
            'content': [{'type': 'output_text', 'text': 'whole', 'annotations': []}]}]
    env.start(Script(root=[[
        {'type': '_response_origin', 'origin': origin}, text('whole'),
        {'type': '_response_items', 'items': raw}, {'type': 'finish', 'content': 'stop'},
    ]]))
    assert env.store.messages[-1]['response_items'] == raw


def test_cancel_at_first_upstream_tick_records_unknown_request(env):
    cancel = threading.Event()
    def upstream():
        cancel.set()
        yield {'type': '_tick'}
    events, _ = env.start(Script(root=[[rejected()], upstream]))
    env.resume(question(events)['id'], cancel=cancel)
    assert len(env.store.usage) == 2
    assert 'reason' in env.store.usage[-1]


def test_runtime_stop_save_failure_restores_same_card_and_can_retry_stop(env):
    runtime, waiting, script = _runtime_pending(env)
    qid = waiting.pending_qid
    def stop(run):
        yield {'type': 'question_answered', 'id': qid, 'answer': 'stop'}
        yield from engine.resume_agent(qid, 'stop', env.reg, env.store, cancel_event=run.cancel)
    try:
        with env.monkeypatch.context() as patch:
            def fail(*args, **kwargs):
                raise OSError('stop save unavailable')
            patch.setattr(env.store, 'save_messages', fail)
            run, error = runtime.submit('cid', stop, kind='answer', resume_qid=qid)
            assert not error
            _await(run, 'waiting_input')
            runtime._executor.submit(lambda: None).result(timeout=5)
        assert env.pending.contains(qid)
        assert run.pending_question['id'] == qid and not run.cancel.is_set()
        assert 'stop save unavailable' in run.error
        stopped, error = runtime.submit('cid', stop, kind='answer', resume_qid=qid)
        assert not error
        _await(stopped, 'cancelled')
        assert env.pending.size() == 0
        assert script.counts['root'] == 1
    finally:
        runtime.shutdown(wait=True)


@pytest.mark.parametrize('probe_result', [False, 'raises'])
def test_orphan_resume_is_opt_in_and_pending_probe_fails_closed(env, probe_result):
    env.pending.put('orphan', {'conversation_id': 'cid'})
    runtime = RunManager(pending_probe=env.pending.contains)
    calls = []
    def factory(run):
        calls.append(run.id)
        return iter(())
    def probe(qid):
        if probe_result == 'raises':
            raise RuntimeError('pending unavailable')
        return probe_result
    try:
        assert runtime.submit('cid', factory, kind='answer', resume_qid='orphan')[0] is None
        env.monkeypatch.setattr(runtime, '_pending_probe', probe)
        run, error = runtime.submit('cid', factory, kind='answer', resume_qid='orphan',
                                    allow_orphan_resume=True)
        assert run is None and error
        assert not calls and runtime.status('cid')['status'] == 'idle'
        assert env.pending.contains('orphan')
    finally:
        runtime.shutdown(wait=True)


def _answer_app(env, runtime):
    app = Flask(__name__)
    app.register_blueprint(api.bp, url_prefix='/api')
    app.config.update(PROMPT_REGISTRY=env.reg, CONVERSATION_STORE=env.store,
                      SKILL_CATALOG=None, RUN_MANAGER=runtime, RUNTIME_V1_ENABLED=True)
    # 此处只测生产 answer 路由；真实认证链由 test_auth_integration 覆盖。
    env.monkeypatch.setattr(api, '_authenticated_mode', lambda: True)
    return app


@pytest.mark.parametrize('cid', ['cid', None], ids=['historical-cid', 'legacy-no-cid'])
@pytest.mark.parametrize('failure', ['prepare', 'factory', 'context', 'submit'])
def test_orphan_answer_api_preparation_failure_preserves_card_and_can_retry(env, cid, failure):
    script = Script(root=[[text('prefix'), rejected()], done('tail')])
    events, _ = env.start(script)
    card = question(events)
    qid = card['id']
    env.pending.get(qid)['conversation_id'] = cid
    runtime = RunManager(max_workers=1, pending_probe=env.pending.contains)
    app = _answer_app(env, runtime)
    key = cid or ('ephemeral-answer-' + qid)
    payload = {'question_id': qid, 'answer': 'retry', 'stream': False}
    def fail(*args, **kwargs):
        raise ValueError('orphan preparation unavailable')
    try:
        assert runtime.status(key)['status'] == 'idle'
        with env.monkeypatch.context() as patch:
            if failure == 'prepare':
                patch.setattr(engine, 'prepare_prompt', fail)
            elif failure == 'factory':
                patch.setattr(api, 'resume_agent', fail)
            elif failure == 'context':
                patch.setattr(runtime, '_context_factory', fail)
            else:
                patch.setattr(runtime._executor, 'submit', fail)
            with app.test_client() as client:
                response = client.post('/api/answer', json=payload)
            assert response.status_code == (409 if failure == 'submit' else 202)
            run = runtime._runs[key]
            _await(run, 'waiting_input')
        runtime._executor.submit(lambda: None).result(timeout=5)
        assert run.pending_qid == qid and run.pending_question == card
        assert runtime.status(key)['run']['pending'] == card
        assert env.pending.contains(qid) and script.counts['root'] == 1
        replay = list(runtime.subscribe(key, since=run.first_seq, stop_on_waiting=True, ping=False))
        assert any(e.get('type') == 'question' and e.get('id') == qid for e in replay)
        assert replay[-1]['type'] == 'run_wait' and replay[-1]['pending']['id'] == qid
        with app.test_client() as client:
            assert client.post('/api/answer', json=payload).status_code == 202
        _await(runtime._runs[key], 'done')
        assert not env.pending.contains(qid) and script.counts['root'] == 2
        with app.test_client() as client:
            assert client.post('/api/answer', json=payload).status_code == 409
    finally:
        runtime.shutdown(wait=True)


def test_orphan_without_saved_event_keeps_generic_answerable_card(env):
    env.pending.put('legacy', {'conversation_id': None})
    runtime = RunManager(max_workers=1, pending_probe=env.pending.contains)
    def fail(run):
        raise ValueError('legacy preparation failed')
    try:
        run, error = runtime.submit('legacy-key', fail, kind='answer', resume_qid='legacy',
                                    allow_orphan_resume=True)
        assert not error
        _await(run, 'waiting_input')
        assert run.pending_question['id'] == 'legacy'
        assert run.pending_question['type'] == 'question'
        assert run.pending_question['question']
        assert runtime.conversation_for_pending('legacy') == 'legacy-key'
    finally:
        runtime.shutdown(wait=True)


@pytest.mark.parametrize('cancel', [False, True])
def test_no_cid_concurrent_orphan_answers_share_run_and_pending_claim(env, cancel):
    script = Script(root=[[rejected()], done('once')])
    events, _ = env.start(script)
    qid = question(events)['id']
    env.pending.get(qid)['conversation_id'] = None
    runtime = RunManager(max_workers=2, pending_probe=env.pending.contains,
                         pending_drop=lambda q: engine.cancel_pending(q, env.store))
    app = _answer_app(env, runtime)
    entered, release = threading.Event(), threading.Event()
    barrier = threading.Barrier(2)
    results, errors = [], []
    original_submit = runtime.submit
    def simultaneous_submit(*args, **kwargs):
        # 强制两个 HTTP 请求都已读取相同 pending / 找不到现存 Run。
        barrier.wait(timeout=5)
        return original_submit(*args, **kwargs)
    def prepare(prompt, *args, **kwargs):
        entered.set()
        assert release.wait(timeout=5)
        return prompt
    payload = {'question_id': qid, 'answer': 'retry', 'stream': False}
    def post():
        try:
            with app.test_client() as client:
                results.append(client.post('/api/answer', json=payload).status_code)
        except BaseException as exc:
            errors.append(exc)
    threads = [threading.Thread(target=post) for _ in range(2)]
    try:
        with env.monkeypatch.context() as patch:
            patch.setattr(runtime, 'submit', simultaneous_submit)
            patch.setattr(engine, 'prepare_prompt', prepare)
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5)
                assert not thread.is_alive()
            assert not errors and sorted(results) == [202, 409]
            assert entered.wait(timeout=5)
            assert env.pending.claim(qid) is None  # 真实 resume_agent 已独占认领
            key = runtime.conversation_for_pending(qid)
            assert key == 'ephemeral-answer-' + qid
            assert len(runtime._runs) == 1
            # 改用另一个临时键也不能把同一 qid 当作 orphan 二次提交。
            assert original_submit('other-key', lambda run: iter(()), kind='answer',
                                   resume_qid=qid, allow_orphan_resume=True)[0] is None
            if cancel:
                assert runtime.cancel(key) == (True, None)
            patch.setattr(runtime, 'submit', original_submit)
            with app.test_client() as client:
                assert client.post('/api/answer', json=payload).status_code == 409
            release.set()
            _await(runtime._runs[key], 'cancelled' if cancel else 'done')
        assert script.counts['root'] == (1 if cancel else 2)
        assert not env.pending.contains(qid)
        with app.test_client() as client:
            assert client.post('/api/answer', json=payload).status_code == 409
    finally:
        release.set()
        for thread in threads:
            if thread.ident is not None:
                thread.join(timeout=5)
        runtime.shutdown(wait=True)


def overload_retry_error():
    return ModelStreamIncomplete('upstream overload', protocol='responses', retry_after=327,
                                 detail={'code': 'server_is_overloaded'})


def test_engine_uses_full_stream_hint_without_exponential_backoff(env):
    waits = []
    env.monkeypatch.setattr(engine.model_retry, 'sleep_for_retry', lambda delay, cancel: waits.append(delay))
    events, _ = env.start(Script(root=[[overload_retry_error()], done()]))
    retry = next(item for item in events if item['type'] == 'retry')
    started = next(item for item in events if item['type'] == 'retry_start')
    assert retry['delay'] == 327 and waits == [327]
    assert started['retry_id'] == retry['retry_id']


@pytest.mark.parametrize('cancel', [False, True])
def test_retry_http_wakes_only_the_current_wait(env, cancel):
    # 保留真实等待逻辑；模拟 327 秒的上游提示，无需实际等待它过期。
    def interruptible_wait(delay, event):
        assert delay == 327 and event is not None
        if event.wait(5):
            raise engine.RunCancelled('cancelled')
        assert event.wake.is_set(), 'retry did not receive early wakeup'

    env.monkeypatch.setattr(engine.model_retry, 'sleep_for_retry', interruptible_wait)
    script = Script(root=[[overload_retry_error()], done()])
    env.monkeypatch.setattr(engine, 'stream_completions', script)
    runtime = RunManager(max_workers=1)
    app = _answer_app(env, runtime)
    seq = MessageSeq()
    seq.system(env.prompt.build())
    seq.user('offline')

    def start(run):
        yield from engine.run_agent(seq, env.prompt, 'offline', role='test', conversation_store=env.store,
                                    conversation_id='cid', cancel_event=run.cancel)

    try:
        run, error = runtime.submit('cid', start, initial_messages=seq.to_list())
        assert not error
        with app.test_client() as client:
            events = runtime.subscribe('cid', since=run.first_seq)
            try:
                retry = next(item for item in events if item['type'] == 'retry')
            finally:
                events.close()
            assert retry['can_retry_now'] and script.counts['root'] == 1
            payload = {'retry_id': retry['retry_id']}
            url = '/api/conversations/cid/retry-now'
            assert client.post(url, json={'retry_id': '0' * 32}).status_code == 409
            if cancel:
                assert runtime.cancel('cid') == (True, None)
                assert client.post(url, json=payload).status_code == 409
            else:
                assert client.post(url, json=payload).status_code == 202
                assert client.post(url, json=payload).status_code == 409
        _await(run, 'cancelled' if cancel else 'done')
        assert script.counts['root'] == (1 if cancel else 2)
    finally:
        runtime.shutdown(wait=True)
