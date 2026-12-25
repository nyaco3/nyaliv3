"""连接源网络策略。只生成单次 requests 调用的参数，不修改进程代理设置。"""
from contextlib import contextmanager
import re
from urllib.parse import unquote, urlsplit

import requests
from urllib3.exceptions import LocationParseError
from urllib3.util import parse_url


def normalize_proxy(fields, saved=None):
    """仅 custom 可以复用已保存的秘密；切回 system/direct 同时清空地址。"""
    saved = saved or {}
    mode = fields.get('proxy_mode', saved.get('proxy_mode', 'system'))
    url = fields.get('proxy_url', '')
    if mode not in ('system', 'direct', 'custom') or not isinstance(url, str):
        raise ValueError('代理模式必须为 system、direct 或 custom，代理地址必须是字符串')
    url = url.strip()
    if mode != 'custom':
        if url:
            raise ValueError('仅指定代理模式可以填写代理地址')
        return {'proxy_mode': mode, 'proxy_url': ''}
    if not url and saved.get('proxy_mode') == 'custom':
        url = saved.get('proxy_url', '')
    if not url:
        raise ValueError('请填写代理 URL')
    # 不让解析器错误带着含凭据的原文进入 API、消息历史或日志。
    try:
        if (len(url) > 2048 or re.search(r'[\s\x00-\x1f\x7f\\?#]', url)
                or re.search(r'%(?![\da-fA-F]{2})', url)):
            raise ValueError
        p = urlsplit(url)
        if (p.scheme not in ('http', 'https', 'socks5', 'socks5h') or not p.hostname
                or p.path not in ('', '/') or p.netloc.count('@') > 1 or p.netloc.endswith(':')
                or p.port == 0 or (p.scheme.startswith('socks') and not p.port)):
            raise ValueError
        if '@' in p.netloc:
            if not p.username or p.password is None:
                raise ValueError
            for part in (p.username, p.password):
                decoded = unquote(part, errors='strict')
                if re.search(r'[\x00-\x1f\x7f]', decoded):
                    raise ValueError
                if p.scheme.startswith('http'):
                    decoded.encode('latin-1')  # requests HTTP Basic
        if not parse_url(url).host:
            raise ValueError
    except (ValueError, LocationParseError):
        raise ValueError('代理 URL 无效，请使用 http(s)://[用户名:密码@]主机:端口 或 socks5(h)://主机:端口') from None
    return {'proxy_mode': mode, 'proxy_url': p.scheme + '://' + p.netloc}


def proxy_kwargs(cfg):
    mode = (cfg or {}).get('proxy_mode', 'system')
    if mode == 'system':
        return {}
    # requests 会从环境补齐缺失的键，并删除值为 None 的键；空串则在重定向时也占位。
    # 显式代理不受 NO_PROXY 影响。每次新建字典，避免 Session 合并环境设置时串用。
    url = normalize_proxy(cfg)['proxy_url']
    return {'proxies': {'http': url, 'https': url, 'all': url}}


@contextmanager
def proxy_errors(cfg):
    """保留重试判断所需的异常类别，不透传含代理凭据的底层异常文本。"""
    try:
        yield
    except requests.RequestException as exc:
        if (cfg or {}).get('proxy_mode') != 'custom':
            raise
        errors = requests.exceptions
        if isinstance(exc, errors.InvalidSchema):
            raise errors.InvalidSchema('代理协议不可用，请检查 requests[socks] 依赖') from None
        for cls in (errors.ProxyError, errors.SSLError, errors.ConnectTimeout, errors.ReadTimeout,
                    errors.Timeout, errors.ConnectionError, errors.ChunkedEncodingError,
                    errors.RequestException):
            if isinstance(exc, cls):
                raise cls(f'指定代理下请求失败（{cls.__name__}），请检查代理与上游连接') from None
