"""Only bounded, structured primitives cross the queue. Never render an exception."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import hashlib
import math
import re
import secrets

_context = ContextVar('diagnostics', default={})
_KEY = secrets.token_bytes(16)
_ID = set('conversation_id root_run_id run_id request_id invocation_id task_id tool_call_id scope_id pending_id retry_id'.split())
_NUMBER = set('round attempt elapsed_ms wait_ms retries delay_ms http_status exit_code count size_bytes input_tokens output_tokens redirects timeout_ms first_output_ms'.split())
_ENUM = set('protocol scope status kind reason error_code operation method phase mode'.split())
_BOOL = set('usage_received partial retryable streaming manual continuation'.split())
_SAFE = re.compile(r'[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*){0,5}', re.I)
_SENSITIVE = re.compile(r'(?i)(?:\bsk[-_]|bearer|cookie|secret|password|authorization|eyJ[A-Za-z0-9]{6})')
_TOOLS = frozenset('list_dir read_file write_file edit_file create_dir copy_file move_file delete_file glob grep file_info simple_question shell_exec shell_get_output shell_send_input shell_kill http_request browser_open browser_action browser_inspect browser_screenshot browser_close subagent todo schedule visualize fold_context read_image generate_image convert_to_markdown skill user_memory'.split())


def snapshot():
    return dict(_context.get())


@contextmanager
def bind(**fields):
    token = _context.set({**_context.get(), **fields})
    try:
        yield
    finally:
        _context.reset(token)


def _ref(value):
    return hashlib.blake2s(value[:512].encode('utf-8', 'replace'), key=_KEY, digest_size=10).hexdigest()


def _tag(value):
    return (type(value) is str and len(value) <= 80 and _SAFE.fullmatch(value)
            and not _SENSITIVE.search(value))


def _fields(values):
    for k, v in values.items():
        if v is None:
            continue
        if k in _ID and type(v) is str and v:
            # Keep internal UUIDs searchable against the usage ledger, never expose capabilities.
            if k in ('invocation_id', 'run_id', 'root_run_id', 'request_id') and re.fullmatch(
                    r'[a-f0-9]{32}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}', v):
                yield k, v
            else:
                yield k, _ref(v)
        elif k == 'model' and type(v) is str:
            yield 'model_ref', _ref(v)
        elif k == 'tool' and type(v) is str:
            yield k, v if v in _TOOLS else 'other'
        elif k == 'status' and type(v) is int and 100 <= v < 600:
            yield 'http_status', v
        elif k in _NUMBER and type(v) in (int, float) and abs(v) < 1e18 and math.isfinite(v):
            yield k, v
        elif k in _BOOL and type(v) is bool:
            yield k, v
        elif k in _ENUM and _tag(v):
            yield k, v
        elif k == 'route' and type(v) is str and re.fullmatch(r'/[A-Za-z0-9_./<>:-]{0,180}', v):
            yield k, v  # Flask rule template only, never request.path


def make_record(instance, event, level, exc, fields):
    if not _tag(event):
        return None
    data = dict(_fields({**_context.get(), **fields}))
    data.update(timestamp=datetime.now(timezone.utc).isoformat(timespec='milliseconds'),
                instance_id=instance, level=level, event=event)
    if exc is not None:
        name = type(exc).__name__
        data['error_type'] = name if _tag(name) else 'Exception'
        tb = exc.__traceback__ if isinstance(exc, BaseException) else None
        frames = []
        while tb is not None:
            frame = tb.tb_frame
            module = frame.f_globals.get('__name__')
            func = frame.f_code.co_name.lstrip('_')
            if _tag(module) and _tag(func):
                frames.append([module, func, tb.tb_lineno])
            tb = tb.tb_next
        if frames:
            data['stack'] = frames[-8:]
    return data
