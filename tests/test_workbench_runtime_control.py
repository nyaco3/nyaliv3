"""Workbench child controls: real worker/parallel threads + HTTP + temporary SQLite.

Every upstream is a scripted generator; requests is forbidden. No production store,
OS process control, server shutdown, or paid model invocation is involved.
"""
from collections import Counter, deque
from copy import deepcopy
import json
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
import requests

import client
from message import MessageSeq
from model_sources import ModelSourceStore, use_model_source_store
from prompt.base_prompt import ScenarioPrompt
from reasoning_state import origin_for
from server import api, engine
from server.app import create_app
from server.conversations import ConversationStore
from server.pending import PendingQuestionStore
from server.registry import PromptRegistry
from server.runtime.children import ChildRegistry, ChildRun, use_children
from server.settings import SettingsStore, use_settings_store
from tools import SubagentTool, Tool


class Prompt(ScenarioPrompt):
    enable_subagent = False
    enable_read_image = False
    enable_image_generation = False
    enable_document_conversion = False
    enable_browser = False
    enable_visualization = False
    enable_context_fold = False

    def __init__(self, tag='root', tools=()):
        self.tag = tag
        self.tools = list(tools)

    def build(self, **kwargs):
        return self.tag


class CounterTool(Tool):
    name = 'runtime_counter'
    description = 'offline side-effect counter'
    parameters = {}
    read_only = True

    def __init__(self):
        self.count = 0
        self.gate = None

    def execute(self, **kwargs):
        self.count += 1
        if self.gate:
            self.gate.block()
        return 'COMPLETED_TOOL_RESULT'


class ConfirmTool(CounterTool):
    name = 'runtime_confirm'
    web_interactive = True
    confirm_interactive = True

    def confirm_payload(self, args):
        return {}

    def resume_execute(self, answer, **kwargs):
        if answer == '允许':
            self.count += 1
        return 'CONFIRM:' + answer


class Gate:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def block(self):
        self.entered.set()
        assert self.release.wait(8), 'offline test gate timed out'

    def stream(self):
        self.block()
        yield {'type': '_tick'}


def text(value):
    return {'type': 'content', 'content': value}


def usage():
    return {'type': 'usage', 'usage': {'prompt_tokens': 100, 'completion_tokens': 10,
                                      'total_tokens': 110}}


def done(value='DONE'):
    return [text(value), usage(), {'type': 'finish', 'content': 'stop'}]


def calls(*items):
    return [*[
        {'type': 'tool', 'id': cid, 'index': i, 'name': name,
         'content': json.dumps(args), 'new': True}
        for i, (cid, name, args) in enumerate(items)
    ], usage(), {'type': 'finish', 'content': 'tool_calls'}]


def sub(cid, task, kind='work', *, parallel=None):
    args = {'type': kind, 'task': task}
    if parallel is not None:
        args['parallel'] = parallel
    return cid, 'subagent', args


class Script:
    def __init__(self, **scripts):
        self.scripts = {key: deque(value) for key, value in scripts.items()}
        self.requests = []
        self.counts = Counter()
        self.lock = threading.Lock()

    def __call__(self, seq, **kwargs):
        tag = seq.to_list()[0]['content']
        model = kwargs['model']
        with self.lock:
            self.counts[tag] += 1
            assert self.scripts.get(tag), f'unexpected request: {tag}/{model}'
            events = self.scripts[tag].popleft()
            self.requests.append({
                'tag': tag, 'model': model, 'effort': kwargs['effort'],
                'raw': deepcopy(seq.to_list(include_tool_results=True)),
                'view': deepcopy(client._responses_input(seq, target_origin=origin_for(engine.model_config(model)))),
            })
        if callable(events):
            events = events()
        for item in events:
            if isinstance(item, BaseException):
                raise item
            yield item


def eventually(predicate, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.005)
    raise AssertionError('condition timed out')


@pytest.fixture
def env(tmp_path, monkeypatch):
    def forbidden(*a, **kw):
        raise AssertionError('network/unscripted model forbidden')
    monkeypatch.setattr(requests.sessions.Session, 'request', forbidden)
    monkeypatch.setattr(engine, 'stream_completions', forbidden)
    pending = PendingQuestionStore()
    monkeypatch.setattr(engine, 'pending_store', pending)
    monkeypatch.setattr(api, 'pending_store', pending)
    store = ConversationStore(tmp_path / 'conversations.sqlite3')
    models = ModelSourceStore(tmp_path / 'models.sqlite3')
    settings = SettingsStore(tmp_path / 'settings.sqlite3')
    for name, rate in [('old', 1), ('new', 9)]:
        models.create({'id': name, 'api_model': name, 'display_name': name,
                       'endpoint': 'https://offline.invalid/v1', 'api_type': 'responses',
                       'api_key': '', 'context': 4096,
                       'price': {'hit': rate, 'miss': rate, 'out': rate, 'write': rate}})
    counter, confirm = CounterTool(), ConfirmTool()
    prompt = Prompt(tools=[SubagentTool(), counter, confirm])
    registry = PromptRegistry()
    registry.register('runtime-test', lambda: prompt)
    monkeypatch.setattr(engine, 'prepare_prompt', lambda p, *a, **kw: p)
    monkeypatch.setattr(engine, 'make_subagent_prompt',
                        lambda p, task, *a, **kw: Prompt('child:' + task, p.tools))
    monkeypatch.setenv('NYALIV3_PARALLEL_TOOLS', '2')
    skills = tmp_path / 'skills'
    skills.mkdir()
    app = create_app(registry=registry, conversation_store=store, model_source_store=models,
                     settings_store=settings, skill_root=str(skills), start_runtime=False,
                     auth_config={'mode': 'local', 'origins': ['http://localhost'],
                                  'key_file': str(tmp_path / 'keys.json'),
                                  'state_file': str(tmp_path / 'auth.sqlite3')})
    app.config['TESTING'] = True
    store.title_generator = None
    http = app.test_client()
    http.environ_base['HTTP_X_NYALIV3_CLIENT'] = 'native'
    runtime = app.config['RUN_MANAGER']
    conv = store.create('runtime-test', 'old', 'high', True, cwd=str(tmp_path))
    cid = conv['id']
    gates = []

    def gate():
        value = Gate()
        gates.append(value)
        return value

    def start(script):
        monkeypatch.setattr(engine, 'stream_completions', script)
        seq = MessageSeq()
        seq.system(prompt.build())
        seq.user('ROOT_TASK')
        run, error = runtime.submit(cid, lambda run: engine.run_agent(
            seq, prompt, 'old', role='runtime-test', conversation_store=store,
            conversation_id=cid, cancel_event=run.cancel), initial_messages=seq.to_list()[1:])
        assert not error
        return run, seq

    def events():
        data = runtime.status(cid, include_recovery=True)
        return ((data.get('run') or {}).get('recovery') or {}).get('events', [])

    def child(task):
        return eventually(lambda: next((e['id'] for e in events()
                                        if e.get('state') == 'start' and e.get('task') == task), None))

    def control(sid, action='switch_model', **kw):
        return http.post(f'/api/conversations/{cid}/subagents/{sid}/control',
                         json={'action': action, **kw})

    with app.app_context(), use_model_source_store(models), use_settings_store(settings):
        yield SimpleNamespace(app=app, http=http, runtime=runtime, cid=cid, store=store,
                              models=models, pending=pending, prompt=prompt, registry=registry,
                              counter=counter, confirm=confirm, gate=gate, start=start,
                              events=events, child=child, control=control)
    # Only this fixture's isolated executor is joined, never the live service.
    if runtime.is_busy(cid):
        runtime.cancel(cid)
    for value in gates:
        value.release.set()
    runtime.shutdown(wait=True)
    store._engine.dispose()
    settings._engine.dispose()


def chat_payload(env, *, history_revision=None, operation='append', **kwargs):
    if history_revision is None:
        history_revision = env.store.get(env.cid)['history_revision']
    return {
        'conversation_id': env.cid, 'model': 'old', 'operation': operation,
        'expected_history_revision': history_revision, 'client_turn_id': str(uuid4()),
        **kwargs,
    }

def test_early_append_is_not_injected_before_first_tool_result(env, monkeypatch):
    gate = env.gate()
    save = env.store.save_messages

    def first_write(cid, messages):
        if not gate.entered.is_set():
            gate.block()
        return save(cid, messages)

    monkeypatch.setattr(env.store, 'save_messages', first_write)
    script = Script(root=[calls(('first', 'runtime_counter', {})), done()])
    run, _ = env.start(script)
    assert gate.entered.wait(5)
    response = env.http.post(f'/api/conversations/{env.cid}/run/messages', json={
        'root_run_id': run.id, 'client_message_id': 'early', 'content': '补充内容',
    })
    assert response.status_code == 202
    gate.release.set()
    eventually(lambda: env.runtime.status(env.cid)['status'] == 'done')
    assert script.requests[0]['raw'][-1]['content'] == 'ROOT_TASK'
    result, extra = script.requests[1]['raw'][-2:]
    assert result['role'] == 'tool' and result['tool_call_id'] == 'first'
    assert extra['role'] == 'user' and extra['content'] == '补充内容'


