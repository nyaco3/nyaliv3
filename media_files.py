"""Responses 媒体上传。缓存仅保留短期远端引用，不保存密钥、原始字节或本地路径。"""
from __future__ import annotations

import base64
import hashlib
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future
from urllib.parse import urlsplit, urlunsplit

import requests

from model_proxy import proxy_errors, proxy_kwargs
from model_sources import strip_endpoint_suffix
from observability import emit, network_call

AUDIO_URL_LIMIT = 50 * 1024 * 1024
INLINE_LIMIT = 512 * 1024 * 1024
_CACHE_TTL = 1800
_CACHE_LIMIT = 512
_cache = OrderedDict()
_pending: dict[tuple, Future] = {}
_lock = threading.Lock()


def video_enabled(cfg):
    return bool(cfg.get('api_type') == 'responses' and cfg.get('supports_file_api')
                and cfg.get('supports_video'))


def _upload(url, key, data, mime, filename, *, cfg):
    headers = {'Accept': 'application/json'}
    if key:
        headers['Authorization'] = 'Bearer ' + key
    # 不跟随重定向，避免由 307/308 把附件转发给另一主机。
    try:
        with proxy_errors(cfg), network_call('media.upload', requests.post, url,
            data={'purpose': 'user_data'}, headers=headers, files={'file': (filename, data, mime)},
            timeout=(15, 300), allow_redirects=False, **proxy_kwargs(cfg),
        ) as resp:
            if not 200 <= resp.status_code < 300:
                raise RuntimeError(f'Files API 上传失败（HTTP {resp.status_code}），请检查模型连接和文件大小')
            result = resp.json()
    except (requests.RequestException, ValueError) as exc:
        raise RuntimeError('Files API 连接失败或响应不是 JSON') from exc
    fid = result.get('id') if isinstance(result, dict) else None
    if not isinstance(fid, str) or not fid.strip() or len(fid.encode('utf-8')) > 64:
        raise RuntimeError('Files API 未返回有效的文件 ID')
    ttl = _CACHE_TTL
    expiry = result.get('expires_at')
    if isinstance(expiry, (float, int)):
        ttl = min(ttl, expiry - time.time() - 30)
    return fid, ttl


def file_id(cfg, data, mime, filename):
    """同一连接、凭据和媒体内容共享一次上传；不持锁执行网络请求。"""
    if cfg.get('api_type') != 'responses' or not cfg.get('supports_file_api'):
        raise ValueError('当前模型未启用 File API')
    parts = urlsplit(strip_endpoint_suffix(cfg['endpoint']))
    url = urlunsplit((parts.scheme, parts.netloc, parts.path + '/files', parts.query, ''))
    key = cfg.get('api_key') or ''
    if str(cfg.get('provider', '')).startswith('chatgpt:'):
        raise ValueError('ChatGPT 套餐不支持 Files API 上传')
    scope = (cfg.get('source_id'), cfg.get('reasoning_revision'),
             hashlib.sha256((url + '\0' + key).encode()).digest(), mime,
             hashlib.sha256(data).digest())
    with _lock:
        entry = _cache.get(scope)
        if entry and entry[1] > time.monotonic():
            _cache.move_to_end(scope)
            cached_id = entry[0]
        else:
            cached_id = None
            future = _pending.get(scope)
            owner = future is None
            if owner:
                future = _pending[scope] = Future()
    if cached_id is not None:
        emit('media.upload.skipped', level='DEBUG', reason='cache_hit')
        return cached_id
    if not owner:
        emit('media.upload.skipped', level='DEBUG', reason='in_flight')
        return future.result(timeout=330)
    try:
        fid, ttl = _upload(url, key, data, mime, filename, cfg=cfg)
        if ttl > 0:
            with _lock:
                _cache[scope] = (fid, time.monotonic() + ttl)
                _cache.move_to_end(scope)
                while len(_cache) > _CACHE_LIMIT:
                    _cache.popitem(last=False)
        future.set_result(fid)
    except BaseException as exc:
        future.set_exception(exc)
        emit('media.upload.failed', level='WARNING', exc=exc)
        raise
    else:
        emit('media.upload.completed', status='cached' if ttl > 0 else 'uncached')
        return fid
    finally:
        with _lock:
            _pending.pop(scope, None)


def audio_prefix(mime, size):
    prefix = f'data:{mime};base64,'
    if len(prefix) + 4 * ((size + 2) // 3) > AUDIO_URL_LIMIT:
        raise ValueError('内联音频编码后超过 50 MiB，请缩短音频或启用 File API')
    return prefix


def audio_part(cfg, item, data):
    if cfg.get('api_type') != 'responses' or not cfg.get('supports_audio'):
        raise ValueError('当前模型未启用音频输入')
    mime = item['mime']
    if mime not in {'audio/wav', 'audio/mpeg', 'audio/mp4', 'audio/webm', 'audio/ogg'}:
        raise ValueError('不支持该音频编码，请使用 WAV、MP3、M4A、WebM 或 Ogg')
    part = {'type': 'input_audio'}
    if cfg.get('supports_file_api'):
        part['file_id'] = file_id(cfg, data, mime, item['name'])
    else:
        prefix = audio_prefix(mime, len(data))
        part['audio_url'] = prefix + base64.b64encode(data).decode('ascii')
    return part
