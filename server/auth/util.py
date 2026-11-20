"""Small bounded codecs shared by the file, protocol and CLI boundaries."""
from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import secrets
import unicodedata
from typing import Any

from .errors import invalid

B64_RE = re.compile(r"^[A-Za-z0-9_-]*$")
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,160}$")


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64(value: Any, *, minimum: int = 1, maximum: int = 8192) -> bytes:
    if not isinstance(value, str) or len(value) > ((maximum + 2) // 3) * 4:
        raise invalid()
    if not B64_RE.fullmatch(value):
        raise invalid()
    try:
        decoded = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    except (ValueError, TypeError):
        raise invalid() from None
    if not minimum <= len(decoded) <= maximum or b64(decoded) != value:
        raise invalid()
    return decoded


def digest(data: bytes | str) -> str:
    return hashlib.sha256(data.encode("utf-8") if isinstance(data, str) else data).hexdigest()


def opaque(size: int = 32) -> str:
    return b64(secrets.token_bytes(size))


def canonical(value: Any) -> bytes:
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise invalid() from None


def strict_json(raw: bytes | str, *, maximum: int = 65536) -> Any:
    if len(raw) > maximum:
        raise invalid("认证数据超过大小限制")

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result

    def no_constant(_):
        raise ValueError("nonfinite number")

    def finite_float(text):
        value = float(text)
        if not math.isfinite(value):
            raise ValueError("nonfinite number")
        return value

    try:
        # JSON at all auth boundaries is UTF-8, never Python's implicit
        # UTF-16/32 auto-detection. BOMs and unpaired escaped surrogates fail.
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        text.encode("utf-8")
        value = json.loads(text, object_pairs_hook=pairs, parse_constant=no_constant, parse_float=finite_float)
        canonical(value)  # Also validates Unicode produced by JSON escapes.
        return value
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise invalid() from None


def identifier(value: Any) -> str:
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        raise invalid()
    return value


def name(value: Any) -> str:
    if not isinstance(value, str):
        raise invalid("凭据名称必须是文本")
    value = value.strip()
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise invalid("凭据名称不是有效 Unicode 文本") from None
    if (not 1 <= len(value) <= 100
            or any(unicodedata.category(c) in ("Cc", "Cf", "Cs") for c in value)):
        raise invalid("凭据名称须为 1–100 个可显示字符")
    return value


def timestamp(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 253402300799:
        raise invalid()
    return value
