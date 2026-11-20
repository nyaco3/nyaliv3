"""离线测试：Chat Completions usage 的 Prompt Cache 细分归一化与计费。

禁止网络与生产库：模型源与费用断言全部走 tmp_path。

数据来源：2026-11-17 对 qwen3.8-flash @ token-plan compatible-mode 的实测抓包，
上游把命中只写在 ``usage.prompt_tokens_details.cached_tokens``，顶层没有任何
``prompt_cache_*`` 字段；修复前这类请求会被整段判成未命中（hit 恒 0）。
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import client
from message import MessageSeq
from model_sources import ModelSourceStore, use_model_source_store
from server import engine

QWEN = 'usage-qwen'
DEEPSEEK = 'usage-ds'

# ── 实测样本 ────────────────────────────────────────────────
# 隐式缓存命中（同前缀第 2 次请求）
QWEN_IMPLICIT_HIT = {
    'prompt_tokens': 1873, 'completion_tokens': 72, 'total_tokens': 1945,
    'prompt_tokens_details': {'cached_tokens': 1024, 'text_tokens': 1873},
    'completion_tokens_details': {'reasoning_tokens': 46, 'text_tokens': 72},
}
# 显式 cache_control 首次：创建量含在 prompt_tokens 内，cached=0
QWEN_EXPLICIT_CREATE = {
    'prompt_tokens': 1873, 'completion_tokens': 86, 'total_tokens': 1959,
    'prompt_tokens_details': {
        'cached_tokens': 0, 'cache_type': 'ephemeral',
        'cache_creation_input_tokens': 1855, 'cache_write_tokens': 1855,
        'cache_creation': {'ephemeral_5m_input_tokens': 1855}, 'text_tokens': 1873,
    },
}
# 显式 cache_control 命中
QWEN_EXPLICIT_HIT = {
    'prompt_tokens': 1873, 'completion_tokens': 106, 'total_tokens': 1979,
    'prompt_tokens_details': {
        'cached_tokens': 1855, 'cache_type': 'ephemeral',
        'cache_creation_input_tokens': 0, 'cache_write_tokens': 0,
        'text_tokens': 1873,
    },
}
# DeepSeek 形态：顶层自带细分
DEEPSEEK_TOP_LEVEL = {
    'prompt_tokens': 2000, 'completion_tokens': 50, 'total_tokens': 2050,
    'prompt_cache_hit_tokens': 1536, 'prompt_cache_miss_tokens': 464,
}
# 只报 hit 不报 miss 的残缺上游（剩余输入绝不能当免费）
HIT_ONLY = {
    'prompt_tokens': 900, 'completion_tokens': 10, 'total_tokens': 910,
    'prompt_cache_hit_tokens': 400,
}
# 完全没有缓存信息的朴素上游
NO_CACHE = {'prompt_tokens': 500, 'completion_tokens': 20, 'total_tokens': 520}


# ── 归一化本身 ──────────────────────────────────────────────
def test_qwen_details_only_hit_is_billed_as_hit():
    u = client.normalize_chat_usage(QWEN_IMPLICIT_HIT)
    assert u['prompt_cache_hit_tokens'] == 1024
    assert u['prompt_cache_miss_tokens'] == 1873 - 1024
    # 原始结构不动，前端与旧调用点仍可读到 prompt_tokens_details
    assert u['prompt_tokens_details'] == QWEN_IMPLICIT_HIT['prompt_tokens_details']


def test_explicit_cache_creation_is_not_double_billed():
    """创建量已在 prompt_tokens 内：write 本轮不提取，避免与 miss 口径重复计价。"""
    u = client.normalize_chat_usage(QWEN_EXPLICIT_CREATE)
    assert u['prompt_cache_hit_tokens'] == 0
    assert u['prompt_cache_miss_tokens'] == 1873
    assert 'prompt_cache_write_tokens' not in u


def test_explicit_cache_hit_reads_full_prefix():
    u = client.normalize_chat_usage(QWEN_EXPLICIT_HIT)
    assert u['prompt_cache_hit_tokens'] == 1855
    assert u['prompt_cache_miss_tokens'] == 18


def test_upstream_self_reported_split_is_preserved():
    u = client.normalize_chat_usage(DEEPSEEK_TOP_LEVEL)
    assert u['prompt_cache_hit_tokens'] == 1536
    assert u['prompt_cache_miss_tokens'] == 464


def test_hit_only_upstream_backfills_miss_instead_of_freeing_input():
    u = client.normalize_chat_usage(HIT_ONLY)
    assert u['prompt_cache_hit_tokens'] == 400
    assert u['prompt_cache_miss_tokens'] == 500


def test_missing_cache_split_falls_back_to_full_miss():
    u = client.normalize_chat_usage(NO_CACHE)
    assert u['prompt_cache_hit_tokens'] == 0
    assert u['prompt_cache_miss_tokens'] == 500


def test_normalize_is_idempotent_and_does_not_mutate_input():
    original = dict(QWEN_IMPLICIT_HIT)
    once = client.normalize_chat_usage(QWEN_IMPLICIT_HIT)
    twice = client.normalize_chat_usage(once)
    assert twice == once
    assert QWEN_IMPLICIT_HIT == original          # 不写回上游传入的对象
    assert once is not QWEN_IMPLICIT_HIT


@pytest.mark.parametrize('raw', [
    QWEN_IMPLICIT_HIT, QWEN_EXPLICIT_CREATE, QWEN_EXPLICIT_HIT,
    DEEPSEEK_TOP_LEVEL, HIT_ONLY, NO_CACHE, {}, None,
])
def test_normalized_always_carries_both_split_keys(raw):
    u = client.normalize_chat_usage(raw)
    assert 'prompt_cache_hit_tokens' in u and 'prompt_cache_miss_tokens' in u
    assert u['prompt_cache_hit_tokens'] >= 0 and u['prompt_cache_miss_tokens'] >= 0


# ── 计费落库 ────────────────────────────────────────────────
@pytest.fixture()
def models(tmp_path):
    store = ModelSourceStore(tmp_path / 'model_sources.db')
    for mid, hit, miss, out in ((QWEN, 0.1, 0.8, 2.7), (DEEPSEEK, 0.02, 1.0, 4.0)):
        store.create({
            'id': mid, 'api_model': mid, 'display_name': mid, 'context': 1_000_000,
            'endpoint': 'https://example.invalid/v1', 'api_type': 'completion',
            'api_key': 'offline', 'price': {'hit': hit, 'miss': miss, 'out': out, 'write': 0},
        })
    with use_model_source_store(store):
        yield store


def _recorder(model):
    return engine._UsageRecorder(None, None, model)


def test_recorder_bills_qwen_cache_hit_at_hit_price(models):
    payload = _recorder(QWEN).record(QWEN_IMPLICIT_HIT, invocation_id='i1', label='t')
    assert payload['prompt_cache_hit_tokens'] == 1024
    assert payload['prompt_cache_miss_tokens'] == 849
    expected = round((1024 * 0.1 + 849 * 0.8 + 72 * 2.7) / 1_000_000, 6)
    stale = round((1873 * 0.8 + 72 * 2.7) / 1_000_000, 6)     # 修复前的算法
    assert payload['turn_cost'] == expected
    assert expected < stale                                    # 确实不再高估


def test_recorder_keeps_deepseek_top_level_split(models):
    payload = _recorder(DEEPSEEK).record(DEEPSEEK_TOP_LEVEL, invocation_id='i2', label='t')
    assert payload['prompt_cache_hit_tokens'] == 1536
    assert payload['prompt_cache_miss_tokens'] == 464


def test_recorder_is_idempotent_on_pre_normalized_usage(models):
    """client 已归一化的负载再进 record，数值不得二次改写。"""
    once = client.normalize_chat_usage(QWEN_IMPLICIT_HIT)
    a = _recorder(QWEN).record(once, invocation_id='i3', label='t')
    b = _recorder(QWEN).record(a, invocation_id='i4', label='t')
    assert (a['prompt_cache_hit_tokens'], a['prompt_cache_miss_tokens']) == (
        b['prompt_cache_hit_tokens'], b['prompt_cache_miss_tokens'])


# ── 出口接线：流式链路真的调用了归一化 ──────────────────────
class _FakeResponse:
    status_code = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeSeq:
    _context_usage_consumer = None

    def repair_unanswered_tool_calls(self):
        return None

    def to_model_list(self):
        return [{'role': 'user', 'content': 'hi'}]


def test_stream_chat_completions_normalizes_usage_before_yielding(models, monkeypatch):
    monkeypatch.setattr(client, '_open_stream', lambda *a, **k: _FakeResponse())
    lines = [
        b'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}',
        b'data: ' + __import__('json').dumps(
            {'choices': [], 'usage': QWEN_IMPLICIT_HIT}).encode(),
        b'data: [DONE]',
    ]
    monkeypatch.setattr(client, '_iter_stream_lines',
                        lambda resp, idle, **k: iter(lines))
    events = list(client.stream_chat_completions(_FakeSeq(), model=QWEN))
    usage = [e for e in events if e.get('type') == 'usage']
    assert len(usage) == 1
    assert usage[0]['usage']['prompt_cache_hit_tokens'] == 1024
    assert usage[0]['usage']['prompt_cache_miss_tokens'] == 849


@pytest.mark.parametrize('api_type,profile,native_effort', [
    ('responses', 'openai', 'max'),
    ('completion', 'deepseek', 'xhigh'),
    ('completion', 'none', None),
])
def test_ultra_only_changes_the_outbound_reasoning_request(monkeypatch, api_type, profile, native_effort):
    cfg = {'id': 'offline', 'api_model': 'offline', 'api_type': api_type,
           'reasoning_profile': profile, 'endpoint': 'https://example.invalid/v1',
           'max_output_tokens': 4096}
    monkeypatch.setattr(client, 'model_config', lambda model: cfg)
    requests = []

    def open_stream(url, **kwargs):
        requests.append(kwargs['json'] if 'json' in kwargs else json.loads(kwargs['data']))
        return _FakeResponse()

    monkeypatch.setattr(client, '_open_stream', open_stream)
    lines = ([b'data: {"type":"response.completed","response":{"output":[]}}']
             if api_type == 'responses' else [
                 b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}', b'data: [DONE]',
             ])
    monkeypatch.setattr(client, '_iter_stream_lines', lambda *args, **kwargs: iter(lines))
    seq = MessageSeq()
    seq.system('Role instructions')
    seq.user('Task')
    before = seq.to_list()

    list(client.stream_completions(seq, model='offline', effort='ultra', thinking=False))
    list(client.stream_completions(seq, model='offline', effort='max'))
    ultra, plain = requests
    if api_type == 'responses':
        assert ultra['reasoning']['effort'] == native_effort
        assert ultra['max_output_tokens'] == plain['max_output_tokens'] == 4096
        message_key = 'input'
    else:
        assert ultra.get('reasoning_effort') == native_effort
        if native_effort is not None:
            assert ultra['thinking'] == {'type': 'enabled'}
        else:
            assert 'thinking' not in ultra
        assert ultra['max_tokens'] == plain['max_tokens'] == 4096
        message_key = 'messages'
    assert ultra[message_key][0]['content'] == 'Role instructions\n\n' + client.ULTRA_REASONING_GUIDE
    assert plain[message_key][0]['content'] == 'Role instructions'
    assert ultra[message_key][1:] == plain[message_key][1:]
    assert seq.to_list() == before


def test_ultra_adds_one_system_message_when_none_exists():
    seq = MessageSeq()
    seq.user('Task')
    messages = client.api_messages(seq, ultra=True)
    assert messages == [
        {'role': 'system', 'content': client.ULTRA_REASONING_GUIDE},
        *client.api_messages(seq),
    ]


# ── 回归：Responses 路径未受影响 ────────────────────────────
def test_responses_usage_mapping_unchanged():
    u = client._responses_usage({
        'input_tokens': 1000, 'output_tokens': 30, 'total_tokens': 1030,
        'input_tokens_details': {'cached_tokens': 800, 'cache_write_tokens': 120},
    })
    assert u['prompt_cache_hit_tokens'] == 800
    assert u['prompt_cache_miss_tokens'] == 200
    assert u['prompt_cache_write_tokens'] == 120
