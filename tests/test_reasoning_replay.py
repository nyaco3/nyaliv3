"""推理回放端到端边界：全离线、临时数据库，不使用默认模型库。"""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
import json
import sqlite3

import pytest

import client
from message import Message, MessageSeq
from reasoning_state import origin_for
from server.conversations import ConversationStore


SECRET = 'offline-secret-must-not-be-persisted'
RAW = [
    {'type': 'reasoning', 'id': 'rs_1', 'encrypted_content': 'opaque-ciphertext'},
    {'type': 'message', 'id': 'msg_1', 'role': 'assistant',
     'content': [{'type': 'output_text', 'text': '正文'}]},
    {'type': 'function_call', 'id': 'fc_1', 'call_id': 'call_123',
     'name': 'lookup', 'arguments': '{"x":1}'},
]
CALLS = [{'id': 'call_123', 'type': 'function',
          'function': {'name': 'lookup', 'arguments': '{"x":1}'}}]


def config(model='claude', **changes):
    return {
        'id': model, 'api_model': model + '-upstream', 'source_id': 7,
        'reasoning_revision': 'revision-1', 'reasoning_compatibility_group': '',
        'endpoint': 'https://proxy.invalid/v1', 'api_type': 'responses',
        'api_key': SECRET, 'supports_vision': True, 'max_output_tokens': 456,
        **changes,
    }


def history(origin):
    seq = MessageSeq()
    seq.user('开始')
    seq.assistant('正文', tool_calls=deepcopy(CALLS), response_items=deepcopy(RAW),
                  response_origin=origin)
    seq.tool('工具结果', 'call_123')
    return seq


def assert_rebuilt(items):
    assert {'role': 'assistant', 'content': '正文'} in items
    assert {'type': 'function_call', 'call_id': 'call_123', 'name': 'lookup',
            'arguments': '{"x":1}'} in items
    assert {'type': 'function_call_output', 'call_id': 'call_123',
            'output': '工具结果'} in items
    assert not any(item.get('type') == 'reasoning' for item in items)
    assert 'opaque-ciphertext' not in json.dumps(items)
    assert 'response_origin' not in json.dumps(items)


@pytest.mark.parametrize('source,target,expected', [
    (config(), config(), True),
    (config(), config('gpt'), False),
    (config(reasoning_compatibility_group='shared'),
     config('gpt', reasoning_compatibility_group='shared'), True),
    (config(reasoning_compatibility_group='shared'),
     config('gpt', source_id=8, reasoning_compatibility_group='shared'), False),
    (config(reasoning_compatibility_group='shared'),
     config('gpt', reasoning_revision='revision-2', reasoning_compatibility_group='shared'), False),
    (None, config(), False),
    ({'id': 'claude', 'api_model': 'claude-upstream'}, config(), False),
])
def test_replay_compatibility_on_real_responses_input(source, target, expected):
    seq = history(origin_for(source) if source is not None else None)
    before = deepcopy(seq.to_list(include_tool_results=True))
    items = client._responses_input(seq, target_origin=origin_for(target))
    if expected:
        assert items[1:4] == RAW
        assert items[-1]['call_id'] == 'call_123'
    else:
        assert_rebuilt(items)
    assert seq.to_list(include_tool_results=True) == before


def test_cutoff_rebuilds_old_reasoning_without_changing_history():
    origin = origin_for(config())
    seq = history(origin)
    plain = {'type': 'message', 'role': 'assistant', 'id': 'msg_plain', 'content': '无推理'}
    seq.assistant('无推理', response_items=[plain], response_origin=origin)
    seq.cut_reasoning_replay()
    before = deepcopy(seq.to_list(include_tool_results=True))
    replayed = client._responses_input(seq, target_origin=origin)
    assert_rebuilt(replayed)
    assert plain in replayed
    assert seq.to_list(include_tool_results=True) == before
    seq.assistant('新轮', response_items=[{'type': 'reasoning', 'encrypted_content': 'new'}],
                  response_origin=origin)
    replayed = client._responses_input(seq, target_origin=origin)
    assert [item['encrypted_content'] for item in replayed if item.get('type') == 'reasoning'] == ['new']


