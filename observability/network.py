"""Observe the transport call, not the response body or its iterator."""
import time
from .config import emit


def network_call(operation, call, /, *args, **kwargs):
    started = time.monotonic()
    response = error = None
    try:
        response = call(*args, **kwargs)
        return response
    except Exception as exc:
        error = exc
        raise
    finally:
        try:
            method = kwargs.get('method') or getattr(call, '__name__', '')
            if method == 'request' and args:
                method = args[0]
            method = method.upper() if isinstance(method, str) else ''
            status = getattr(response, 'status_code', None)
            bad = type(status) is int and status >= 400
            emit('network.failed' if error is not None else 'network.response',
                 level='WARNING' if bad or error is not None else 'INFO', exc=error,
                 method=method if method in ('GET','POST','PUT','PATCH','HEAD','DELETE','OPTIONS') else 'other',
                 operation=operation, http_status=status, streaming=bool(kwargs.get('stream')),
                 elapsed_ms=round((time.monotonic() - started) * 1000))
        except Exception:
            pass  # introspection must not mask original errors (or consume streaming responses)
