"""Single writer, finite queue, no root logger or third-party handlers."""
from collections import deque
from contextlib import contextmanager
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import sys
import threading
import time
import uuid

from .events import bind, make_record, snapshot

_LEVELS = {k: getattr(logging, k) for k in ('DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL')}
_lock = threading.Lock()
_active = None
_SLOW_SECONDS = 10


def _console(line):
    try:
        print(line, file=sys.stderr, flush=True)
    except Exception:
        pass


class _File(RotatingFileHandler):
    def handleError(self, record):
        # logging's default handler prints exception text and physical paths to stderr.
        raise OSError('diagnostics unavailable') from None


class _Writer:
    def __init__(self, folder, threshold, capacity, max_bytes, backups):
        self.instance = uuid.uuid4().hex
        self.folder = folder
        self.threshold = threshold
        self.capacity = max(8, capacity)
        self.max_bytes = max_bytes
        self.backups = backups
        self.cv = threading.Condition()
        self.records = deque()
        self.dropped = 0
        self.watches = {}
        self.stopping = False
        self.files = {}
        self.retry_after = {}
        self.thread = threading.Thread(target=self._listen, name='diagnostics', daemon=True)

    def put(self, data):
        with self.cv:
            if self.stopping:
                return
            urgent = _LEVELS[data['level']] >= logging.ERROR
            if len(self.records) >= self.capacity:
                self.dropped += 1
                if not urgent:
                    return
                self.records.popleft()  # retain newest error on sustained overload
            elif not urgent and len(self.records) >= self.capacity - max(1, self.capacity // 16):
                self.dropped += 1  # reserve the last slots for errors
                return
            self.records.append(data)
            self.cv.notify()

    def _write(self, name, record):
        now = time.monotonic()
        if now < self.retry_after.get(name, 0):
            return
        try:
            if name not in self.files:
                self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
                self.files[name] = _File(self.folder / (name + '.jsonl'), encoding='utf-8',
                    maxBytes=self.max_bytes * (2 if name == 'model' else 1), backupCount=self.backups)
            self.files[name].emit(record)
            self.retry_after.pop(name, None)
        except Exception:
            self.retry_after[name] = now + 30
            _console('WARNING diagnostics.sink_unavailable ' + name)

    def _publish(self, data):
        try:
            line = json.dumps(data, ensure_ascii=True, allow_nan=False, separators=(',', ':'))
            level = _LEVELS[data['level']]
            record = logging.LogRecord('nyaliv3', level, '', 0, line, (), None)
            self._write('app', record)
            if data['event'].startswith('model.') or data.get('operation', '').startswith('model.'):
                self._write('model', record)
            if level >= logging.ERROR:
                self._write('error', record)
            if level >= logging.WARNING or 'app' in self.retry_after:
                _console(line)
        except Exception:
            _console('WARNING diagnostics.invalid_record')

    def _check_tools(self, now):
        if self.threshold > logging.WARNING:
            return
        with self.cv:
            watches = list(self.watches.values())
        for watch in watches:
            start, cancel, fields, reported = watch
            try:
                waiting = cancel is not None and cancel.is_set()
                if not waiting and now - start < _SLOW_SECONDS:
                    continue
                event = 'tool.cancel_wait' if waiting else 'tool.slow'
                if event in reported:
                    continue
                reported.add(event)
                with bind(**fields):
                    self._publish(make_record(self.instance, event, 'WARNING', None,
                                             {'elapsed_ms': int((now-start)*1000)}))
            except Exception:
                continue

    def _listen(self):
        next_tick = 0
        try:
            while True:
                with self.cv:
                    if not self.records and not self.stopping:
                        self.cv.wait(0.5)
                    if not self.records and self.stopping and not self.dropped:
                        break
                    data = self.records.popleft() if self.records else None
                    now = time.monotonic()
                    tick = now >= next_tick or (self.stopping and bool(self.dropped))
                    dropped = self.dropped if tick else 0
                    self.dropped -= dropped
                if data:
                    self._publish(data)
                if dropped:
                    self._publish(make_record(self.instance, 'diagnostics.dropped', 'WARNING', None, {'count': dropped}))
                if tick:
                    next_tick = now + 0.5
                    self._check_tools(now)
        finally:
            for handler in self.files.values():
                try:
                    handler.close()
                except Exception:
                    pass


def configure(directory=None, *, level=None, capacity=4096, max_bytes=10*1024*1024, backups=5):
    """One owner per service process. Multiple factories must not open competing writers."""
    global _active
    with _lock:
        if _active is not None and _active.thread.is_alive():
            return _active
        try:
            folder = Path(directory or os.getenv('NYALIV3_LOG_DIR') or '.nyaliv3/logs').absolute()
            threshold = _LEVELS.get((level or os.getenv('NYALIV3_LOG_LEVEL', 'INFO')).upper(), logging.INFO)
            writer = _Writer(folder, threshold, capacity, max_bytes, backups)
            writer.thread.start()
            _active = writer
            return writer
        except Exception:
            _console('WARNING diagnostics.init_failed')
            return None


def configure_cli(name):
    # A separate CLI must not rotate a running server's open files on Windows.
    base = os.getenv('NYALIV3_LOG_DIR') or '.nyaliv3/logs'
    return configure(Path(base) / name)


def shutdown(timeout=2.0):
    global _active
    with _lock:
        writer = _active
        if not writer:
            return
        with writer.cv:
            writer.stopping = True
            writer.cv.notify_all()
        writer.thread.join(timeout)
        if not writer.thread.is_alive():
            _active = None


def emit(event, *, level='INFO', exc=None, **fields):
    try:
        writer = _active
        if not writer or _LEVELS[level] < writer.threshold:
            return
        data = make_record(writer.instance, event, level, exc, fields)
        if data:
            writer.put(data)
    except Exception:
        pass


@contextmanager
def watch_tool(cancel_event):
    writer = _active
    key = object()
    if writer:
        with writer.cv:
            writer.watches[key] = (time.monotonic(), cancel_event, snapshot(), set())
    try:
        yield
    finally:
        if writer:
            with writer.cv:
                writer.watches.pop(key, None)
