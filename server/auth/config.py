"""Explicit deployment identity; never inferred from forwarded request headers."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
import ipaddress
import re

DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)


def loopback(host: str) -> bool:
    if isinstance(host, str) and host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def dns_name(host: object) -> bool:
    return (isinstance(host, str) and 1 <= len(host) <= 253
            and all(DNS_LABEL.fullmatch(label) for label in host.split(".")))


def _ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def normalize_origin(value: str) -> str:
    if (not isinstance(value, str) or not 1 <= len(value) <= 512
            or any(not 33 <= ord(c) <= 126 for c in value)
            or any(c in value for c in ("\\", "?", "#", "%"))):
        raise ValueError("origin 必须是完整且准确的 ASCII HTTP(S) origin")
    try:
        parsed = urlsplit(value)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment
                or parsed.netloc.endswith(":")):
            raise ValueError()
        host, port = parsed.hostname.lower(), parsed.port
        if port is not None and not 1 <= port <= 65535:
            raise ValueError()
        if not (_ip(host) or dns_name(host)) or host.endswith("."):
            raise ValueError()
        if _ip(host):
            host = str(ipaddress.ip_address(host))
    except ValueError:
        raise ValueError("origin 不能包含无效主机、路径、用户信息、查询或片段") from None
    if parsed.scheme == "http" and not loopback(host):
        raise ValueError("非回环认证 origin 必须使用 HTTPS")
    authority = f"[{host}]" if ":" in host else host
    if port is not None and port != (443 if parsed.scheme == "https" else 80):
        authority += f":{port}"
    return f"{parsed.scheme}://{authority}"


@dataclass(frozen=True)
class AuthConfig:
    mode: str = "local"
    origins: tuple[str, ...] = ("http://127.0.0.1:5002", "http://localhost:5002")
    rp_id: str | None = None
    key_file: str | Path = ".nyaliv3/authorized_keys.json"
    state_file: str | Path = ".nyaliv3/auth.sqlite3"

    def normalize(config: AuthConfig | Mapping | None = None, *, port: int | None = None) -> AuthConfig:
        """Normalize factory input without file/DB side effects.

        Deliberately a regular method: both AuthConfig.normalize(config) and
        config.normalize() preserve an authenticated instance. A classmethod
        would silently interpret the latter as None and downgrade to local.
        ``port`` only supplies defaults when no origins were provided.
        """
        if port is not None and (type(port) is not int or not 1 <= port <= 65535):
            raise ValueError("port 必须为 1–65535 的整数")
        if isinstance(config, AuthConfig):
            return config
        if config is None:
            values = {}
        elif isinstance(config, Mapping):
            values = dict(config)
            if set(values) - {"mode", "origins", "rp_id", "key_file", "state_file"}:
                raise ValueError("未知认证配置字段")
        else:
            raise TypeError("auth 配置必须为 AuthConfig、mapping 或 None")
        if port is not None and "origins" not in values:
            values["origins"] = (f"http://127.0.0.1:{port}", f"http://localhost:{port}")
        return AuthConfig(**values)

    def __post_init__(self):
        if self.mode not in ("local", "authenticated"):
            raise ValueError("mode 必须为 local 或 authenticated")
        if (not isinstance(self.origins, (tuple, list)) or not self.origins
                or len(self.origins) > 16):
            raise ValueError("须配置 1–16 个准确 origin")
        origins = tuple(dict.fromkeys(normalize_origin(item) for item in self.origins))
        if len({urlsplit(o).netloc for o in origins}) != len(origins):
            raise ValueError("同一个 Host 不能配置多个 scheme；代理后的 Cookie 身份必须无歧义")
        if self.mode == "local" and any(not loopback(urlsplit(o).hostname) for o in origins):
            raise ValueError("local 模式仅允许回环 origin")
        rp_id = self.rp_id
        if rp_id is None:
            rp_id = next((urlsplit(o).hostname for o in origins
                          if o.startswith("https://") and not _ip(urlsplit(o).hostname)), "localhost")
        if not dns_name(rp_id) or _ip(rp_id):
            raise ValueError("rp_id 必须为无尾点的小写 ASCII/IDNA DNS 主机名")
        hosts = {urlsplit(o).hostname for o in origins}
        # Parent-domain RP IDs are valid WebAuthn deployments. Exact configured
        # origins still gate every ceremony; browsers additionally enforce PSL.
        related = any(not _ip(host) and (host == rp_id or host.endswith("." + rp_id)) for host in hosts)
        if rp_id != "localhost" and (not related or ("." not in rp_id and rp_id not in hosts)):
            raise ValueError("rp_id 必须是配置 origin 的主机名或有效父域名")
        try:
            keys, state = Path(self.key_file).resolve(), Path(self.state_file).resolve()
        except (TypeError, ValueError, OSError, RuntimeError):
            raise ValueError("认证文件路径无效") from None
        if keys == state:
            raise ValueError("公钥配置和认证状态数据库不能是同一文件")
        object.__setattr__(self, "origins", origins)
        object.__setattr__(self, "rp_id", rp_id)
        object.__setattr__(self, "key_file", keys)
        object.__setattr__(self, "state_file", state)

    def webauthn_available(self, origin: str) -> bool:
        if origin not in self.origins:
            return False
        host = urlsplit(origin).hostname
        return not _ip(host) and (host == self.rp_id or host.endswith("." + self.rp_id))