def test_fork_inherits_only_the_parent_cutoff():
    from server.subagent import create_fork_seq

    origin = origin_for(config())
    parent = MessageSeq()
    parent.assistant('旧轮', response_items=deepcopy(RAW), response_origin=origin)
    parent.cut_reasoning_replay()
    parent.assistant('正文', tool_calls=deepcopy(CALLS), response_items=deepcopy(RAW),
                     response_origin=origin)
    child, _ = create_fork_seq(parent, CALLS[0], task='offline')

    def replay_count(seq):
        return client._responses_input(seq, target_origin=origin).count(RAW[0])

    assert replay_count(parent) == replay_count(child) == 1
    child.cut_reasoning_replay()
    assert replay_count(child) == 0
    assert replay_count(parent) == 1


def test_chat_api_messages_never_leak_internal_response_state():
    seq = history(origin_for(config()))
    before = deepcopy(seq.to_list())
    outgoing = client.api_messages(seq)
    assert all('response_items' not in m and 'response_origin' not in m for m in outgoing)
    assert outgoing[1]['tool_calls'] == CALLS
    assert outgoing[2]['tool_call_id'] == 'call_123'
    assert seq.to_list() == before


class FakeResponse:
    def __init__(self, status=200, text='', events=()):
        self.status_code = status
        self.text = text
        self.headers = {}
        self.events = events

    def iter_lines(self):
        for event in self.events:
            yield ('data: ' + json.dumps(event)).encode('utf-8')


def test_stream_once_uses_one_snapshot_and_preserves_raw(monkeypatch):
    first = config()
    second = config('gpt', endpoint='https://other.invalid/v1', api_key='other-secret',
                    reasoning_revision='revision-2', max_output_tokens=999)
    calls = []

    def changing_config(model):
        calls.append(model)
        return deepcopy(first if len(calls) == 1 else second)

    sent = []
    @contextmanager
    def open_stream(url, **kwargs):
        sent.append((url, deepcopy(kwargs)))
        yield FakeResponse(events=[
            {'type': 'response.output_item.done', 'item': RAW[0]},
            {'type': 'response.completed', 'response': {'output': RAW}},
        ])

    monkeypatch.setattr(client, 'model_config', changing_config)
    monkeypatch.setattr(client, '_open_stream', open_stream)
    seq = history(origin_for(first))
    events = list(client._stream_responses_once(seq, model='claude'))
    assert calls == ['claude']
    assert len(sent) == 1
    url, kwargs = sent[0]
    payload = kwargs['json']
    assert url == 'https://proxy.invalid/v1/responses'
    assert kwargs['headers']['Authorization'] == 'Bearer ' + SECRET
    assert payload['model'] == first['api_model']
    assert payload['max_output_tokens'] == first['max_output_tokens']
    assert payload['input'][1:4] == RAW
    assert events[0] == {'type': '_response_origin', 'origin': origin_for(first)}
    assert next(e['items'] for e in events if e['type'] == '_response_items') == RAW
    assert next(e['item'] for e in events if e['type'] == '_reasoning_item') == RAW[0]
    saved = json.dumps(events[0]['origin'])
    assert SECRET not in saved and first['endpoint'] not in saved and 'api_key' not in saved
    assert 'response_origin' not in json.dumps(payload)


@pytest.mark.parametrize('error', ['unmetered_context is invalid', 'generic bad request'])
def test_client_does_not_auto_retry_400(monkeypatch, error):
    cfg = config()
    seq = history(origin_for(cfg))
    before = deepcopy(seq.to_list())
    requests = []
    @contextmanager
    def open_stream(url, **kwargs):
        requests.append(deepcopy(kwargs['json']))
        yield FakeResponse(status=400, text=error)

    monkeypatch.setattr(client, 'model_config', lambda model: deepcopy(cfg))
    monkeypatch.setattr(client, '_open_stream', open_stream)
    events = []
    with pytest.raises(client.ModelAPIError) as exc:
        for event in client.stream_responses(seq, model='claude'):
            events.append(event)
    assert exc.value.status == 400
    assert len(requests) == 1
    assert requests[0]['input'][1:4] == RAW
    assert events == [{'type': '_response_origin', 'origin': origin_for(cfg)}]
    assert seq.to_list() == before


