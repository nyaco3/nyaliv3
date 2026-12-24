"""显式启用的本地资产：同根目录的角色与配置共用一把文件锁。"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import weakref
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

if os.name == 'nt':
    import msvcrt
else:
    import fcntl

_local = threading.local()
_guards = weakref.WeakValueDictionary()
_guards_lock = threading.Lock()
_FILES = {'personalization': 'personalization.json', 'highlight': 'highlight.json',
          'subagent': 'subagents.json'}


@contextmanager
def asset_lock(root: str | os.PathLike) -> Iterator[None]:
    """同步代码专用；同线程可重入。锁文件长期保留，关闭描述符释放锁。"""
    root = Path(root).resolve()
    key = (os.getpid(), root)
    if not hasattr(_local, 'held'):
        _local.held = set()
    if key in _local.held:
        yield
        return
    root.mkdir(parents=True, exist_ok=True)
    # Windows LK_LOCK 的竞争重试间隔为一秒，进程内先排队，避免线程争抢文件锁。
    with _guards_lock:
        guard = _guards.setdefault(key, threading.Lock())
    with guard, (root / '.assets.lock').open('a+b') as stream:
        if os.name == 'nt':
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        _local.held.add(key)
        try:
            yield
        finally:
            _local.held.remove(key)


class ConfigError(ValueError):
    """文件损坏或版本不兼容，不允许覆盖。"""


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ConfigError('重复字段')
    return result


def _path(root: Path, namespace: str) -> Path:
    path = root / 'config' / _FILES[namespace]
    if path.parent.resolve() != path.parent or path.is_symlink():
        raise ConfigError('配置路径不允许重定向')
    return path


def read_config(root: Path, namespace: str) -> dict[str, Any]:
    """调用方持有 asset_lock；仅文件不存在时视为空配置。"""
    path = _path(root, namespace)
    try:
        doc = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=_unique_object)
        if (not isinstance(doc, dict) or set(doc) != {'version', 'data'}
                or type(doc['version']) is not int or doc['version'] != 1
                or not isinstance(doc['data'], dict) or not doc['data']):
            raise ConfigError('不支持的版本或结构')
        json.dumps(doc, ensure_ascii=False, allow_nan=False).encode('utf-8')
        return doc['data']
    except FileNotFoundError:
        return {}
    except (ValueError, RecursionError) as exc:
        raise ConfigError(f'{path.name} 损坏或版本不兼容，拒绝覆盖') from exc


def write_config(root: Path, namespace: str, data: dict[str, Any]) -> None:
    """调用方在同一次 asset_lock 内完成读取、校验和合并。"""
    path = _path(root, namespace)
    raw = json.dumps({'version': 1, 'data': data}, ensure_ascii=False, indent=2, allow_nan=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    out = tempfile.NamedTemporaryFile(dir=path.parent, prefix=f'.{path.name}.',
                                      suffix='.tmp', delete=False)
    temp = Path(out.name)
    try:
        with out:
            out.write((raw + '\n').encode('utf-8'))
            out.flush()
            os.fsync(out.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
