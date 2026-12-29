"""Sanitized SIWC diagnostics and optional Codex usage hints. No extra network calls."""
from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
from collections import OrderedDict

from observability import emit

USAGE = 'https://chatgpt.com/settings/usage'
LIMIT = 'subscription_sharing_usage_limit_exceeded'
TERMINAL_REFRESH = frozenset({
    'invalid_grant', 'invalid_refresh_token', 'refresh_token_expired',
    'refresh_token_reused', 'refresh_token_invalidated', 'token_expired',
})
TEMPORARY = {'subscription_sharing_user_unavailable', 'subscription_sharing_usage_unavailable'}
MESSAGES = {
    'subscription_sharing_invalid_user': '未能验证套餐所属账号，请核对所选工作区与授权',
    'subscription_sharing_user_not_eligible': '该账号或工作区无法使用套餐，请核对资格或组织策略',
    'subscription_sharing_user_unavailable': '账号或工作区信息暂时不可用，请稍后重试',
    'subscription_sharing_route_not_supported': '该接口不支持 ChatGPT 套餐，请检查请求地址',
    'subscription_sharing_unsupported_capability': '该功能不支持 ChatGPT 套餐，请检查请求参数',
    'subscription_sharing_usage_unavailable': '暂时无法查询用量，请稍后重试',
    LIMIT: '套餐或本应用已达到用量上限，请查看 ' + USAGE,
    'chatpass_v2_scope_not_authorized': '该操作缺少授权，请检查授予的权限',
    'chatpass_v2_invalid_authorization_context': '授权上下文不匹配，请检查工作区与应用配置',
    'insufficient_scope': '授权范围不足，请在模型源设置中重新申请套餐权限',
    'invalid_client': '应用注册无效，请检查 Client ID 与注册配置',
    'invalid_token': '访问凭据未被接受，请检查账号与授权',
    'access_token_expired': '访问令牌已过期，下次请求将尝试续期',
    'token_expired': '访问令牌已过期，下次请求将尝试续期',
    'subscription_sharing_client_not_enabled': '此应用尚未开通套餐调用，请检查应用准入状态',
}
PLAN_NAMES = {k.lower(): k for k in ('Free', 'Go', 'Plus', 'Pro', 'Team', 'Business',
                                    'Enterprise', 'Edu', 'Plus Lite', 'Pro Lite')}


def plan_name(raw):
    return PLAN_NAMES.get(raw.lower().replace('_', ' ')) if isinstance(raw, str) else None


def signed_plan(claims):
    auth = claims.get('https://api.openai.com/auth')
    return plan_name(auth.get('chatgpt_plan_type')) if isinstance(auth, dict) else None


def diagnostics(body, headers):
    """Extract only structured identifiers. Never forward free-form upstream detail."""
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            body = {}
    root = body if isinstance(body, dict) else {}
    data = root.get('response') if isinstance(root.get('response'), dict) else root
    err = data.get('error')
    detail = err if isinstance(err, dict) else data
    code = err if isinstance(err, str) else detail.get('code')
    if not code and isinstance(data.get('incomplete_details'), dict):
        code = data['incomplete_details'].get('reason')
    result = {}
    for key, value in (('code', code), ('param', detail.get('param')),
                       ('request_id', headers.get('x-request-id'))):
        if isinstance(value, str) and re.fullmatch(r'[\w.\[\]:-]{1,100}', value, re.ASCII):
            result[key] = value
    return result


def explain(info, status):
    code = info.get('code', '').replace('subscription_sharing_v2_', 'subscription_sharing_')
    fallback = {401: '未通过身份或权限检查，请核对账号和授权范围',
                403: '访问受限，请核对应用权限、工作区策略和服务地区',
                407: '代理认证失败，请检查代理设置',
                429: '请求过于频繁，请稍后重试', 503: '服务暂时不可用，请稍后重试'}
    return MESSAGES.get(code, fallback.get(status, 'ChatGPT 请求失败'))


# Short-lived per-credential display data only. No token, raw event or header is retained.
_snapshots = OrderedDict()
_lock = threading.Lock()


def _key(provider, token):
    return provider, hashlib.sha256(token.encode()).digest()


def observe(provider, token, *, headers=None, event=None, limit=False):
    now = time.time()
    event = event or {}
    headers = headers or {}
    if event and event.get('type') != 'codex.rate_limits':
        return
    family = event.get('metered_limit_name') or event.get('limit_name')
    limits = event.get('rate_limits') if family in (None, 'codex') else None
    update = {}
    label = plan_name(event.get('plan_type'))
    if label:
        update['type'] = label
    if limit:
        update['limited_at'] = now
    credits = event.get('credits')
    if not isinstance(credits, dict):
        credits = {'balance': headers.get('x-codex-credits-balance'),
                   'unlimited': headers.get('x-codex-credits-unlimited')}
    balance = credits.get('balance')
    if str(credits.get('unlimited')).lower() == 'true':
        update['credits'] = {'balance': '不限', 'observed': now}
    elif isinstance(balance, str) and re.fullmatch(r'[0-9]{1,12}(?:[.][0-9]{1,8})?', balance):
        update['credits'] = {'balance': balance, 'observed': now}
    for kind in ('primary', 'secondary'):
        window = limits.get(kind) if isinstance(limits, dict) else None
        if not isinstance(window, dict):
            prefix = 'x-codex-' + kind + '-'
            window = {k: headers.get(prefix + k.replace('_', '-'))
                      for k in ('used_percent', 'window_minutes', 'reset_at')}
        try:
            used = float(window['used_percent'])
            minutes = int(window.get('window_minutes') or 0)
            reset = int(window.get('reset_at') or 0)
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if (not math.isfinite(used) or not 0 <= used <= 100 or not 0 <= minutes <= 525600
                or (reset and not now < reset <= now + 366 * 86400)
                or not (used or minutes or reset)):
            continue
        update[kind] = dict(remaining=round(100 - used, 2), minutes=minutes,
                            reset=reset, observed=now)
    if update:
        key = _key(provider, token)
        with _lock:
            entry = _snapshots.pop(key, {})
            entry.update(update)
            _snapshots[key] = entry
            if len(_snapshots) > 64:
                _snapshots.popitem(last=False)
        if limit:
            emit('plan.limit.observed', level='WARNING', error_code=LIMIT)


def summary(profile):
    token = profile['tokens']['access_token']
    with _lock:
        snapshot = dict(_snapshots.get(_key(profile['provider'], token), {}))
    now = time.time()
    windows = []
    for kind in ('primary', 'secondary'):
        w = snapshot.get(kind)
        if w and 0 <= now - w['observed'] < 900 and (not w['reset'] or w['reset'] > now):
            windows.append(dict(w, kind=kind))
    credits = snapshot.get('credits')
    if credits and not 0 <= now - credits['observed'] < 900:
        credits = None
    return dict(type=snapshot.get('type') or plan_name(profile.get('plan')), windows=windows, credits=credits,
                limited=0 <= now - snapshot.get('limited_at', 0) < 900)