def test_message_origin_copy_append_assistant_and_without_items():
    origin = origin_for(config())
    expected = deepcopy(origin)
    msg = Message('assistant', 'a', response_origin=origin)
    seq = MessageSeq()
    seq.append('assistant', 'b', response_origin=origin)
    seq.assistant('c', response_items=deepcopy(RAW), response_origin=origin)
    origin['revision'] = 'changed-after-construction'
    assert msg.to_dict()['response_origin'] == expected
    assert 'response_items' not in msg.to_dict()
    assert seq.to_list()[0]['response_origin'] == expected
    assert 'response_items' not in seq.to_list()[0]
    assert seq.to_list()[1]['response_origin'] == expected
    assert seq.to_list()[1]['response_items'] == RAW


def test_store_private_public_branch_and_origin_only(tmp_path):
    store = ConversationStore(tmp_path / 'conversations.db')
    try:
        cid = store.create('test', 'claude', 'high', True)['id']
        origin = origin_for(config())
        seq = history(origin)
        seq.assistant('仅来源', response_origin=origin)
        messages = seq.to_list(include_tool_results=True)
        store.save_messages(cid, messages)
        assert store.get(cid, public=False)['messages'] == messages
        public = store.get(cid, public=True)['messages']
        assert all('response_items' not in m and 'response_origin' not in m for m in public)
        assert [m['content'] for m in public] == [m['content'] for m in messages]
        branch = store.branch(cid, len(messages) - 1, public=True)
        assert all('response_items' not in m and 'response_origin' not in m
                   for m in branch['messages'])
        assert store.get(branch['id'], public=False)['messages'] == messages
        assert store.get(cid, public=False)['messages'] == messages
        store.save_messages(cid, messages)
        assert store.get(cid, public=False)['messages'] == messages
        with sqlite3.connect(tmp_path / 'conversations.db') as conn:
            rows = conn.execute('SELECT response_origin FROM messages WHERE response_origin IS NOT NULL').fetchall()
        assert rows and all(SECRET not in row[0] for row in rows)
    finally:
        store._engine.dispose()


def test_legacy_messages_migration_is_idempotent(tmp_path):
    path = tmp_path / 'legacy.db'
    store = ConversationStore(path)
    cid = store.create('test', 'claude', 'high', True)['id']
    store._engine.dispose()
    # 模拟历史消息表：没有 response_items / response_origin 等新字段。
    with sqlite3.connect(path) as conn:
        conn.executescript('''
            DROP TABLE messages;
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY, conversation_id VARCHAR(32) NOT NULL,
                seq INTEGER NOT NULL, role VARCHAR(16) NOT NULL, content TEXT NOT NULL,
                reasoning_content TEXT, tool_calls TEXT, tool_call_id VARCHAR(128),
                tool_results TEXT
            );
        ''')
        conn.execute('INSERT INTO messages (conversation_id, seq, role, content) VALUES (?, 0, ?, ?)',
                     (cid, 'assistant', '旧正文'))
    for _ in range(2):
        reopened = ConversationStore(path)
        try:
            assert reopened.get(cid, public=False)['messages'] == [
                {'role': 'assistant', 'content': '旧正文'}]
            with sqlite3.connect(path) as conn:
                columns = [row[1] for row in conn.execute('PRAGMA table_info(messages)')]
                assert columns.count('response_origin') == 1
                assert columns.count('response_items') == 1
                assert conn.execute('SELECT response_origin FROM messages').fetchone() == (None,)
        finally:
            reopened._engine.dispose()