@pytest.mark.parametrize('round_limit', [None, 1], ids=['continues', 'no-round-budget'])
def test_run_message_after_text_stop_is_sent_in_the_next_model_request(env, monkeypatch, round_limit):
    gate = env.gate()

    def first():
        yield from gate.stream()
        yield from done('initial response')

    script = Script(root=[first, *([done('continued response')] if round_limit is None else [])])
    monkeypatch.setattr(engine, 'stream_completions', script)
    env.app.config.update(RUNTIME_V1_ENABLED=True, MAX_ROUNDS=round_limit)
    response = env.http.post('/api/chat', json=chat_payload(env, content='ROOT_TASK', follow=True), buffered=False)
    assert response.status_code == 200
    run_id = response.headers['X-Run-Id']
    response.close()
    assert gate.entered.wait(5)
    busy = env.http.post('/api/chat', json=chat_payload(env, content='must not start a competing turn'))
    assert busy.status_code == 409 and busy.json['code'] == 'run_busy'

    url = f'/api/conversations/{env.cid}/run/messages'
    payload = {'root_run_id': run_id, 'client_message_id': 'append-1',
               'content': 'follow-up'}
    assert env.http.post(url, json=payload).status_code == 202
    assert env.http.post(url, json=payload).status_code == 202
    gate.release.set()
    eventually(lambda: env.runtime.status(env.cid)['status'] == 'done')

    if round_limit is not None:
        assert len(script.requests) == 1
        events = env.events()
        assert not any(e['type'] in ('user_message_appended', 'error') for e in events)
        assert [(e['type'], e.get('client_message_id'), e.get('content')) for e in events[-2:]] == [
            ('user_message_unapplied', 'append-1', 'follow-up'), ('run_end', None, None),
        ]
        return
    assert len(script.requests) == 2
    assert [(m['role'], m['content']) for m in script.requests[1]['raw'] if m['role'] != 'system'] == [
        ('user', 'ROOT_TASK'), ('assistant', 'initial response'), ('user', 'follow-up'),
    ]
    events = env.events()
    appended = [e for e in events if e['type'] == 'user_message_appended']
    assert [(e['client_message_id'], e['content']) for e in appended] == [('append-1', 'follow-up')]
    assert appended[0]['seq'] < next(e['seq'] for e in events if e.get('round') == 2 and e['type'] == 'round_start')


def test_run_message_is_announced_only_after_commit_without_blocking_new_appends(env, monkeypatch):
    first_round, write, second_round = env.gate(), env.gate(), env.gate()

    def first():
        yield from first_round.stream()
        yield from done('initial response')

    def second():
        yield from second_round.stream()
        yield from done('second response')

    save_messages = env.store.save_messages

    def slow_save(cid, messages):
        if not write.entered.is_set() and messages[-1]['content'] == 'first follow-up':
            write.block()
        return save_messages(cid, messages)

    monkeypatch.setattr(env.store, 'save_messages', slow_save)
    script = Script(root=[first, second, done()])
    run, _ = env.start(script)
    assert first_round.entered.wait(5)
    url = f'/api/conversations/{env.cid}/run/messages'
    payload = {'root_run_id': run.id, 'client_message_id': 'first', 'content': 'first follow-up'}
    assert env.http.post(url, json=payload).status_code == 202
    first_round.release.set()
    assert write.entered.wait(5)
    assert env.store.get(env.cid)['messages'][-1]['content'] == 'ROOT_TASK'
    assert not any(e['type'] == 'user_message_appended' for e in env.events())
    assert env.http.post(url, json={**payload, 'client_message_id': 'second',
                                   'content': 'second follow-up'}).status_code == 202
    write.release.set()
    assert second_round.entered.wait(5)
    assert env.store.get(env.cid)['messages'][-1]['content'] == 'first follow-up'
    assert [e['client_message_id'] for e in env.events() if e['type'] == 'user_message_appended'] == ['first']
    assert script.requests[1]['raw'][-1]['content'] == 'first follow-up'
    second_round.release.set()
    eventually(lambda: env.runtime.status(env.cid)['status'] == 'done')
    assert script.requests[2]['raw'][-1]['content'] == 'second follow-up'
    assert [e['client_message_id'] for e in env.events() if e['type'] == 'user_message_appended'] == ['first', 'second']


@pytest.mark.parametrize('failure', ['exception', 'not-saved'])
def test_run_message_write_failure_does_not_inject_or_persist_in_finally(env, monkeypatch, failure):
    first_round, write = env.gate(), env.gate()

    def first():
        yield from first_round.stream()
        yield from done('already generated')

    save_messages = env.store.save_messages
    attempts = []

    def fail_once(cid, messages):
        attempts.append([m['content'] for m in messages])
        if len(attempts) == 2:
            write.block()
            if failure == 'exception':
                raise OSError('append write failed')
            return None
        return save_messages(cid, messages)

    monkeypatch.setattr(env.store, 'save_messages', fail_once)
    script = Script(root=[first])
    run, seq = env.start(script)
    assert first_round.entered.wait(5)
    url = f'/api/conversations/{env.cid}/run/messages'
    def enqueue(message_id):
        assert env.http.post(url, json={'root_run_id': run.id, 'client_message_id': message_id,
                                       'content': message_id}).status_code == 202

    enqueue('one')
    enqueue('two')
    first_round.release.set()
    assert write.entered.wait(5)
    enqueue('three')
    write.release.set()
    eventually(lambda: not env.runtime.is_busy(env.cid))

    stored = ['ROOT_TASK', 'already generated']
    assert attempts == [['ROOT_TASK'], [*stored, 'one', 'two'], stored]
    assert [m['content'] for m in seq.to_list() if m['role'] != 'system'] == stored
    assert [m['content'] for m in env.store.get(env.cid)['messages']] == stored
    assert len(script.requests) == 1
    events = env.events()
    assert not any(e['type'] == 'round_start' and e['round'] == 2 for e in events)
    assert [(e['type'], e['client_message_id'], e['content'])
            for e in events if e['type'].startswith('user_message_')] == [
        ('user_message_unapplied', 'one', 'one'),
        ('user_message_unapplied', 'two', 'two'),
        ('user_message_unapplied', 'three', 'three'),
    ]
    assert events[-1]['type'] == 'run_end' and events[-1]['status'] == 'failed'
    if failure == 'exception':
        assert 'append write failed' in events[-1]['error']


@pytest.mark.parametrize('child_confirmation', [False, True], ids=['main', 'child'])
def test_run_messages_wait_for_answer_and_the_full_tool_batch(env, child_confirmation):
    pending_tool = ('approval', 'runtime_confirm', {'question': 'allow action?'})
    tail = ('tail', 'runtime_counter', {})
    initial_call = pending_tool
    children = {}
    if child_confirmation:
        initial_call = sub('child-call', 'approval child')
        children['child:approval child'] = [calls(pending_tool), done('child complete')]
    script = Script(root=[calls(initial_call, tail), done('main complete')], **children)
    env.app.config['RUNTIME_V1_ENABLED'] = True
    remaining_tool = env.gate()
    env.counter.gate = remaining_tool
    original, _ = env.start(script)
    run_url = f'/api/conversations/{env.cid}/run'

    def current_run():
        return env.http.get(run_url).json['run']

    waiting = eventually(lambda: run if (run := current_run())['status'] == 'waiting_input' else None)
    qid = waiting['pending']['id']
    root_id = waiting['root_run_id']
    assert root_id == original.id
    url = run_url + '/messages'
    first = {'root_run_id': root_id, 'client_message_id': 'one', 'content': '拒绝'}
    assert env.http.post(url, json={**first, 'root_run_id': 'different-root'}).status_code == 409
    assert env.http.post(url, json=first).status_code == 202
    assert env.http.post(url, json=first).status_code == 202
    assert env.http.post(url, json={**first, 'content': 'different payload'}).status_code == 409
    assert current_run()['pending']['id'] == qid
    assert env.confirm.count == 0
    assert not any(e['type'] == 'user_message_appended' for e in env.events())

    answer = env.http.post('/api/answer', json={
        'question_id': qid, 'answer': '允许', 'stream': False,
    })
    assert answer.status_code == 202, answer.json
    assert remaining_tool.entered.wait(5)
    assert env.confirm.count == 1
    resumed = current_run()
    assert resumed['root_run_id'] == root_id
    assert resumed['run_id'] == answer.json['run_id'] != root_id
    second = {**first, 'client_message_id': 'two', 'content': ' check this too '}
    assert env.http.post(url, json={**second, 'root_run_id': resumed['run_id']}).status_code == 409
    assert env.http.post(url, json=second).status_code == 202
    assert not any(e['type'] == 'user_message_appended' for e in env.events())
    remaining_tool.release.set()
    eventually(lambda: current_run()['status'] == 'done')
    assert env.http.post(url, json={**first, 'client_message_id': 'late'}).status_code == 409

    last_request = script.requests[-1]
    raw = last_request['raw']
    assert [(m.get('tool_call_id'), m['role']) for m in raw if m['role'] == 'tool'] == [
        ('child-call' if child_confirmation else 'approval', 'tool'), ('tail', 'tool'),
    ]
    if child_confirmation:
        assert all('拒绝' not in json.dumps(r['raw'], ensure_ascii=False)
                   for r in script.requests if r['tag'].startswith('child:'))
    else:
        assert any(m.get('tool_call_id') == 'approval' and m['content'] == 'CONFIRM:允许' for m in raw)
    assert [(m['role'], m['content']) for m in raw[-2:]] == [
        ('user', '拒绝'), ('user', ' check this too '),
    ]
    view = last_request['view']
    assert [(item.get('type'), item.get('call_id')) for item in view[-4:-2]] == [
        ('function_call_output', 'child-call' if child_confirmation else 'approval'),
        ('function_call_output', 'tail'),
    ]
    assert [item['role'] for item in view[-2:]] == ['user', 'user']
    assert '拒绝' in view[-2]['content']
    assert ' check this too ' in view[-1]['content']
    events = env.events()
    appended = [e for e in events if e['type'] == 'user_message_appended']
    assert [(e['client_message_id'], e['content']) for e in appended] == [
        ('one', '拒绝'), ('two', ' check this too '),
    ]
    assert max(e['seq'] for e in events if e['type'] == 'tool_result') < appended[0]['seq']
    assert appended[-1]['seq'] < next(e['seq'] for e in events if e.get('round') == 2 and e['type'] == 'round_start')


