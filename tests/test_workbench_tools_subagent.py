"""子代理 effort / parallel / fold 离线测试；无模型请求、无默认 settings/model DB。"""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

import client
from message import MessageSeq
from server import engine, subagent as sub
from tools.context_tools import CONTEXT_FOLD_SYSTEM_GUIDE, FoldContextTool
from tools.subagent_tool import SUBAGENT_EFFORTS, SubagentTool


@pytest.mark.parametrize('effort', SUBAGENT_EFFORTS)
@pytest.mark.parametrize('agent_type', ['read', 'work', 'fork'])
def test_explicit_effort_over_preset_and_parent(agent_type, effort):
    args = {'type': agent_type, 'task': '任务', 'model': 'child', 'effort': effort}
    models = [{'model': 'child', 'effort': 'max'}, {'model': 'parent', 'effort': 'low'}]
    before = deepcopy(args)
    got = sub.resolve_subagent_call(args, parent_model='parent', parent_effort='medium', models=models)
    assert args == before
    assert got['effort'] == effort
    assert got['model'] == ('parent' if agent_type == 'fork' else 'child')
    if agent_type == 'fork':
        assert any('缓存' in note for note in got['notes'])
        assert any('忽略 model' in note for note in got['notes'])


def test_preset_over_parent_then_inherited_and_legacy_sentinel():
    args = {'type': 'work', 'task': 't', 'model': 'child'}
    preset = sub.resolve_subagent_call(args, parent_model='parent', parent_effort='medium',
                models=[{'model': 'child', 'effort': 'xhigh'}])
    assert preset['effort'] == 'xhigh'
    inherited = sub.resolve_subagent_call(args, parent_model='parent', parent_effort='high',
                models=[{'model': 'child', 'effort': None}])
    assert inherited['effort'] == 'high'
    assert sub.resolve_subagent_call({'type': 'read', 'task': 't'}, parent_model='parent')['effort'] is None
    # 留空 model 也按实际选中的父模型查预设；fork 除外。
    got = sub.resolve_subagent_call({'type': 'work', 'task': 't'}, parent_model='parent',
            parent_effort='high', models=[{'model': 'parent', 'effort': 'low'}])
    assert got['effort'] == 'low'
    got = sub.resolve_subagent_call({'type': 'fork', 'task': 't'}, parent_model='parent',
            parent_effort='high', models=[{'model': 'parent', 'effort': 'low'}])
    assert got['effort'] == 'high' and got['model'] == 'parent' and got['notes'] == []


@pytest.mark.parametrize('bad', ['', 'none', 'ultra', 'HIGH', True, 7, [], {}])
def test_invalid_effort_rejected(bad):
    with pytest.raises(sub.SubagentCallError, match='effort'):
        sub.resolve_subagent_call({'type': 'read', 'task': 't', 'effort': bad}, parent_model='parent')


def test_model_validation_unchanged():
    with pytest.raises(sub.SubagentCallError, match='不在'):
        sub.resolve_subagent_call({'type': 'work', 'task': 't', 'model': 'unlisted'},
            parent_model='parent', models=[{'model': 'listed'}])
    with pytest.raises(sub.SubagentCallError, match='type'):
        sub.resolve_subagent_call({'task': 't'}, parent_model='parent')


def test_model_loading_offline_and_guide_defers_effort_to_schema(monkeypatch):
    """指引只承载开发者撰写的模型说明；effort 五档释义单一落在工具 schema。"""
    monkeypatch.setattr(sub, 'model_config', lambda model: {'display_name': '离线模型'})
    raw = [{'model': 'child', 'note': '离线说明', 'effort': 'high'}]
    models = sub.load_subagent_models(raw)
    assert models[0]['effort'] == 'high'
    empty, filled = sub.render_subagent_guide([]), sub.render_subagent_guide(models)
    for guide in (empty, filled):
        # 缓存代价与 fork 取舍仍须留在 system（schema 之外的重要提醒）
        assert '缓存' in guide and 'fork' in guide and '留空' in guide
        assert '固定沿用你自己的模型与推理强度' not in guide
        # 五档释义不再在指引里复述
        for token in ('几乎不思考', '简单文本', '大部分 Agent', '复杂设计',
                      '预算充足', '模型预设'):
            assert token not in guide
    assert '离线说明' in filled and '`child`' in filled and '推理强度 high' in filled
    assert '离线说明' not in empty
    effort_desc = SubagentTool().parameters['effort']['description']
    for token in ('low', '几乎不思考', 'medium', '简单文本', 'high', '大部分 Agent',
                  'xhigh', '复杂设计', 'max', '预算充足', '不保证完美', '模型预设'):
        assert token in effort_desc
    assert SubagentTool().parameters['effort']['enum'] == list(SUBAGENT_EFFORTS)


@pytest.mark.parametrize('effort', SUBAGENT_EFFORTS)
def test_cli_effort_forwarded(effort):
    called = []
    result = SubagentTool().execute(task='t', type='work', effort=effort,
                __subagent_runner__=lambda **kwargs: called.append(kwargs) or '完成')
    assert result == '完成' and called[0]['effort'] == effort


