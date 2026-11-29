"""分页读写契约测试：临时 WAL 数据库 + Flask 离线 test client。"""
from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest
from flask import Flask
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from server import api
from server.conversations import ConversationStore, HISTORY_DELTA_MAX, HISTORY_JOURNAL_LIMIT, HISTORY_PAGE_MAX
from server.db import Conversation, HistoryChange
from server.subagent import SUBAGENT_RESUME_NAMESPACE


def turns(count):
    return [dict(role=role, content=f'{role}:{i}')
            for i in range(count) for role in ('user', 'assistant')]


@pytest.fixture
def env(tmp_path):
    store = ConversationStore(tmp_path / 'history.sqlite3')
    app = Flask(__name__)
    app.config.update(TESTING=True, CONVERSATION_STORE=store)
    app.register_blueprint(api.bp, url_prefix='/api')
    cid = store.create('offline', 'offline', 'high', True)['id']
    prefix = f'/api/conversations/{cid}'
    try:
        yield SimpleNamespace(store=store, app=app, http=app.test_client(), cid=cid,
                              prefix=prefix, history=prefix + '/history')
    finally:
        store._engine.dispose()


def page(env, query=''):
    response = env.http.get(env.history + query)
    assert response.status_code == 200, response.json
    return response.json['conversation']


def test_recent_and_older_disjoint_pages_and_complete_legacy_endpoint(env):
    assert (page(env)['history_start'], page(env)['history_total'], page(env)['messages']) == (0, 0, [])
    messages = turns(13)
    revision = env.store.save_messages(env.cid, messages)['history_revision']
    latest = page(env)
    assert latest['history_mode'] == 'page'
    assert latest['history_revision'] == revision
    assert latest['history_start'] == 16
    assert latest['history_total'] == len(messages)
    assert latest['messages'] == messages[16:]
    assert latest['subagent_resumes'] == {}
    assert latest['id'] == env.cid and latest['model'] == 'offline'
    older = page(env, f'?before=16&revision={revision}')
    oldest = page(env, f'?before={older["history_start"]}&revision={revision}')
    assert older['history_start'] == 6 and oldest['history_start'] == 0
    assert oldest['messages'] + older['messages'] + latest['messages'] == messages
    assert page(env, f'?before=0&revision={revision}')['messages'] == []
    assert env.http.get(env.prefix).json['conversation']['messages'] == messages


def test_windowed_recovery_keeps_absolute_indexes_and_legacy_prefix():
    from server.runtime.manager import _RootSnapshot
    root = _RootSnapshot('root', 0, 10)
    messages = turns(9)[:-1]
    root.set_messages(messages)
    root.append({'type': 'content', 'content': 'partial', 'seq': 1})
    full = root.export()
    recent = root.export((5, HISTORY_PAGE_MAX))
    assert recent['history_offset'] == 8 and recent['messages'] == full['messages'][8:]
    assert recent['history_start_index'] == len(messages) - 1
    assert recent['cursor'] == 1 and recent['events'] == full['events']
    assert 'history_offset' not in full
    root.set_messages([{'role': 'assistant', 'content': 'x'}] * 130)
    assert root.export((5, HISTORY_PAGE_MAX))['history_offset'] == 130 - HISTORY_PAGE_MAX


def test_branch_window_revision_and_legacy_contract(env, monkeypatch):
    messages = turns(13)
    revision = env.store.save_messages(env.cid, messages)['history_revision']
    url = env.prefix + '/branch'
    # 分支路由不得通过 get() 加载源会话完整历史。
    original_get = env.store.get
    monkeypatch.setattr(env.store, 'get', lambda *a, **k: pytest.fail('unexpected full read'))
    response = env.http.post(url + '?window=1', json={
        'message_index': len(messages) - 1, 'expected_history_revision': revision,
    })
    assert response.status_code == 201, response.json
    branch = response.json['conversation']
    assert (branch['history_mode'], branch['history_start'], branch['history_total']) == ('page', 16, 26)
    assert branch['messages'] == messages[16:]
    assert original_get(branch['id'])['messages'] == messages
    legacy = env.http.post(url, json={'message_index': len(messages) - 1})
    assert legacy.status_code == 201 and legacy.json['conversation']['messages'] == messages
    assert 'history_start' not in legacy.json['conversation']
    for invalid in (None, True, -1, '1', 2**63):
        assert env.http.post(url + '?window=1', json={
            'message_index': 1, 'expected_history_revision': invalid,
        }).status_code == 400
    env.store.save_messages(env.cid, turns(14))
    with env.store._Session() as session:
        count_before = session.scalar(select(func.count()).select_from(Conversation))
    conflict = env.http.post(url + '?window=1', json={
        'message_index': 1, 'expected_history_revision': revision,
    })
    assert conflict.status_code == 409 and conflict.json['code'] == 'history_conflict'
    assert conflict.json['history_revision'] > revision
    with env.store._Session() as session:
        assert session.scalar(select(func.count()).select_from(Conversation)) == count_before
    assert env.http.post('/api/conversations/missing/branch?window=1', json={
        'message_index': 1, 'expected_history_revision': revision,
    }).status_code == 404


