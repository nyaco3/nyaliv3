"""Process-local diagnostics. Importing this package has no file/thread side effects."""
from .config import configure, shutdown, emit, watch_tool
from .events import bind, snapshot
from .network import network_call

__all__ = ['configure', 'shutdown', 'emit', 'watch_tool', 'bind', 'snapshot', 'network_call']