@pytest.mark.parametrize('waiting', [False, True], ids=['streaming', 'waiting'])
def test_run_message_cancellation_reports_unapplied_without_starting_another_request(env, waiting):
    gate = env.gate()

    def first():
        yield from gate.stream()
        yield from done()

    script = Script(root=[calls(('approval', 'runtime_confirm', {})) if waiting else first])
    run, _ = env.start(script)
    if waiting:
        eventually(lambda: env.runtime.status(env.cid)['status'] == 'waiting_input')
    else:
        assert gate.entered.wait(5)
    url = f'/api/conversations/{env.cid}/run/messages'
    payload = {'root_run_id': run.id, 'client_message_id': 'queued', 'content': 'keep my text'}
    assert env.http.post(url, json=payload).status_code == 202
    assert env.http.post(f'/api/conversations/{env.cid}/cancel').status_code == 202
    assert env.http.post(url, json={**payload, 'client_message_id': 'late'}).status_code == 409
    gate.release.set()
    eventually(lambda: env.runtime.status(env.cid)['status'] == 'cancelled')

    assert len(script.requests) == 1
    events = env.events()
    assert not any(e['type'] == 'user_message_appended' for e in events)
    assert [(e['type'], e.get('client_message_id'), e.get('content')) for e in events[-2:]] == [
        ('user_message_unapplied', 'queued', 'keep my text'), ('run_end', None, None),
    ]


def test_stream_switch_full_history_no_tool_replay_opaque_and_real_prices(env):
    gate = env.gate()
    old_origin = origin_for(engine.model_config('old'))
    secret = {'type': 'reasoning', 'encrypted_content': 'OLD_OPAQUE_SECRET'}
    def partial():
        yield {'type': '_response_origin', 'origin': old_origin}
        yield {'type': '_reasoning_item', 'item': secret}
        yield text('PARTIAL_PROGRESS')
        yield usage()
        # Not a complete call: even a parseable partial argument must never execute.
        yield {'type': 'tool', 'id': 'not-finished', 'index': 0,
               'name': 'runtime_counter', 'content': '{}', 'new': True}
        yield from gate.stream()
    first = [
        {'type': '_response_origin', 'origin': old_origin},
        {'type': '_response_items', 'items': [secret, {'type': 'function_call',
          'call_id': 'count1', 'name': 'runtime_counter', 'arguments': '{}'}]},
        *calls(('count1', 'runtime_counter', {})),
    ]
    script = Script(root=[calls(sub('parent-call', 'one')), done('PARENT_DONE')],
                    **{'child:one': [first, partial, done('CONTINUED_RESULT')]})
    run, seq = env.start(script)
    assert gate.entered.wait(5)
    sid = env.child('one')
    command = {'model': 'new', 'effort': 'max'}
    response = env.control(sid, **command)
    assert response.status_code == 202
    assert response.json == {'accepted': True, 'id': sid, 'state': 'switching'}
    # The worker is still inside the old adapter: retries do not enqueue twice.
    assert env.control(sid, **command).status_code == 202
    assert env.control(sid, action='stop').status_code == 409
    checkpoint = run.children.get(sid).checkpoint
    assert any(m.get('tool_call_id') == 'count1' for m in checkpoint['messages'])
    gate.release.set()
    eventually(lambda: not run.busy)
    assert run.status == 'done', run.error
    assert env.counter.count == 1
    reqs = [r for r in script.requests if r['tag'] == 'child:one']
    assert [r['model'] for r in reqs] == ['old', 'old', 'new']
    assert reqs[-1]['effort'] == 'max'
    raw, view = reqs[-1]['raw'], reqs[-1]['view']
    assert any(m.get('tool_call_id') == 'count1' and m['content'] == 'COMPLETED_TOOL_RESULT' for m in raw)
    assert 'PARTIAL_PROGRESS' in json.dumps(view)
    assert 'not-finished' not in json.dumps(raw)
    assert 'OLD_OPAQUE_SECRET' in json.dumps(raw)  # historical originals unmodified
    assert 'OLD_OPAQUE_SECRET' not in json.dumps(view)  # target-model wire view filtered
    assert 'ROOT_TASK' in json.dumps(seq.to_list())
    records = [json.loads(m['content']) for m in seq.to_list() if m['role'] == 'subagent']
    assert len(records) == 1
    record = records[0]
    assert record['model'] == 'new' and record['effort'] == 'max'
    assert record['cost_by_model']['old']['invocations'] == 2
    assert record['cost_by_model']['new']['invocations'] == 1
    assert record['cost_by_model']['old']['cost'] == pytest.approx(0.00022)
    assert record['cost_by_model']['new']['cost'] == pytest.approx(0.00099)
    assert record['cost'] == pytest.approx(0.00121)
    assert not record['aborted']
    assert any(m.get('tool_call_id') == 'parent-call' for m in seq.to_list())
    events = env.events()
    changed = [e for e in events if e.get('state') == 'model_changed']
    assert len(changed) == 1 and changed[0]['id'] == sid
    assert changed[0]['model'] == 'new' and changed[0]['effort'] == 'max'
    assert all(e.get('model') and e.get('effort') for e in events
               if e.get('type') == 'subagent' and e.get('state') in ('start', 'done'))
    assert env.control(sid, model='old').status_code == 409


def test_work_parallel_true_overlaps_and_commits_results_in_call_order(env):
    left, right = env.gate(), env.gate()
    def paused(gate, result):
        def source():
            yield from gate.stream()
            yield from done(result)
        return source
    script = Script(root=[calls(sub('lc', 'left', parallel=True),
                                sub('rc', 'right', parallel=True)), done('PARENT_DONE')],
                    **{'child:left': [paused(left, 'LEFT_DONE')],
                       'child:right': [paused(right, 'RIGHT_DONE')]})
    run, seq = env.start(script)
    # Neither worker can finish before both have entered their model stream.
    assert left.entered.wait(5) and right.entered.wait(5)
    right_id = env.child('right')
    right.release.set()
    eventually(lambda: run.children.get(right_id).state == 'done')
    assert not left.release.is_set()
    assert not any(m.get('tool_call_id') in ('lc', 'rc') for m in seq.to_list())
    left.release.set()
    eventually(lambda: not run.busy)
    assert run.status == 'done', run.error
    replies = [m for m in seq.to_list() if m['role'] == 'tool']
    assert [(m['tool_call_id'], m['content']) for m in replies] == [
        ('lc', 'LEFT_DONE'), ('rc', 'RIGHT_DONE')]
    records = [json.loads(m['content']) for m in seq.to_list() if m['role'] == 'subagent']
    assert [record['task'] for record in records] == ['left', 'right']
    assert all(not record['aborted'] for record in records)
    assert script.counts == {'root': 2, 'child:left': 1, 'child:right': 1}


def test_read_parallel_false_is_a_two_sided_dispatch_barrier(env, monkeypatch):
    before, barrier, after = env.gate(), env.gate(), env.gate()
    before_finished, barrier_finished = threading.Event(), threading.Event()
    def paused(gate, result, finished=None):
        def source():
            yield from gate.stream()
            yield from done(result)
            if finished is not None:
                finished.set()
        return source
    execute_one = engine._execute_one_tool
    def checked_dispatch(seq, prompt, call, *args, **kwargs):
        cid = call['id']
        if cid in ('barrier-call', 'after-call'):
            finished, prior = ((before_finished, 'before-call') if cid == 'barrier-call'
                               else (barrier_finished, 'barrier-call'))
            assert finished.is_set(), f'{cid} overtook its barrier predecessor'
            # Check the actual dispatch input too: racing workers cannot pass merely
            # because the test released a Gate before their thread was scheduled.
            assert any(m.get('tool_call_id') == prior for m in seq.to_list())
        return (yield from execute_one(seq, prompt, call, *args, **kwargs))
    monkeypatch.setattr(engine, '_execute_one_tool', checked_dispatch)
    script = Script(root=[calls(sub('before-call', 'before', 'read'),
                                sub('barrier-call', 'barrier', 'read', parallel=False),
                                sub('after-call', 'after', 'read')), done()],
                    **{'child:before': [paused(before, 'BEFORE_DONE', before_finished)],
                       'child:barrier': [paused(barrier, 'BARRIER_DONE', barrier_finished)],
                       'child:after': [paused(after, 'AFTER_DONE')]})
    run, seq = env.start(script)
    assert before.entered.wait(5)
    assert not barrier.entered.is_set() and not after.entered.is_set()
    before.release.set()
    assert barrier.entered.wait(5)
    assert not after.entered.is_set()
    barrier.release.set()
    assert after.entered.wait(5)
    after.release.set()
    eventually(lambda: not run.busy)
    assert run.status == 'done', run.error
    assert [m['tool_call_id'] for m in seq.to_list() if m['role'] == 'tool'] == [
        'before-call', 'barrier-call', 'after-call']
    assert script.counts == {'root': 2, 'child:before': 1, 'child:barrier': 1, 'child:after': 1}