def test_revision_checks_and_query_validation(env):
    env.store.save_messages(env.cid, turns(2))
    revision = page(env)['history_revision']
    env.store.save_messages(env.cid, turns(3))
    current = page(env)['history_revision']
    for url in (f'?before=2&revision={revision}', f'/1?revision={revision}'):
        response = env.http.get(env.history + url)
        assert response.status_code == 409
        assert response.json['code'] == 'history_conflict'
        assert response.json['history_revision'] == current
    for url in ('?before=2', '?before=-1&revision=0', '?revision=0',
                f'?before=7&revision={current}', f'?before=1&revision={current}&since_revision=0',
                '/0', '/0?revision=nan'):
        assert env.http.get(env.history + url).status_code == 400
    assert env.http.get(env.history + f'/99?revision={current}').status_code == 404
    assert env.http.get('/api/conversations/missing/history').status_code == 404
    assert env.http.get('/api/conversations/missing/history/0?revision=0').status_code == 404


def test_delta_append_multiple_revisions_replace_truncate_and_reset(env):
    messages = turns(10)
    env.store.save_messages(env.cid, messages)
    initial = page(env)
    rev, start = initial['history_revision'], initial['history_start']
    env.store.update(env.cid, title='只有元数据更新')
    env.store.save_messages(env.cid, messages)
    same = page(env, f'?since_revision={rev}&start={start}')
    assert same['title'] == '只有元数据更新'
    assert (same['history_mode'], same['history_revision'], same['history_start'], same['messages']) == (
        'delta', rev, len(messages), [],
    )

    extended = turns(11)
    env.store.save_messages(env.cid, extended)
    extended[17]['content'] = '在此前已加载的回合修改'
    env.store.save_messages(env.cid, extended)
    delta = page(env, f'?since_revision={rev}&start={start}')
    assert delta['history_mode'] == 'delta'
    assert delta['history_start'] == 17 and delta['messages'] == extended[17:]
    assert initial['messages'][:17 - start] + delta['messages'] == extended[start:]

    after = env.store.save_messages(env.cid, extended[:16])
    truncated = page(env, f'?since_revision={delta["history_revision"]}&start={start}')
    assert (truncated['history_mode'], truncated['history_start'], truncated['history_total'], truncated['messages']) == (
        'delta', 16, 16, [],
    )
    older_edit = extended[:16]
    older_edit[1] = {'role': 'assistant', 'content': '影响未加载前缀'}
    env.store.save_messages(env.cid, older_edit)
    reset = page(env, f'?since_revision={after["history_revision"]}&start={start}')
    assert reset['history_mode'] == 'reset'
    assert reset['messages'] == older_edit[reset['history_start']:]
    for query in ('?since_revision=-1&start=0', '?since_revision=x&start=0',
                  '?since_revision=99999&start=0', '?since_revision=0', '?start=0',
                  f'?since_revision={reset["history_revision"]}&start=999'):
        assert page(env, query)['history_mode'] == 'reset'


def test_bounds_and_pruned_journal(env):
    for i in range(HISTORY_JOURNAL_LIMIT + 2):
        env.store.save_messages(env.cid, [{'role': 'user', 'content': str(i)}])
    current = page(env)['history_revision']
    with env.store._Session() as session:
        assert session.scalar(select(func.count()).select_from(HistoryChange)) == HISTORY_JOURNAL_LIMIT
    assert page(env, '?since_revision=1&start=0')['history_mode'] == 'reset'
    assert page(env, f'?since_revision={current - HISTORY_JOURNAL_LIMIT}&start=0')['history_mode'] == 'delta'
    messages = turns(1) + [{'role': 'assistant', 'content': str(i)}
                           for i in range(max(HISTORY_PAGE_MAX, HISTORY_DELTA_MAX) + 3)]
    env.store.save_messages(env.cid, messages)
    recent = page(env, f'?since_revision={current}&start=0')
    assert recent['history_mode'] == 'reset'
    assert 0 < len(recent['messages']) <= HISTORY_PAGE_MAX
    old = page(env, f'?before={recent["history_start"]}&revision={recent["history_revision"]}')
    assert old['messages'] + recent['messages'] == messages
    assert env.store.delete(env.cid)
    with env.store._Session() as session:
        assert session.scalar(select(func.count()).select_from(HistoryChange)) == 0


