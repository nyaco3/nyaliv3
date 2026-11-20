"""Responses 流错误中的 Retry-After：离线模拟 SSE，不请求真实上游。"""
from contextlib import contextmanager
import json
from types import SimpleNamespace

import pytest

import client
from message import MessageSeq
from server import model_retry


@pytest.mark.parametrize(('wrap', 'headers', 'seconds'), [
    (lambda error: {'type': 'error', 'error': error},
     {'retry-after-ms': '327000', 'retry-after': '327'}, 327),
    (lambda error: {'type': 'error', **error},
     {'Retry-After-Ms': '1250', 'Retry-After': '2'}, 1.25),
    (lambda error: error, {'retry-after-ms': 'NaN', 'Retry-After': '37'}, 37),
    (lambda error: {'type': 'response.failed', 'response': {'error': error}},
     {'retry-after-ms': '-5', 'retry-after': '42'}, 42),
    (lambda error: {'type': 'error', 'error': error}, {'retry-after': 'inf'}, None),
    (lambda error: {'type': 'error', 'error': error}, {'retry-after-ms': 0}, 0),
])
def test_overload_preserves_stream_retry_hint(monkeypatch, wrap, headers, seconds):
    error = {'code': 'server_is_overloaded', 'headers': headers, 'message': 'overload'}

    @contextmanager
    def open_stream(*args, **kwargs):
        yield SimpleNamespace(status_code=200)

    def iterate(*args, **kwargs):
        yield ('data: ' + json.dumps(wrap(error))).encode()
        # 明确过载错误后即便 socket 异常，也不能把它降成普通网络中断。
        raise ConnectionError('upstream socket closed')

    monkeypatch.setattr(client, '_open_stream', open_stream)
    monkeypatch.setattr(client, '_iter_stream_lines', iterate)
    monkeypatch.setattr(client, 'model_config', lambda _: {
        'id': 'offline', 'api_model': 'offline', 'source_id': 1,
        'endpoint': 'https://offline.invalid/v1', 'api_key': '', 'api_type': 'responses',
    })
    seq = MessageSeq()
    seq.user('offline')
    with pytest.raises(client.ModelStreamIncomplete) as capture:
        list(client.stream_responses(seq, model='offline'))
    assert capture.value.retry_after == seconds
    decision = model_retry.classify_model_error(capture.value)
    assert decision.retryable
    assert decision.code == model_retry.CODE_UPSTREAM
    assert decision.retry_after == seconds