def test_cli_legacy_runner_without_effort_and_invalid_not_silently_dropped():
    def legacy(task, type, system, model, cwd):
        return task
    assert SubagentTool().execute(task='t', type='read', __subagent_runner__=legacy) == 't'
    assert SubagentTool().execute(task='t', type='read', effort='max', __subagent_runner__=legacy)['ok'] is False
    called = []
    result = SubagentTool().execute(task='t', type='read', effort='invalid',
                __subagent_runner__=lambda **kw: called.append(kw))
    assert result['ok'] is False and not called


def parallel_call(agent_type, **extra):
    return {'id': 'parallel-call', 'function': {'name': 'subagent', 'arguments': json.dumps(
        {'type': agent_type, 'task': '离线任务', **extra})}}


def parallel_prompt():
    return SimpleNamespace(get_tool_by_name=lambda name: SubagentTool() if name == 'subagent' else None)


def test_parallel_schema_optional_without_default():
    tool = SubagentTool().to_dict()
    before = deepcopy(tool)
    schema = tool['function']['parameters']
    assert schema['properties']['parallel']['type'] == 'boolean'
    assert 'default' not in schema['properties']['parallel']
    assert schema['required'] == ['task', 'type']
    outbound = client._response_tools([tool])[0]
    assert outbound['strict'] is False
    assert outbound['parameters'] == schema
    assert 'parallel' not in outbound['parameters']['required']
    assert tool == before


@pytest.mark.parametrize('agent_type', ['read', 'work', 'fork'])
@pytest.mark.parametrize('extra', [{}, {'parallel': True}, {'parallel': False}])
def test_parallel_explicit_over_type_and_legacy_fallback(agent_type, extra):
    call = parallel_call(agent_type, **extra)
    before = deepcopy(call)
    allowed = extra.get('parallel', agent_type == 'read')
    assert engine._parallel_kind(parallel_prompt(), call) == ('subagent' if allowed else None)
    args = json.loads(call['function']['arguments'])
    sub.resolve_subagent_call(args, parent_model='offline')
    assert call == before and args == json.loads(before['function']['arguments'])


@pytest.mark.parametrize('bad', [None, 0, 1, '', 'true', 'false', [], {}])
def test_invalid_parallel_rejected_without_starting_child(bad, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('invalid parallel must not start a model or child')
    monkeypatch.setattr(engine, 'stream_completions', forbidden)
    call = parallel_call('read', parallel=bad)
    prompt = parallel_prompt()
    assert engine._parallel_kind(prompt, call) is None
    with pytest.raises(sub.SubagentCallError, match='parallel'):
        sub.resolve_subagent_call(json.loads(call['function']['arguments']), parent_model='offline')
    seq = MessageSeq()
    events = list(engine._execute_one_tool(seq, prompt, call, model='offline'))
    assert len(events) == 1 and events[0]['ok'] is False
    assert 'parallel' in events[0]['content']
    assert seq.to_list()[-1]['tool_call_id'] == call['id']
    invoked = []
    result = SubagentTool().execute(task='t', type='read', parallel=bad,
                                   __subagent_runner__=lambda **kw: invoked.append(kw))
    assert result['ok'] is False and 'parallel' in result['msg'] and not invoked


@pytest.mark.parametrize('parallel', [True, False])
def test_cli_parallel_keeps_synchronous_legacy_runner_compatible(parallel):
    invoked = []
    def legacy(task, type, system, model, cwd):
        invoked.append(task)
        return '同步完成'
    assert SubagentTool().execute(task='t', type='work', parallel=parallel,
                                 __subagent_runner__=legacy) == '同步完成'
    assert invoked == ['t']


def test_parallel_partitions_preserve_barriers_and_pending_checkpoints():
    prompt = parallel_prompt()
    calls = [parallel_call('read'), parallel_call('work', parallel=True),
             parallel_call('fork', parallel=False), parallel_call('fork', parallel=True),
             parallel_call('read', parallel=False), parallel_call('read')]
    assert engine._partition_calls(prompt, calls, 8) == [
        ([0, 1], ['subagent', 'subagent']), ([2], None), ([3], None), ([4], None), ([5], None)]
    for limit in (0, 1):
        assert engine._partition_calls(prompt, calls, limit) == [([i], None) for i in range(len(calls))]
    pending = {**parallel_call('work', parallel=True), '_pending_subagent': {'pending': True}}
    assert engine._parallel_kind(prompt, pending) is None
    for arguments in ('{', '[]', 'null'):
        call = parallel_call('read')
        call['function']['arguments'] = arguments
        assert engine._parallel_kind(prompt, call) is None


def test_fold_guide_timing_and_description_mechanics_single_source():
    """指引讲时机与边界，机制细节单一落在工具描述；诚实性约束两侧都保留。"""
    guide = CONTEXT_FOLD_SYSTEM_GUIDE
    description = FoldContextTool().description
    for content in (guide, description):
        assert '大型任务' in content
        assert '缓存' in content and '不保证' in content
        assert '失效一次' not in content
        assert '不删除' in content or '不会被删除' in content
        assert '需要用户批准' in content
    assert '对话记录本身不会被删除' in guide
    assert '被拒绝后不要重复申请' in guide
    # 折叠机制只在工具描述里解释，指引不再复述
    for token in ('工具输出', '大参数', '思考', 'keep_rounds'):
        assert token in description
        assert token not in guide
    assert FoldContextTool().execute()['ok'] is False