def test_change_journal_message_and_revision_roll_back_together(env):
    previous = env.store.save_messages(env.cid, turns(1))
    with env.store._engine.begin() as connection:
        connection.execute(text('''CREATE TRIGGER fail_change BEFORE INSERT ON conversation_history_changes
                                    BEGIN SELECT RAISE(ABORT, 'test rollback'); END'''))
    with pytest.raises(IntegrityError):
        env.store.save_messages(env.cid, turns(3))
    result = page(env)
    assert result['history_revision'] == previous['history_revision'] and result['messages'] == turns(1)


def test_detail_deferral_and_visualize_replay(env):
    huge = '原始结果 ' * 20000
    subagent = dict(id='child', task='研究任务', agent_type='read', model='offline', effort='high',
                    aborted=False, cost=0.25, tokens=123, cost_complete=True, result=huge,
                    events=[{'type': 'content', 'content': huge}], unknown_blob=huge)
    app = dict(ok=True, rendered=True, kind='app_block_bundle', block_count=1, language='html',
               entrypoint='index.html', bundle_version=1,
               blocks=[dict(index=0, app_block_id='viz-1', operation='created')])
    legacy_app = dict(ok=True, rendered=True, app_block_id='viz-old')
    visual_args = json.dumps({'blocks': [{'content': '<section>内容</section>'}]})
    messages = [
        {'role': 'user', 'content': '问题'},
        {'role': 'assistant', 'content': '', 'response_items': [{'encrypted_content': huge}],
         'response_origin': {'private': True}, 'reasoning_summary': ['summary'],
         'tool_calls': [{'id': 'viz-call', 'function': {'name': 'visualize', 'arguments': visual_args}}]},
        {'role': 'subagent', 'content': json.dumps(subagent)},
        {'role': 'tool', 'tool_call_id': 'large-call', 'content': huge,
         'tool_results': [{'content': huge, 'ok': False, 'raw_json': huge} for _ in range(100)]},
        {'role': 'tool', 'tool_call_id': 'viz-call', 'content': json.dumps(app)},
        {'role': 'tool', 'tool_call_id': 'older-call', 'content': json.dumps(legacy_app)},
        {'role': 'tool', 'tool_call_id': 'projected-call', 'content': json.dumps({**app, 'raw': '省略'})},
    ]
    env.store.save_messages(env.cid, messages)
    recent = page(env)
    revision = recent['history_revision']
    out = recent['messages']
    assert len(out) == len(messages)
    assert 'response_items' not in out[1] and 'response_origin' not in out[1]
    assert out[1]['tool_calls'] == messages[1]['tool_calls']
    child = json.loads(out[2]['content'])
    assert out[2]['detail_deferred'] and child['events'] == [] and child['id'] == 'child'
    assert child['task'] == '研究任务' and child['cost'] == 0.25 and child['tokens'] == 123
    assert 'unknown_blob' not in child and len(child['result']) <= 400
    assert out[3]['detail_deferred'] and out[3]['tool_call_id'] == 'large-call'
    assert len(out[3]['content']) <= 400 and 0 < len(out[3]['tool_results']) <= 4
    assert all(item['ok'] is False and len(item['content']) <= 400 and 'raw_json' not in item
               for item in out[3]['tool_results'])
    assert not out[4].get('detail_deferred') and json.loads(out[4]['content']) == app
    assert not out[5].get('detail_deferred') and json.loads(out[5]['content']) == legacy_app
    assert out[6]['detail_deferred'] and json.loads(out[6]['content']) == app
    for index in (1, 2, 3, 4, 6):
        response = env.http.get(f'{env.history}/{index}?revision={revision}')
        assert response.status_code == 200
        assert response.json['message'] == env.store.get(env.cid, public=True)['messages'][index]
        assert 'detail_deferred' not in response.json['message']