def test_fork_parallel_true_inherits_group_entry_history_but_commits_only_its_stage(env):
    sibling, fork = env.gate(), env.gate()
    def paused(gate, result):
        def source():
            yield from gate.stream()
            yield from done(result)
        return source
    # The first counter result is from a prior model round; the second is a serial
    # barrier in the very batch that launches the parallel sibling and fork.
    script = Script(root=[calls(('prior-call', 'runtime_counter', {})),
                          calls(('serial-call', 'runtime_counter', {}),
                                sub('sibling-call', 'sibling', 'read'),
                                sub('fork-call', 'branch', 'fork', parallel=True)),
                          paused(fork, 'FORK_RESULT'), done('PARENT_DONE')],
                    **{'child:sibling': [paused(sibling, 'SIBLING_RESULT')]})
    run, seq = env.start(script)
    assert sibling.entered.wait(5) and fork.entered.wait(5)
    parent_at_entry = deepcopy(seq.to_list(include_tool_results=True))
    # fork deliberately retains the parent's system tag, so Script routes that
    # request through root while the unrelated read uses child:sibling.
    root_requests = [r for r in script.requests if r['tag'] == 'root']
    assert len(root_requests) == 3
    branch = root_requests[-1]['raw']
    assert branch[:len(parent_at_entry)] == parent_at_entry
    assert branch[0] == {'role': 'system', 'content': 'root'}
    assert branch[1]['role'] == 'user' and branch[1]['content'] == 'ROOT_TASK'
    owner = next(m for m in branch if m.get('tool_calls') and
                 any(c['id'] == 'fork-call' for c in m['tool_calls']))
    assert [c['id'] for c in owner['tool_calls']] == ['serial-call', 'sibling-call', 'fork-call']
    for cid in ('prior-call', 'serial-call'):
        assert sum(m.get('tool_call_id') == cid and m['content'] == 'COMPLETED_TOOL_RESULT'
                   for m in branch) == 1
    assert not any(m['role'] == 'subagent' for m in branch)
    assert 'SIBLING_RESULT' not in json.dumps(branch)
    sibling_id = env.child('sibling')
    sibling.release.set()
    eventually(lambda: run.children.get(sibling_id).state == 'done')
    assert seq.to_list(include_tool_results=True) == parent_at_entry
    fork.release.set()
    eventually(lambda: not run.busy)
    assert run.status == 'done', run.error
    parent = seq.to_list(include_tool_results=True)
    assert parent[:len(parent_at_entry)] == parent_at_entry
    assert [m for m in parent if m['role'] == 'system'] == [parent_at_entry[0]]
    assert [m for m in parent if m['role'] == 'user'] == [parent_at_entry[1]]
    replies = [m for m in parent if m['role'] == 'tool']
    assert [m['tool_call_id'] for m in replies] == [
        'prior-call', 'serial-call', 'sibling-call', 'fork-call']
    assert [m['content'] for m in replies[-2:]] == ['SIBLING_RESULT', 'FORK_RESULT']
    records = [json.loads(m['content']) for m in parent if m['role'] == 'subagent']
    assert [(r['task'], r['result'], r['aborted']) for r in records] == [
        ('sibling', 'SIBLING_RESULT', False), ('branch', 'FORK_RESULT', False)]
    assert env.counter.count == 2
    assert script.counts == {'root': 4, 'child:sibling': 1}


@pytest.mark.parametrize('pending_sibling', [False, True], ids=['completed-sibling', 'queued-confirmation'])
def test_work_parallel_confirmation_resume_does_not_replay_sibling(env, pending_sibling):
    left, right = env.gate(), env.gate()
    def paused(gate, events):
        def source():
            yield from gate.stream()
            yield from events
        return source
    left_confirm = calls(('left-confirm', 'runtime_confirm', {'question': 'allow left?'}))
    right_events = (calls(('right-confirm', 'runtime_confirm', {'question': 'allow right?'}))
                    if pending_sibling else done('RIGHT_DONE'))
    script = Script(root=[calls(sub('lc', 'left', parallel=True),
                                sub('rc', 'right', parallel=True)), done('PARENT_DONE')],
                    **{'child:left': [paused(left, left_confirm), done('LEFT_DONE')],
                       'child:right': [paused(right, right_events),
                                       *([done('RIGHT_DONE')] if pending_sibling else [])]})
    first, _seq = env.start(script)
    assert left.entered.wait(5) and right.entered.wait(5)
    left_id, right_id = env.child('left'), env.child('right')
    right.release.set()
    eventually(lambda: first.children.get(right_id).state == ('pending' if pending_sibling else 'done'))
    left.release.set()
    eventually(lambda: first.status == 'waiting_input')
    assert env.confirm.count == 0, 'parallel work must not bypass human approval'
    data = env.pending.get(first.pending_qid)
    assert data['subagent']['id'] == left_id
    assert data['subagent']['call']['id'] == 'left-confirm'
    if pending_sibling:
        assert data['remaining_calls'][0]['_pending_subagent']['subagent']['id'] == right_id
    else:
        assert not data['remaining_calls']
    assert script.counts == {'root': 1, 'child:left': 1, 'child:right': 1}

    def resume(waiting):
        qid = waiting.pending_qid
        active, error = env.runtime.submit(env.cid, lambda run: engine.resume_agent(
            qid, '允许', env.registry, env.store, cancel_event=run.cancel),
            kind='answer', resume_qid=qid)
        assert not error
        return active, qid

    active, left_qid = resume(first)
    if pending_sibling:
        eventually(lambda: active.status == 'waiting_input')
        assert env.confirm.count == 1
        assert not env.pending.contains(left_qid)
        queued = env.pending.get(active.pending_qid)
        assert queued['subagent']['id'] == right_id
        assert queued['subagent']['call']['id'] == 'right-confirm'
        assert script.counts == {'root': 1, 'child:left': 2, 'child:right': 1}
        active, right_qid = resume(active)
    eventually(lambda: not active.busy)
    assert active.status == 'done', active.error
    assert active.children is first.children
    assert env.confirm.count == (2 if pending_sibling else 1)
    assert not env.pending.contains(left_qid)
    if pending_sibling:
        assert not env.pending.contains(right_qid)
    assert script.counts == {'root': 2, 'child:left': 2,
                             'child:right': 2 if pending_sibling else 1}
    messages = env.store.get(env.cid)['messages']
    for cid in ('lc', 'rc'):
        assert sum(m.get('tool_call_id') == cid for m in messages) == 1
    records = [json.loads(m['content']) for m in messages if m['role'] == 'subagent']
    assert {r['id'] for r in records} == {left_id, right_id}
    assert len(records) == 2 and all(not r['aborted'] for r in records)
    continued = next(r for r in script.requests if r['tag'] == 'child:left' and
                     any(m.get('tool_call_id') == 'left-confirm' for m in r['raw']))
    assert sum(m.get('tool_call_id') == 'left-confirm' and m['content'] == 'CONFIRM:允许'
               for m in continued['raw']) == 1
    assert 'RIGHT_DONE' not in json.dumps(continued['raw'])


def test_child_stop_isolated_from_parallel_sibling_and_parent(env):
    left, right = env.gate(), env.gate()
    def stream_left():
        yield text('LEFT_PROGRESS')
        yield from left.stream()
    def stream_right():
        yield text('RIGHT_PROGRESS')
        yield from right.stream()
        yield from done('RIGHT_DONE')
    script = Script(root=[calls(sub('left-call', 'left', 'read'), sub('right-call', 'right', 'read')),
                          done('PARENT_DONE')], **{'child:left': [stream_left], 'child:right': [stream_right]})
    run, seq = env.start(script)
    assert left.entered.wait(5) and right.entered.wait(5)
    sid, sibling = env.child('left'), env.child('right')
    assert env.control(sid, 'stop').status_code == 202
    left.release.set()
    eventually(lambda: run.children.get(sid).state == 'stopped')
    assert not run.cancel.is_set()
    assert not run.children.get(sibling).is_set()
    assert env.control(sid, 'stop').status_code == 409
    right.release.set()
    eventually(lambda: not run.busy)
    assert run.status == 'done'
    results = {json.loads(m['content'])['task']: json.loads(m['content'])
               for m in seq.to_list() if m['role'] == 'subagent'}
    assert results['left']['aborted'] and '独立停止' in results['left']['error']
    assert not results['right']['aborted']
    assert 'LEFT_PROGRESS' not in json.dumps(results['right'])
    assert 'RIGHT_PROGRESS' not in json.dumps(results['left'])
    assert {'left-call', 'right-call'} <= {m.get('tool_call_id') for m in seq.to_list()}
    assert script.counts['root'] == 2


def test_parallel_switch_checkpoints_never_cross_children(env):
    left, right = env.gate(), env.gate()
    def paused(label, gate):
        def source():
            yield text(label)
            yield from gate.stream()
            yield from done(label + '_DONE')
        return source
    script = Script(root=[calls(sub('lc', 'left', 'read'), sub('rc', 'right', 'read')), done()],
                    **{'child:left': [paused('LEFT_ONLY', left), done('LEFT_NEW')],
                       'child:right': [paused('RIGHT_ONLY', right)]})
    run, _seq = env.start(script)
    assert left.entered.wait(5) and right.entered.wait(5)
    sid = env.child('left')
    assert env.control(sid, model='new').status_code == 202
    left.release.set()
    eventually(lambda: run.children.get(sid).state == 'done')
    right.release.set()
    eventually(lambda: not run.busy)
    continued = next(r for r in script.requests if r['model'] == 'new')
    assert 'LEFT_ONLY' in json.dumps(continued['raw'])
    assert 'RIGHT_ONLY' not in json.dumps(continued['raw'])
    assert all(r['model'] == 'old' for r in script.requests if r['tag'] == 'child:right')


def test_root_cancel_reaches_all_children_and_closes_parent_calls(env):
    gates = [env.gate(), env.gate()]
    def paused(i):
        def source():
            yield text('progress-' + str(i))
            yield from gates[i].stream()
        return source
    script = Script(root=[calls(sub('ac', 'a', 'read'), sub('bc', 'b', 'read'))],
                    **{'child:a': [paused(0)], 'child:b': [paused(1)]})
    run, seq = env.start(script)
    assert all(g.entered.wait(5) for g in gates)
    assert env.runtime.cancel(env.cid) == (True, None)
    for task in ('a', 'b'):
        assert run.children.get(env.child(task)).is_set()
    for gate in gates:
        gate.release.set()
    eventually(lambda: not run.busy)
    assert run.status == 'cancelled'
    assert script.counts['root'] == 1
    assert {'ac', 'bc'} <= {m.get('tool_call_id') for m in seq.to_list()}


