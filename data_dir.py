"""运行数据目录名（默认 ``.nyaliv3``）。

图片、附件、浏览器截图、超长工具结果落盘目录以及全局 Skill 目录都使用
同一个目录名。目录名可在「设置 → 个性化」中修改；这里保存进程内当前值，
由应用启动和设置保存时更新，所有使用点通过 :func:`data_dir_name` 读取。
"""
from __future__ import annotations

import re
import threading

DEFAULT_DATA_DIR = '.nyaliv3'
# 必须是以 "." 开头的单层目录名，避免与项目里的普通目录（如 src）撞名。
_NAME_RE = re.compile(r'\.[A-Za-z0-9_][A-Za-z0-9_.-]{0,62}')
_RESERVED = frozenset({'.git', '.hg', '.svn'})

_lock = threading.Lock()
_current = DEFAULT_DATA_DIR


def is_valid_data_dir(name: object) -> bool:
    return (isinstance(name, str) and _NAME_RE.fullmatch(name) is not None
            and name.lower() not in _RESERVED and not name.endswith('.'))


def data_dir_name() -> str:
    with _lock:
        return _current


def set_data_dir_name(name: object) -> str:
    """设置当前目录名；非法值回退默认，返回实际生效的值。"""
    global _current
    value = name if is_valid_data_dir(name) else DEFAULT_DATA_DIR
    with _lock:
        _current = value
    return value