def test_subagent_resume_uses_snapshot_pair_even_when_page_ends_at_card(env, monkeypatch):
    monkeypatch.setattr(api, '_subagent_resume_runtime', lambda: object())
    result = 'interrupted' * 100
    record = {'id': 'child', 'events': [], 'result': result, 'aborted': True, 'resume_id': 'checkpoint'}
    messages = turns(1) + [{'role': 'subagent', 'content': json.dumps(record)},
                           {'role': 'tool', 'content': result, 'tool_call_id': 'parent'}]
    revision = env.store.save_messages(env.cid, messages)['history_revision']
    env.store.set_state(env.cid, SUBAGENT_RESUME_NAMESPACE, 'checkpoint', {'id': 'child', 'parent_call_id': 'parent'})
    assert page(env)['subagent_resumes'] == {'child': 'checkpoint'}
    assert page(env, f'?before=3&revision={revision}')['subagent_resumes'] == {'child': 'checkpoint'}
    env.store.set_state(env.cid, SUBAGENT_RESUME_NAMESPACE, 'checkpoint', {'id': 'child', 'parent_call_id': 'wrong'})
    assert page(env)['subagent_resumes'] == {}
    env.store.set_state(env.cid, SUBAGENT_RESUME_NAMESPACE, 'checkpoint', {'id': 'child', 'parent_call_id': 'parent'})
    messages[-1]['content'] = 'unpaired'
    env.store.save_messages(env.cid, messages)
    assert page(env)['subagent_resumes'] == {}


def test_page_does_not_mix_a_concurrent_write_into_its_read_snapshot(env, monkeypatch):
    before = env.store.save_messages(env.cid, turns(6))
    original = env.store._history_page_start

    def write_between_queries(s, cid, end, total):
        env.store.save_messages(cid, turns(7))
        return original(s, cid, end, total)

    monkeypatch.setattr(env.store, '_history_page_start', write_between_queries)
    recent = page(env)
    assert recent['history_revision'] == before['history_revision']
    assert recent['history_total'] == 12 and recent['messages'] == turns(6)[2:]
    assert env.store.get(env.cid)['history_revision'] == before['history_revision'] + 1


@pytest.mark.parametrize('legacy_revision', [0, 7])
def test_old_database_migration_keeps_gapped_seq_and_legacy_revision(tmp_path, legacy_revision):
    path = tmp_path / 'legacy.sqlite3'
    revision_column = ', history_revision INTEGER NOT NULL DEFAULT 0' if legacy_revision else ''
    revision_value = f', {legacy_revision}' if legacy_revision else ''
    with sqlite3.connect(path) as connection:
        connection.executescript(f'''
            CREATE TABLE conversations (
                id TEXT PRIMARY KEY, title TEXT, role TEXT, model TEXT, effort TEXT, thinking BOOLEAN,
                created_at FLOAT, updated_at FLOAT{revision_column}
            );
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY, conversation_id TEXT, seq INTEGER, role TEXT, content TEXT,
                reasoning_content TEXT, tool_calls TEXT, tool_call_id TEXT, tool_results TEXT
            );
            INSERT INTO conversations VALUES ('legacy', '旧会话', 'offline', 'offline', 'high', 1, 1, 1{revision_value});
            INSERT INTO messages(id, conversation_id, seq, role, content) VALUES
                (50, 'legacy', 30, 'assistant', 'reply'), (10, 'legacy', 10, 'user', 'prompt'),
                (40, 'legacy', 30, 'assistant', 'first');
        ''')
    store = ConversationStore(path)
    try:
        original = store.get('legacy')['messages']
        assert [m['content'] for m in original] == ['prompt', 'first', 'reply']
        assert store.get_history_page('legacy', before=2, revision=legacy_revision)['messages'] == original[:2]
        assert store.get_history_message('legacy', 2, legacy_revision) == original[2]
        assert store.get_history_page('legacy', delta=True, since_revision=legacy_revision - 1,
                                      loaded_start=0)['history_mode'] == 'reset'
        assert store.get_history_page('legacy', delta=True, since_revision=legacy_revision,
                                      loaded_start=0)['messages'] == []
        assert store.branch('legacy', 1)['messages'] == original[:2]
        assert store.save_messages('legacy', original)['history_revision'] == legacy_revision
        store.save_messages('legacy', original + [{'role': 'assistant', 'content': 'appended'}])
        with sqlite3.connect(path) as connection:
            assert connection.execute('SELECT id, seq FROM messages WHERE conversation_id = ? ORDER BY seq, id',
                                      ('legacy',)).fetchall()[:3] == [(10, 10), (40, 30), (50, 30)]
        delta = store.get_history_page('legacy', delta=True, since_revision=legacy_revision, loaded_start=1)
        assert delta['history_mode'] == 'delta' and delta['history_start'] == 3 and delta['history_total'] == 4
    finally:
        store._engine.dispose()