def test_pending_rejected_then_resume_can_switch_without_reauthorizing(env):
    gate = env.gate()
    def partial():
        yield text('AFTER_CONFIRMED_TOOL')
        yield from gate.stream()
    script = Script(root=[calls(sub('pc', 'one')), done()],
                    **{'child:one': [calls(('confirm1', 'runtime_confirm', {'question': 'allow?'})),
                                    partial, done('NEW_DONE')]})
    first, _seq = env.start(script)
    eventually(lambda: first.status == 'waiting_input')
    sid = env.child('one')
    qid = first.pending_qid
    assert env.confirm.count == 0
    for body in ({'action': 'stop'}, {'action': 'switch_model', 'model': 'new'}):
        response = env.control(sid, **body)
        assert response.status_code == 409 and response.json.get('error')
    assert env.pending.contains(qid)
    # Resume uses the real engine checkpoint and inherited root registry.
    second, error = env.runtime.submit(env.cid, lambda run: engine.resume_agent(
        qid, '允许', env.registry, env.store, cancel_event=run.cancel), kind='answer', resume_qid=qid)
    assert not error
    assert gate.entered.wait(5)
    assert second.children is first.children
    assert env.confirm.count == 1
    assert env.control(sid, model='new', effort='low').status_code == 202
    gate.release.set()
    eventually(lambda: not second.busy)
    assert second.status == 'done', second.error
    assert env.confirm.count == 1
    request = next(r for r in script.requests if r['model'] == 'new')
    assert sum(m.get('tool_call_id') == 'confirm1' for m in request['raw']) == 1
    assert 'CONFIRM:允许' in json.dumps(request['raw'], ensure_ascii=False)
    assert not env.pending.contains(qid)
    changed = [e for e in env.events() if e.get('state') == 'model_changed']
    assert len(changed) == 1 and changed[0]['id'] == sid


def test_tool_in_progress_rejects_control_without_interrupting_effect(env):
    gate = env.gate()
    env.counter.gate = gate
    script = Script(root=[calls(sub('pc', 'one')), done()],
                    **{'child:one': [calls(('ct', 'runtime_counter', {})), done()]})
    run, _seq = env.start(script)
    assert gate.entered.wait(5)
    sid = env.child('one')
    for action in ('stop', 'switch_model'):
        response = env.control(sid, action, **({'model': 'new'} if action == 'switch_model' else {}))
        assert response.status_code == 409
        assert '安全' in response.json['error']
    gate.release.set()
    eventually(lambda: not run.busy)
    assert run.status == 'done' and env.counter.count == 1


def test_unmetered_switch_charges_unknown_to_old_not_new(env):
    gate = env.gate()
    def partial():
        yield text('UNMETERED_OLD')
        yield from gate.stream()
    script = Script(root=[calls(sub('pc', 'one')), done()],
                    **{'child:one': [partial, done()]})
    run, seq = env.start(script)
    assert gate.entered.wait(5)
    assert env.control(env.child('one'), model='new').status_code == 202
    gate.release.set()
    eventually(lambda: not run.busy)
    record = next(json.loads(m['content']) for m in seq.to_list() if m['role'] == 'subagent')
    assert record['cost_by_model']['old']['unknown_cost_attempts'] == 1
    assert record['cost_by_model']['new']['unknown_cost_attempts'] == 0
    assert record['cost_complete'] is False


def test_retry_pending_is_not_controlled_or_replayed(env):
    failure = client.ModelAPIError('offline refusal', status=400)
    script = Script(root=[calls(sub('pc', 'one'))], **{'child:one': [[text('partial'), failure]]})
    run, _seq = env.start(script)
    eventually(lambda: run.status == 'waiting_input')
    sid = env.child('one')
    assert env.control(sid, model='new').status_code == 409
    assert env.control(sid, 'stop').status_code == 409
    assert env.pending.get(run.pending_qid)['subagent']['model_retry']
    assert script.counts['child:one'] == 1


def test_api_validation_ownership_origin_and_ohos_read_only(env):
    url = f'/api/conversations/{env.cid}/subagents/missing/control'
    for payload in (None, [], {}, {'action': 'bad'}, {'action': 'switch_model'},
                    {'action': 'switch_model', 'model': 'new', 'effort': 'ultra'},
                    {'action': 'stop', 'model': 'new'}):
        assert env.http.post(url, json=payload).status_code == 400
    assert env.http.post(url, json={'action': 'stop'}).status_code == 409
    assert env.http.post(url, json={'action': 'switch_model', 'model': 'unknown'}).status_code == 409
    assert env.http.post(url, json={'action': 'stop'}, headers={'Origin': 'https://evil.invalid'}).status_code == 403
    env.app.config['MODEL_ALLOWLIST'] = ['old']
    assert env.http.post(url, json={'action': 'switch_model', 'model': 'new'}).status_code == 409
    env.app.config['MODEL_ALLOWLIST'] = None
    readonly = env.store.create('ohos_compile_agent', 'old', 'high', True)['id']
    assert env.http.post(f'/api/conversations/{readonly}/subagents/x/control', json={'action': 'stop'}).status_code == 403
    assert env.http.post(f'/api/conversations/{readonly}/schedule/x/trigger').status_code == 403
    assert env.http.delete(f'/api/conversations/{readonly}/schedule/x').status_code == 403
    assert env.http.get(f'/api/conversations/{readonly}').status_code == 200
    assert env.http.post('/api/conversations/absent/subagents/x/control', json={'action': 'stop'}).status_code == 404


def test_switch_before_confirmation_drops_old_unexecuted_call(env):
    gate = env.gate()
    def full_uncommitted():
        yield from calls(('old-confirm', 'runtime_confirm', {'question': 'OLD_AUTH'}))
        yield from gate.stream()  # complete finish received, transport not closed yet
    script = Script(root=[calls(sub('pc', 'one'))],
                    **{'child:one': [full_uncommitted,
                                    calls(('new-confirm', 'runtime_confirm', {'question': 'NEW_AUTH'}))]})
    run, _seq = env.start(script)
    assert gate.entered.wait(5)
    sid = env.child('one')
    assert env.control(sid, model='new').status_code == 202
    gate.release.set()
    eventually(lambda: run.status == 'waiting_input')
    meta = env.pending.get(run.pending_qid)['subagent']
    assert meta['model'] == 'new' and meta['call']['id'] == 'new-confirm'
    assert env.confirm.count == 0
    request = next(r for r in script.requests if r['model'] == 'new')
    assert 'old-confirm' not in json.dumps(request['raw'])
    assert not any(e.get('question') == 'OLD_AUTH' for e in env.events())
    assert env.control(sid, 'stop').status_code == 409


def test_parallel_pending_resumes_same_ids_and_child_stop_after_resume(env):
    left, right = env.gate(), env.gate()
    def partial(label, gate):
        def source():
            yield text(label)
            yield from gate.stream()
        return source
    reject = lambda: client.ModelAPIError('offline refusal', status=400)
    script = Script(root=[calls(sub('lc', 'left', 'read'), sub('rc', 'right', 'read')), done()],
                    **{'child:left': [[text('LEFT_OLD'), reject()], partial('LEFT_RESUMED', left), done('LEFT_NEW')],
                       'child:right': [[text('RIGHT_OLD'), reject()], partial('RIGHT_RESUMED', right)]})
    first, _seq = env.start(script)
    eventually(lambda: first.status == 'waiting_input')
    left_id, right_id = env.child('left'), env.child('right')
    data = env.pending.get(first.pending_qid)
    assert data['subagent']['id'] == left_id
    assert data['remaining_calls'][0]['_pending_subagent']['subagent']['id'] == right_id

    def resume(run):
        qid = run.pending_qid
        next_run, error = env.runtime.submit(env.cid, lambda active: engine.resume_agent(
            qid, 'retry', env.registry, env.store, cancel_event=active.cancel),
            kind='answer', resume_qid=qid)
        assert not error
        return next_run

    second = resume(first)
    assert left.entered.wait(5)
    assert env.control(right_id, model='new').status_code == 409
    assert env.control(left_id, model='new', effort='medium').status_code == 202
    left.release.set()
    eventually(lambda: second.status == 'waiting_input')
    assert env.pending.get(second.pending_qid)['subagent']['id'] == right_id
    third = resume(second)
    assert right.entered.wait(5)
    assert env.control(right_id, 'stop').status_code == 202
    right.release.set()
    eventually(lambda: not third.busy)
    assert third.status == 'done', third.error
    assert not third.cancel.is_set()
    requests = [r for r in script.requests if r['model'] == 'new']
    assert len(requests) == 1 and requests[0]['tag'] == 'child:left'
    assert 'RIGHT_OLD' not in json.dumps(requests[0]['raw'])
    records = [json.loads(m['content']) for m in env.store.get(env.cid)['messages'] if m['role'] == 'subagent']
    assert {r['id'] for r in records} == {left_id, right_id}
    assert next(r for r in records if r['id'] == right_id)['aborted']
    assert script.counts == {'root': 2, 'child:left': 3, 'child:right': 2}


def test_real_concurrent_http_identical_switch_requests_are_idempotent(env):
    from concurrent.futures import ThreadPoolExecutor
    gate = env.gate()
    def partial():
        yield text('BEFORE_CONCURRENT_REQUESTS')
        yield from gate.stream()
    script = Script(root=[calls(sub('pc', 'one')), done()], **{'child:one': [partial, done()]})
    run, _seq = env.start(script)
    assert gate.entered.wait(5)
    sid = env.child('one')
    barrier = threading.Barrier(2)
    def send():
        http = env.app.test_client()
        http.environ_base['HTTP_X_NYALIV3_CLIENT'] = 'native'
        barrier.wait(timeout=5)
        return http.post(f'/api/conversations/{env.cid}/subagents/{sid}/control',
                         json={'action': 'switch_model', 'model': 'new', 'effort': 'low'}).status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(send) for _ in range(2)]
        assert [f.result(timeout=5) for f in futures] == [202, 202]
    # A foreign conversation must not route into this root's registry.
    other = env.store.create('runtime-test', 'old', 'high', True)['id']
    response = env.http.post(f'/api/conversations/{other}/subagents/{sid}/control', json={'action': 'stop'})
    assert response.status_code == 409
    gate.release.set()
    eventually(lambda: not run.busy)
    assert script.counts['child:one'] == 2
    assert len([e for e in env.events() if e.get('state') == 'model_changed']) == 1


@pytest.mark.parametrize('mode', ['confirm', 'retry', 'resume'])
def test_root_cancel_during_pending_checkpoint_still_closes_parent(env, monkeypatch, mode):
    original = ChildRun.boundary
    def cancel_at_pending_snapshot(self, seq, rounds, outcome=None, *, state='streaming'):
        if state == 'pending' and self.state == 'pending':
            self._parent.set()  # deterministic race: after question, before checkpoint save
        return original(self, seq, rounds, outcome, state=state)
    rounds = [calls(('first', 'runtime_confirm', {'question': 'first?'}))]
    if mode == 'retry':
        rounds = [[text('RETRY_PROGRESS_MUST_SURVIVE'), client.ModelAPIError('offline refusal', status=400)]]
    if mode == 'resume':
        rounds.append(calls(('second', 'runtime_confirm', {'question': 'second?'})))
    else:
        monkeypatch.setattr(ChildRun, 'boundary', cancel_at_pending_snapshot)
    script = Script(root=[calls(sub('pc', 'one'))], **{'child:one': rounds})
    run, _seq = env.start(script)
    if mode == 'resume':
        eventually(lambda: run.status == 'waiting_input')
        monkeypatch.setattr(ChildRun, 'boundary', cancel_at_pending_snapshot)
        qid = run.pending_qid
        run, error = env.runtime.submit(env.cid, lambda active: engine.resume_agent(
            qid, '允许', env.registry, env.store, cancel_event=active.cancel),
            kind='answer', resume_qid=qid)
        assert not error
    eventually(lambda: not run.busy)
    assert run.status == 'cancelled'
    messages = env.store.get(env.cid)['messages']
    assert any(m.get('tool_call_id') == 'pc' for m in messages)
    record = next(json.loads(m['content']) for m in messages if m['role'] == 'subagent')
    assert record['aborted']
    if mode == 'retry':
        assert 'RETRY_PROGRESS_MUST_SURVIVE' in record['result']
    assert env.confirm.count == (1 if mode == 'resume' else 0)


def test_child_control_boundary_atomic_and_applied_idempotence():
    child = ChildRun('sid', 'old', 'high', True)
    seq = MessageSeq()
    seq.system('system')
    seq.user('full task')
    assert child.request('stop')[1]  # preparation is not advertised as safe
    assert child.boundary(seq, 1) is None
    assert child.request('switch_model', 'new', 'low', True)[1] is None
    assert child.request('stop')[1]
    assert child.boundary(seq, 1, state='processing') == ('switch_model', 'new', 'low', True)
    assert child.request('switch_model', 'new', 'low', True)[1] is None
    child.switched('new', 'low', True)
    assert child.request('switch_model', 'new', 'low', True)[1] is None
    assert not child.is_set()
    child.boundary(seq, 1, state='processing')
    assert child.request('stop')[1]
    child.finish('done')
    assert child.request('switch_model', 'new', 'low', True)[1]


def test_active_runs_snapshot_all_busy_roots_no_payload(env, monkeypatch):
    from server.runtime.manager import Run
    statuses = ['queued', 'running', 'waiting_input', 'done', 'failed', 'cancelled']
    with env.runtime._lock:
        for status in statuses:
            run = Run('root-' + status)
            run.status = status
            run.pending_question = {'secret': 'NO_QUESTION_LEAK'}
            run.error = 'NO_ERROR_LEAK'
            env.runtime._runs[run.conversation_id] = run
    # This endpoint must not call the full status/snapshot path or query a page of conversations.
    monkeypatch.setattr(env.runtime, 'status', lambda *a, **kw: pytest.fail('full run snapshot'))
    expected = {'root-' + status: status for status in statuses[:3]}
    assert env.runtime.active_statuses() == expected
    snapshot = env.runtime.active_statuses()
    snapshot.clear()
    assert env.runtime.active_statuses() == expected, 'caller must not mutate live runtime'
    response = env.http.get('/api/runs/active')
    assert response.status_code == 200
    assert response.json == {'runs': expected}
    assert 'NO_' not in response.get_data(as_text=True)
    assert env.http.get('/api/runs/active', headers={'Origin': 'http://foreign.invalid'}).status_code == 403
    env.app.config['RUN_MANAGER'] = None
    try:
        assert env.http.get('/api/runs/active').json == {'runs': {}}
    finally:
        env.app.config['RUN_MANAGER'] = env.runtime


def test_active_runs_real_completion_removes_background_root(env):
    gate = env.gate()
    def slow():
        yield text('BACKGROUND_STARTED')
        yield from gate.stream()
        yield from done('BACKGROUND_DONE')
    run, _ = env.start(Script(root=[slow]))
    assert gate.entered.wait(5)
    assert env.http.get('/api/runs/active').json == {'runs': {env.cid: 'running'}}
    gate.release.set()
    eventually(lambda: not run.busy)
    assert run.status == 'done'
    assert env.http.get('/api/runs/active').json == {'runs': {}}


def test_smoke_child_model_switch_accepts_real_continuation_scaffold(env, monkeypatch):
    import workbench_smoke_server as smoke
    monkeypatch.setattr(smoke, 'CLAUDE', 'old')
    monkeypatch.setattr(smoke, 'GPT', 'new')
    seq = MessageSeq()
    seq._subagent_id = 'offline-child'
    seq.system('offline child')
    seq.user('WB_CHILD_SWITCH_WORK')
    seq.assistant('already streamed original model progress')
    seq.user(engine.CONTINUATION_PROMPT)
    before = deepcopy(seq.to_list())
    events = list(smoke.offline_stream(seq, model='new'))
    assert any('WB_SWITCHED_RESULT' in e.get('content', '') for e in events)
    assert events[-2]['type'] == 'finish'
    assert seq.to_list() == before


@pytest.mark.parametrize('name,args,child', [
    ('shell_exec', {'cmd': 'do not execute'}, False),
    ('read_file', {'path': 'NO_REAL_FILES'}, False),
    ('todo', {'action': 'list'}, False),
    ('subagent', {'type': 'work', 'task': 'UNAPPROVED_TASK'}, False),
    ('subagent', {'type': 'read', 'task': 'WB_CHILD_SWITCH_WORK', 'cwd': 'FOREIGN'}, False),
    ('subagent', {'type': 'read', 'task': 'WB_CHILD_SWITCH_WORK'}, False),
    ('subagent', {'type': 'read', 'task': 'WB_CHILD_SWITCH_WORK'}, True),
])
def test_smoke_deny_all_real_tools_and_unapproved_subagents(env, monkeypatch, name, args, child):
    import workbench_smoke_server as smoke
    monkeypatch.setattr(smoke, 'REAL_EXECUTE_ONE', lambda *a, **kw: pytest.fail('tool dispatched'))
    seq = MessageSeq()
    seq._subagent_id = 'nested' if child else None
    call = {'id': 'deny', 'function': {'name': name, 'arguments': json.dumps(args)}}
    with pytest.raises(RuntimeError, match='仅允许固定'):
        list(smoke.fixed_subagent_execution(seq, env.prompt, call))


@pytest.mark.parametrize('child', [False, True])
@pytest.mark.parametrize('mode,review,answer,tool_fails', [
    ('allow_all', None, None, False),
    ('auto', 'allow', None, True),
    ('auto', 'deny', '允许', False),
    ('auto', 'error', '拒绝', False),
    ('auto', 'crash', '拒绝', False),
    ('ask', None, '拒绝', False),
])
def test_approval_metadata_not_sent_after_tool_or_resume(env, monkeypatch, child, mode, review, answer, tool_fails):
    from tools.shell_tools import ShellExecTool

    tool = ShellExecTool()
    executed = []
    def execute(cmd, *args, **kwargs):
        executed.append(cmd)
        if tool_fails:
            raise RuntimeError('offline operation failure')
        return {'ok': True, 'output': 'SHELL_OUTPUT', 'permission_note': 'legitimate-tool-field'}

    monkeypatch.setattr(tool, '_do_exec', execute)
    monkeypatch.setattr(tool, 'confirm_payload', lambda args: {'danger': True, 'danger_reason': 'offline-warning'})
    env.prompt.tools.append(tool)
    monkeypatch.setattr(engine, 'current_permission', lambda: {'mode': mode, 'approval_model': 'review-secret'})
    def approval(model, **kwargs):
        assert model == 'review-secret' and kwargs['danger'] is True
        if review == 'error':
            raise engine.ApprovalError('review-error')
        if review == 'crash':
            raise RuntimeError('review-error')
        return {'decision': review, 'reason': 'review-reason'}

    monkeypatch.setattr(engine, 'review_permission', approval)
    call = calls(('exec', 'shell_exec', {'cmd': 'offline-only', 'question': 'OK?'}))
    script = (Script(root=[calls(sub('parent', 'approval')), done()],
                     **{'child:approval': [call, done('CHILD_DONE')]}) if child else Script(root=[call, done()]))
    run, _ = env.start(script)
    first_run = run
    eventually(lambda: run.status == 'waiting_input' if answer else not run.busy)
    first_events = list(env.runtime.subscribe(env.cid, first_run.first_seq, stop_on_waiting=True, ping=False))
    confirm = next(event for event in first_events if event['type'] == 'confirm')
    assert (confirm.get('scope') == 'subagent') is child
    assert confirm['danger'] is True and confirm['danger_reason'] == 'offline-warning'
    if answer:
        assert 'auto' not in confirm and not executed
        if review == 'deny':
            assert confirm['review'] == {'model': 'review-secret', 'decision': 'deny', 'reason': 'review-reason'}
        if review in ('error', 'crash'):
            assert 'review-error' in json.dumps(first_events, ensure_ascii=False)
        qid = run.pending_qid
        env.app.config['RUNTIME_V1_ENABLED'] = True
        response = env.http.post('/api/answer', json={'question_id': qid, 'answer': answer}, buffered=True)
        assert response.status_code == 200, response.get_data(as_text=True)
        eventually(lambda: not env.runtime.is_busy(env.cid))
        assert not env.pending.contains(qid)
        assert env.runtime.status(env.cid)['run']['status'] == 'done'
    else:
        assert run.status == 'done', run.error
        assert confirm['auto']['mode'] == mode and confirm['auto']['decision'] == 'allow'
    assert executed == ([] if answer == '拒绝' else ['offline-only'])
    request = next(req for req in script.requests if any(m.get('tool_call_id') == 'exec' for m in req['raw']))
    view = json.dumps(request['view'], ensure_ascii=False)
    assert all(secret not in view for secret in ('完全放行', '审批模型', 'review-secret', 'review-reason',
                                                 'review-error', '用户拒绝', 'offline-warning'))
    raw = next(m for m in request['raw'] if m.get('tool_call_id') == 'exec')
    if answer is None:
        assert confirm['auto']['note'] in raw['tool_results'][0]['content']
        assert confirm['auto']['note'] not in raw['content']
    if tool_fails:
        assert 'offline operation failure' in view
    elif answer == '拒绝':
        assert '操作被拒绝' in view and '不要原样重试' in view
    else:
        assert 'SHELL_OUTPUT' in view and 'legitimate-tool-field' in view
    if child:
        parent = script.requests[-1]
        assert parent['tag'] == 'root'
        assert 'CHILD_DONE' in json.dumps(parent['view'])
        assert 'review-secret' not in json.dumps(parent['view'])


def test_parallel_cancel_after_join_preserves_pending_children_without_replay(env, monkeypatch):
    env.app.config['RUNTIME_V1_ENABLED'] = True
    ensure = engine.model_retry.ensure_not_cancelled

    def cancel_after_join(cancel_event, where=''):
        if where == '并行组结束':
            cancel_event.set()  # workers reported pending; finish() skipped those stages
        return ensure(cancel_event, where)

    monkeypatch.setattr(engine.model_retry, 'ensure_not_cancelled', cancel_after_join)
    script = Script(root=[calls(sub('left-call', 'left', parallel=True),
                                sub('right-call', 'right', parallel=True),
                                ('parent-tail', 'runtime_counter', {}))], **{
        'child:left': [calls(('completed', 'runtime_counter', {})),
                       calls(('old-left', 'runtime_confirm', {}), ('child-tail', 'runtime_counter', {})),
                       done('LEFT RESUMED')],
        'child:right': [calls(('old-right', 'runtime_confirm', {}))],
    })
    run, _ = env.start(script)
    eventually(lambda: not run.busy)
    assert run.status == 'cancelled' and env.pending.size() == 0
    assert env.counter.count == 1 and env.confirm.count == 0
    assert script.counts == {'root': 1, 'child:left': 2, 'child:right': 1}

    url = f'/api/conversations/{env.cid}'
    conv = env.http.get(url).json['conversation']
    left, right = [json.loads(m['content']) for m in conv['messages'] if m['role'] == 'subagent']
    assert left['task'] == 'left' and right['task'] == 'right'
    replies = {m['tool_call_id']: m['content'] for m in conv['messages'] if m['role'] == 'tool'}
    assert replies == {'left-call': left['result'], 'right-call': right['result']}
    assert conv['subagent_resumes'] == {r['id']: r['resume_id'] for r in (left, right)}
    assert all(r['aborted'] and r['error'] == engine.CANCELLED_SUB_ERROR for r in (left, right))
    assert env.control(left['id'], 'resume', resume_id=left['resume_id']).status_code == 202
    eventually(lambda: not env.runtime.is_busy(env.cid))
    assert env.runtime.status(env.cid)['status'] == 'done'
    resumed = {m['tool_call_id']: m['content'] for m in script.requests[-1]['raw'] if m['role'] == 'tool'}
    assert resumed['completed'] == 'COMPLETED_TOOL_RESULT'
    assert all('不会自动重放' in resumed[key] for key in ('old-left', 'child-tail'))
    assert env.counter.count == 1 and env.confirm.count == 0
    assert script.counts == {'root': 1, 'child:left': 3, 'child:right': 1}
    assert env.http.get(url).json['conversation']['subagent_resumes'] == {right['id']: right['resume_id']}


def test_resume_cancelled_child_preserves_history_and_requires_fresh_approval(env, monkeypatch):
    from server.runtime.manager import RunManager

    env.app.config['RUNTIME_V1_ENABLED'] = True
    script = Script(root=[calls(sub('parent', 'restore', parallel=False),
                                ('old-parent-tail', 'runtime_counter', {}))], **{'child:restore': [
        calls(('completed', 'runtime_counter', {})),
        calls(('old-confirm', 'runtime_confirm', {'question': 'old authorization'}),
              ('old-child-tail', 'runtime_counter', {})),
        calls(('new-confirm', 'runtime_confirm', {'question': 'fresh authorization'})),
        done('RESUMED RESULT'),
    ]})
    first, _ = env.start(script)
    eventually(lambda: first.status == 'waiting_input')
    sid, stale_question = env.child('restore'), first.pending_qid
    assert env.control(sid, 'resume', resume_id='0' * 32).status_code == 409
    assert env.http.post(f'/api/conversations/{env.cid}/cancel').status_code == 202
    assert not env.pending.contains(stale_question)
    assert env.http.post('/api/answer', json={'question_id': stale_question, 'answer': '允许'}).status_code == 409
    assert env.confirm.count == 0 and env.counter.count == 1
    assert script.counts == {'root': 1, 'child:restore': 2}

    url = f'/api/conversations/{env.cid}'
    conv = env.http.get(url).json['conversation']
    token = conv['subagent_resumes'][sid]
    original = conv['messages']
    index = next(i for i, message in enumerate(original) if message['role'] == 'subagent')
    public_record = json.loads(original[index]['content'])
    assert public_record['aborted'] and public_record['resume_id'] == token
    assert 'messages' not in public_record and 'prompt_snapshot' not in public_record
    namespace = engine.SUBAGENT_RESUME_NAMESPACE
    checkpoint = env.store.get_state(env.cid, namespace, token)
    assert checkpoint['messages'][0]['content'] == 'child:restore'
    for query in ({'namespace': namespace}, {'namespace': namespace, 'key': token}):
        response = env.http.get(url + '/state', query_string=query)
        assert response.status_code == 404 and 'child:restore' not in response.get_data(as_text=True)
    assert 'child:restore' not in json.dumps(conv)
    assert 'child:restore' not in env.http.get('/api/conversations').get_data(as_text=True)
    env.store.set_state(env.cid, 'todo', 'test-public', {'status': 'pending'})
    assert env.http.get(url + '/state?namespace=todo').json['data'][0]['value'] == {'status': 'pending'}
    # History can have newer turns, and a fork copies only the display record, not permission to resume.
    newer = [{'role': 'user', 'content': 'later turn'}, {'role': 'assistant', 'content': 'later result'}]
    env.store.save_messages(env.cid, original + newer)
    before_resume = env.store.get(env.cid)
    fork_id = env.http.post(url + '/branch', json={'message_index': index + 1}).json['conversation']['id']
    assert env.http.get(f'/api/conversations/{fork_id}').json['conversation']['subagent_resumes'] == {}
    payload = {'action': 'resume', 'resume_id': token}
    assert env.http.post(f'/api/conversations/{fork_id}/subagents/{sid}/control', json=payload).status_code == 409
    control_url = url + f'/subagents/{sid}/control'
    assert env.http.post(control_url, json=payload, headers={'Origin': 'https://evil.invalid'}).status_code == 403
    assert env.control('wrong-child', 'resume', resume_id=token).status_code == 409
    assert env.control(sid, 'resume', resume_id=token, model='new').status_code == 400
    env.store.set_state(env.cid, 'tool_policy', 'disabled', ['subagent'])
    assert env.control(sid, 'resume', resume_id=token).status_code == 409
    env.store.delete_state(env.cid, 'tool_policy', 'disabled')
    assert script.counts == {'root': 1, 'child:restore': 2}

    # Resume needs no live parent/child registry after termination.
    env.runtime.shutdown(wait=True)
    runtime = RunManager(context_factory=env.runtime._context_factory)
    monkeypatch.setitem(env.app.config, 'RUN_MANAGER', runtime)
    try:
        response = env.control(sid, 'resume', resume_id=token)
        assert response.status_code == 202, response.json
        run_id = response.json['run_id']
        waiting = eventually(lambda: runtime.status(env.cid)['run']
                             if runtime.status(env.cid)['status'] == 'waiting_input' else None)
        pending = waiting['pending']
        assert waiting['kind'] == 'subagent_resume'
        assert pending['subagent_id'] == sid and pending['type'] == 'confirm'
        assert pending['id'] != stale_question and pending['question'] == 'fresh authorization'
        assert env.confirm.count == 0 and env.counter.count == 1
        assert env.control(sid, 'resume', resume_id=token).status_code == 409
        assert env.http.get(url).json['conversation']['subagent_resumes'] == {}
        assert env.http.post(url + '/run/messages', json={
            'root_run_id': run_id, 'client_message_id': 'wrong-target', 'content': 'must stay a draft',
        }).status_code == 409
        resumed_input = script.requests[-1]['raw']
        tool_outputs = {m['tool_call_id']: m['content'] for m in resumed_input if m['role'] == 'tool'}
        assert tool_outputs['completed'] == 'COMPLETED_TOOL_RESULT'
        assert all('不会自动重放' in tool_outputs[key] for key in ('old-confirm', 'old-child-tail'))
        assert engine._latest_user_message(engine._restore_messages(resumed_input)) == 'restore'
        answer = {'question_id': pending['id'], 'answer': '允许', 'stream': False}
        assert env.http.post('/api/answer', json=answer).status_code == 202
        assert env.http.post('/api/answer', json=answer).status_code == 409
        eventually(lambda: not runtime.is_busy(env.cid))
        assert runtime.status(env.cid)['status'] == 'done'
        assert script.counts == {'root': 1, 'child:restore': 4}
        assert env.confirm.count == 1 and env.counter.count == 1
        final = env.http.get(url).json['conversation']
        final_record = json.loads(final['messages'][index]['content'])
        assert final_record['id'] == sid and not final_record['aborted']
        assert final_record['result'] == 'RESUMED RESULT' and final_record['tokens'] == 440
        assert final['messages'][index + 1]['content'] == 'RESUMED RESULT'
        assert final['messages'][index + 2:] == newer
        assert final['subagent_resumes'] == {}
        assert env.control(sid, 'resume', resume_id=token).status_code == 409

        # A different tab still holds the old card and result, but cannot overwrite the new pair.
        stale = env.http.post('/api/chat', json=chat_payload(
            env, history_revision=before_resume['history_revision'], content='from another tab',
        ))
        assert stale.status_code == 409 and stale.json['code'] == 'history_conflict'
        assert env.http.get(url).json['conversation']['messages'] == final['messages']
        assert script.counts == {'root': 1, 'child:restore': 4}

        # Regeneration keeps the preceding history, but not the selected answer.
        index = len(final['messages']) - 1
        script.scripts['root'].append(done('RETRIED'))
        response = env.http.post('/api/chat', json=chat_payload(
            env, operation='regenerate', message_index=index,
        ), buffered=True)
        assert response.status_code == 200
        regenerated = env.store.get(env.cid)['messages']
        expected = engine._restore_messages(final['messages'][:index])
        expected.repair_unanswered_tool_calls()
        # The engine fills metadata on the legacy user row before generating.
        assert regenerated[:-2] == expected.to_list(include_tool_results=True)[:-1]
        assert regenerated[-2]['content'] == 'later turn' and regenerated[-2]['user_meta']['version'] == 1
        assert regenerated[-1]['content'] == 'RETRIED'

        # Editing an earlier user message replaces it and discards all following messages.
        script.scripts['root'].append(done('EDITED'))
        response = env.http.post('/api/chat', json=chat_payload(
            env, operation='edit', message_index=0, content='edited ROOT_TASK',
        ), buffered=True)
        assert response.status_code == 200
        assert [(m['role'], m['content']) for m in env.store.get(env.cid)['messages']] == [
            ('user', 'edited ROOT_TASK'), ('assistant', 'EDITED'),
        ]
    finally:
        if runtime.is_busy(env.cid):
            runtime.cancel(env.cid)
        runtime.shutdown(wait=True)


def test_resume_independently_stopped_child_requires_new_token_after_another_stop(env):
    env.app.config.update(RUNTIME_V1_ENABLED=True, MAX_ROUNDS=1)
    original, resumed = env.gate(), env.gate()

    def partial(progress, gate):
        yield text(progress)
        yield from gate.stream()

    script = Script(root=[calls(sub('parent', 'restore')), done('PARENT RESULT')], **{'child:restore': [
        lambda: partial('before first stop', original),
        lambda: partial('before second stop', resumed),
        done('FINAL'),
    ]})
    run, _ = env.start(script)
    assert original.entered.wait(5)
    sid = env.child('restore')
    assert env.control(sid, 'stop').status_code == 202
    original.release.set()
    eventually(lambda: not run.busy)
    assert run.status == 'done' and script.counts == {'root': 2, 'child:restore': 1}

    url = f'/api/conversations/{env.cid}'
    first = env.http.get(url).json['conversation']['subagent_resumes'][sid]
    assert env.control(sid, 'resume', resume_id=first).status_code == 202
    assert resumed.entered.wait(5)
    assert env.control(sid, 'resume', resume_id=first).status_code == 409
    assert env.control(sid, 'stop').status_code == 202
    resumed.release.set()
    eventually(lambda: not env.runtime.is_busy(env.cid))
    second = env.http.get(url).json['conversation']['subagent_resumes'][sid]
    assert second != first and env.control(sid, 'resume', resume_id=first).status_code == 409
    assert env.control(sid, 'resume', resume_id=second).status_code == 202
    eventually(lambda: not env.runtime.is_busy(env.cid))
    conv = env.http.get(url).json['conversation']
    record, = [json.loads(m['content']) for m in conv['messages'] if m['role'] == 'subagent']
    assert record['id'] == sid and record['result'] == 'FINAL' and not record['aborted']
    assert conv['messages'][-1]['content'] == 'PARENT RESULT' and conv['subagent_resumes'] == {}
    assert script.counts == {'root': 2, 'child:restore': 3}


def test_cancel_resumed_child_waiting_for_approval_replaces_checkpoint(env, monkeypatch):
    env.app.config['RUNTIME_V1_ENABLED'] = True
    script = Script(root=[calls(sub('parent', 'restore'))], **{'child:restore': [
        calls(('approve1', 'runtime_confirm', {})), calls(('approve2', 'runtime_confirm', {})), done('FINAL'),
    ]})
    run, _ = env.start(script)
    eventually(lambda: run.status == 'waiting_input')
    sid = env.child('restore')
    url = f'/api/conversations/{env.cid}'
    assert env.http.post(url + '/cancel').status_code == 202
    before = env.http.get(url).json['conversation']
    first = before['subagent_resumes'][sid]
    assert env.control(sid, 'resume', resume_id=first).status_code == 202
    eventually(lambda: env.runtime.status(env.cid)['status'] == 'waiting_input')
    qid = env.runtime.status(env.cid)['run']['pending']['id']
    assert env.http.post(url + '/cancel').status_code == 202
    assert env.http.post('/api/answer', json={'question_id': qid, 'answer': '允许'}).status_code == 409
    conv = env.http.get(url).json['conversation']
    second = conv['subagent_resumes'][sid]
    assert second != first and sum(m['role'] == 'subagent' for m in conv['messages']) == 1

    assert conv['history_revision'] > before['history_revision']
    # 客户端在上一次中断后读取的历史，不能覆盖这次保存的新检查点。
    stale = env.http.post('/api/chat', json=chat_payload(
        env, history_revision=before['history_revision'], content='from another tab',
    ), buffered=True)
    assert stale.status_code == 409 and stale.json['code'] == 'history_conflict'
    assert env.http.get(url).json['conversation']['subagent_resumes'] == {sid: second}
    assert env.control(sid, 'resume', resume_id=second).status_code == 202
    eventually(lambda: not env.runtime.is_busy(env.cid))
    final = env.http.get(url).json['conversation']
    record, = [json.loads(m['content']) for m in final['messages'] if m['role'] == 'subagent']
    assert record['result'] == 'FINAL' and final['subagent_resumes'] == {}
    assert env.confirm.count == 0 and script.counts == {'root': 1, 'child:restore': 3}


def test_manual_resume_cannot_reuse_approval_after_process_loss(env, monkeypatch):
    from server.runtime.manager import RunManager

    env.app.config['RUNTIME_V1_ENABLED'] = True
    script = Script(root=[calls(sub('parent', 'restore'))], **{'child:restore': [
        calls(('original-confirm', 'runtime_confirm', {})), calls(('new-confirm', 'runtime_confirm', {})),
    ]})
    run, _ = env.start(script)
    eventually(lambda: run.status == 'waiting_input')
    sid = env.child('restore')
    url = f'/api/conversations/{env.cid}'
    assert env.http.post(url + '/cancel').status_code == 202
    token = env.http.get(url).json['conversation']['subagent_resumes'][sid]
    assert env.control(sid, 'resume', resume_id=token).status_code == 202
    eventually(lambda: env.runtime.status(env.cid)['status'] == 'waiting_input')
    pending = env.runtime.status(env.cid)['run']['pending']
    assert env.pending.contains(pending['id'])

    # Keep SQLite, but discard runtime and pending memory without graceful cancel/checkpoint salvage.
    env.runtime.shutdown(wait=True)
    empty_pending = PendingQuestionStore()
    monkeypatch.setattr(engine, 'pending_store', empty_pending)
    monkeypatch.setattr(api, 'pending_store', empty_pending)
    runtime = RunManager(context_factory=env.runtime._context_factory)
    monkeypatch.setitem(env.app.config, 'RUN_MANAGER', runtime)
    try:
        assert env.http.get(url).json['conversation']['subagent_resumes'] == {}
        assert env.control(sid, 'resume', resume_id=token).status_code == 409
        assert env.http.post('/api/answer', json={'question_id': pending['id'], 'answer': '允许'}).status_code == 409
        assert env.confirm.count == 0 and script.counts == {'root': 1, 'child:restore': 2}
    finally:
        runtime.shutdown(wait=True)
