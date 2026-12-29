"""API 蓝图：Agent 后端接口（与前端 web 蓝图分离）。

接口：
    GET  /api/roles          —— 列出已注册的场景（key / name / description）
    GET  /api/cwd-options    —— 新建对话可选的工作目录（最近目录 / 进程当前目录 / 桌面）
    GET  /api/directories     —— 只读枚举主机磁盘与指定路径下的子目录（网页文件夹浏览器）
    GET  /api/groups         —— 列出会话分组（含组内会话数与未分组数量）
    POST /api/groups         —— 新建分组（{"name": str}）
    PATCH /api/groups/<gid>  —— 重命名分组（{"name": str}）
    DELETE /api/groups/<gid>?cascade=0|1 —— 删除分组（默认组内会话移回未分组；cascade=1 连会话一起删）
    GET  /api/conversations  —— 列出历史会话（分页，按最近更新倒序；page / page_size / group / has_more）
    GET  /api/conversations/search?q=...&limit=...&group=... —— 按标题/内容搜索会话（按最近更新倒序）
    POST /api/conversations  —— 新建会话（选择场景时调用；可选 cwd / group_id）
    POST /api/conversations/move —— 批量移动会话到分组（{"ids": [...], "group_id": str|null}）
    GET  /api/conversations/<id> —— 读取某会话的完整消息历史（兼容接口）
    GET  /api/conversations/<id>/history —— 最近页 / 更早页 / 尾部增量
    GET  /api/conversations/<id>/history/<index>?revision=N —— 单条完整公开消息
    POST /api/conversations/<id>/branch —— 从指定消息处创建独立分支会话
    PATCH /api/conversations/<id> —— 更新会话设置（标题 / 模型 / 强度 / 思考 / 工作目录 / 分组）
    DELETE /api/conversations/<id> —— 删除会话
    GET  /api/settings/permission —— 读取全局工具权限授予策略（模式 + 审批模型）
    PUT  /api/settings/permission —— 更新全局工具权限授予策略（同源写保护）
    GET  /api/settings/highlight —— 读取思维链关键词高亮规则（颜色 → 关键词列表）
    PUT  /api/settings/highlight —— 整体覆盖高亮规则（同源写保护）
    GET  /api/settings/subagent —— 读取子代理模型列表（模型 + 选用说明 + 可选推理强度）
    PUT  /api/settings/subagent —— 整体覆盖子代理模型列表（同源写保护）
    GET/PATCH /api/settings/personalization —— 读取 / 部分更新实例级个性化设置
    POST /api/chat           —— 运行 Agent，以 NDJSON 流式返回结果

已保存会话的请求只提交 append / edit / regenerate 操作和预期历史版本；
不关联会话时仍可提交独立的 role、model 和 messages（不持久化）。

响应（application/x-ndjson，每行一个 JSON，与 client.stream_completions 的 yield 格式一致）：
    {"type": "reasoning", "content": "..."}  # 可见详细 CoT（如 DeepSeek）
    {"type": "reasoning_summary", "content": "...", "item_id": "...",
     "summary_index": 0, "new": true}          # 隐式 CoT 摘要（如 GPT）
    {"type": "content",   "content": "..."}
    {"type": "tool", "id": "...", "index": 0, "name": "...", "content": "...", "new": true}
    {"type": "tool_result", "content": "...", "ok": true,
     "tool_call_id": "...", "raw_json": "{...}"}  # 友好提示 + 可检查的原始结果
    {"type": "finish",    "content": "stop" | "tool_calls"}
    {"type": "error",     "content": "..."}   # 仅服务端出错时出现
"""

from __future__ import annotations

import base64
import json
from .role_cards import MAX_CARD_BYTES
import os
import threading
import time

from contextlib import closing, contextmanager, nullcontext
from urllib.parse import urlparse
from uuid import uuid4

from flask import Blueprint, Response, current_app, jsonify, request, send_file, stream_with_context

import compaction
from artifacts import generated_image_path
from data_dir import set_data_dir_name
from client import (
    EFFORT_LEVELS,
    normalize_effort,
    resolve_effort_thinking,
)
from message import MessageSeq
from message_format import freeze_user_meta, reconcile_user_meta
from observability import emit, network_call
from .attachments import (AttachmentError, MAX_BATCH, local_path, register_attachments,
                          resolve_attachments, preview_path, read_media)
from . import context_usage, tool_policy
from tools import FOLD_CONTEXT_TOOL, VISUALIZE_TOOL
import re
import requests

from media_files import audio_prefix, video_enabled
from model_proxy import proxy_kwargs, proxy_errors
from model_sources import (
    validate_proxy,
    MODEL_ID_RE,
    ModelSourceError,
    ModelSourceExistsError,
    ModelSourceNotEmptyError,
    UnknownModelError,
    UnknownModelSourceError,
    models_endpoint,
)

from .engine import (pending_store, prepare_prompt, resume_agent, resume_interrupted_subagent,
                     run_agent, validate_pending_answer)
from .subagent import SUBAGENT_RESUME_NAMESPACE, interrupted_subagent_records
from .activity import conversation_activity
from .conversations import (
    GROUP_ALL, GROUP_NAME_MAX, GROUP_NONE, HISTORY_PAGE_MAX, HISTORY_PAGE_TURNS, HistoryConflict,
)
from .registry import RETIRED_ROLES, PromptRegistry
from .settings import (
    HIGHLIGHT_MAX_GROUPS,
    HIGHLIGHT_MAX_KEYWORD_LEN,
    HIGHLIGHT_MAX_KEYWORDS,
    MODE_AUTO,
    PERMISSION_MODES,
    SUBAGENT_EFFORTS,
    SUBAGENT_MAX_MODELS,
    SUBAGENT_MAX_NOTE_LEN,
    HighlightError,
    SubagentSettingsError,
    PersonalizationError,
    normalize_subagent_models,
)
from .skills import SkillError, SkillExistsError, SkillNotFoundError

VALID_EFFORTS = EFFORT_LEVELS
VALID_HISTORY_ROLES = ('user', 'assistant', 'tool', 'subagent')
HISTORY_CONFLICT = '会话历史已更新，请刷新后重试'
CONVERSATION_TITLE_MAX = 120
# 批量移动分组的单次会话数上限（防止超大请求体长时间占用写事务）
MOVE_IDS_MAX = 200
# 级联删除前枚举组内会话的分页上限（200/页，足够覆盖 4 万条）
GROUP_SCAN_MAX_PAGES = 200

bp = Blueprint('api', __name__)


def _schedule_manager():
    """返回当前 Flask app 独享的计划任务管理器。"""
    return current_app.config['SCHEDULE_MANAGER']


def _resolve_effort_thinking(model: str, effort: str, thinking: bool) -> tuple[str, bool]:
    """解析产品强度对应的原生参数及有效思考开关，并校验模型。"""
    return resolve_effort_thinking(model, effort, thinking)


def _validate_cwd(cwd: str | None) -> str | None:
    """校验会话工作目录；合法返回 None，非法返回错误描述。

    - None / 空字符串：合法（未设置 → 引擎回退 os.getcwd()）；
    - 非空字符串：必须是**已存在的目录**，否则拒绝（防止脏数据）。
    """
    if cwd is None:
        return None
    if not isinstance(cwd, str):
        return '字段 "cwd" 必须是字符串'
    cwd = cwd.strip()
    if not cwd:
        return None
    if not os.path.isdir(cwd):
        return f'工作目录不存在或不是目录：{cwd}'
    return None


def _desktop() -> str:
    """用户桌面目录（needs_cwd=False 的角色固定使用的工作目录）。"""
    return os.path.join(os.path.expanduser('~'), 'Desktop')


def _role_needs_cwd(reg: PromptRegistry, role: str) -> bool:
    """角色是否需要用户指定工作目录（ScenarioPrompt.needs_cwd，默认 True）。"""
    inst = reg.get(role)
    if inst is None:
        return True
    return bool(getattr(inst, 'needs_cwd', True))


def _resolve_cwd_for_role(
    reg: PromptRegistry, role: str, requested: str | None
) -> tuple[str, str | None]:
    """按角色需求解析会话工作目录。

    Args:
        requested: 请求 / 会话中携带的 cwd（可为 None / 空串）。

    Returns:
        (cwd, error)：cwd 为解析后的工作目录（可能为空串表示未设置）；
        error 非 None 时表示校验失败（调用方应直接拒绝请求）。
    """
    if not _role_needs_cwd(reg, role):
        # 角色不需要用户指定目录：固定桌面，忽略请求字段且不校验存在性
        return _desktop(), None
    cwd_error = _validate_cwd(requested)
    if cwd_error:
        return '', cwd_error
    return (requested or '').strip(), None


# Cross-origin access is intentionally disabled. The application-wide auth
# boundary owns Host/Origin, CSRF, cache and response security headers.


@bp.get('/roles')
def list_roles():
    reg: PromptRegistry = current_app.config['PROMPT_REGISTRY']
    roles = reg.describe()
    # visualize / fold_context 是 Web 运行时工具，不属于角色静态 tools；仅为显式开启
    # enable_visualization / enable_context_fold 的角色补充，保证能力清单与
    # prepare_prompt 一致。
    for key, info in roles.items():
        try:
            instance = reg.get(key)
        except Exception:
            instance = None
        if instance is None:
            continue
        runtime_tools = []
        if getattr(instance, 'enable_visualization', False):
            runtime_tools.append(VISUALIZE_TOOL)
        if getattr(instance, 'enable_context_fold', False):
            runtime_tools.append(FOLD_CONTEXT_TOOL)
        for tool in runtime_tools:
            tools = info.setdefault('tools', [])
            if tool.name not in tools:
                tools.append(tool.name)
            info.setdefault('tool_display_names', {})[tool.name] = tool.display_name
    return jsonify({'roles': roles})


@bp.get('/cwd-options')
def cwd_options():
    """返回新建对话时可选的工作目录（浏览器端拿不到本机路径，由后端提供）。

    返回：
        {"current": str, "desktop": str, "desktop_exists": bool, "recent": list[str]}
        current —— 服务进程当前工作目录 os.getcwd()；
        desktop —— 用户桌面目录 ~/Desktop（不存在时仍返回路径，desktop_exists=False，
                   前端可禁用该选项或允许自定义输入）；
        recent —— 最多 10 个存在的最近工作目录，按最近使用倒序。
    """
    desktop = os.path.join(os.path.expanduser('~'), 'Desktop')
    store = current_app.config['CONVERSATION_STORE']
    return jsonify({
        'current': os.getcwd(),
        'desktop': desktop,
        'desktop_exists': os.path.isdir(desktop),
        'recent': store.list_recent_cwds(),
    })


def _directory_roots() -> list[dict[str, str]]:
    """返回主机可访问的文件系统根入口；Windows 为盘符，其他平台为 `/`。"""
    if os.name != 'nt':
        return [{'name': '/', 'path': '/'}]
    roots: list[dict[str, str]] = []
    for code in range(ord('A'), ord('Z') + 1):
        path = f'{chr(code)}:\\'
        if os.path.isdir(path):
            roots.append({'name': f'{chr(code)}:', 'path': path})
    return roots


def _directory_origin_error() -> str | None:
    """目录枚举仅允许同源网页读取；无 Origin 的本机 CLI/测试客户端仍可访问。"""
    origin = request.headers.get('Origin')
    if not origin:
        return None
    parsed = urlparse(origin)
    if parsed.scheme not in ('http', 'https') or parsed.netloc != request.host:
        return '文件夹浏览器仅允许从当前服务页面读取目录'
    return None


@bp.get('/directories')
def list_directories():
    """只读枚举文件系统根入口或指定绝对路径下的直接子目录。

    不返回文件内容，也不创建、修改或删除任何路径。省略 ``path`` 时只返回
    可访问的文件系统根入口；指定路径时返回该目录、父目录与按名称排序的子目录。
    """
    origin_error = _directory_origin_error()
    if origin_error:
        return jsonify({'error': origin_error}), 403

    roots = _directory_roots()
    raw_path = request.args.get('path', '').strip()
    if not raw_path:
        return jsonify({'path': '', 'parent': '', 'directories': roots, 'roots': roots})
    if len(raw_path) > 4096 or not os.path.isabs(raw_path):
        return jsonify({'error': 'path 必须是绝对目录路径'}), 400

    path = os.path.normpath(os.path.expanduser(raw_path))
    if not os.path.isdir(path):
        return jsonify({'error': '目录不存在或不是文件夹'}), 404

    directories: list[dict[str, str]] = []
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=True):
                        directories.append({'name': entry.name, 'path': entry.path})
                except OSError:
                    # 单个失效链接或瞬时不可访问项不应阻断整个目录。
                    continue
    except (OSError, PermissionError):
        return jsonify({'error': '没有权限读取此目录'}), 403

    directories.sort(key=lambda item: item['name'].casefold())
    parent = os.path.dirname(path)
    if parent == path:
        parent = ''
    return jsonify({
        'path': path,
        'parent': parent,
        'directories': directories,
        'roots': roots,
    })


@bp.get('/models')
def list_models():
    """列出 SQLite 中的模型源；API Key 始终脱敏。"""
    allowlist = current_app.config['MODEL_ALLOWLIST']
    store = current_app.config['MODEL_SOURCE_STORE']
    models = [
        item for item in store.list(public=True)
        if not allowlist or item['id'] in allowlist
    ]
    return jsonify({'models': models})


def _same_origin_write() -> str | None:
    """模型凭据写接口只接受同源浏览器；无 Origin 的 CLI/测试客户端允许。"""
    origin = request.headers.get('Origin')
    if not origin:
        return None
    parsed = urlparse(origin)
    if parsed.scheme not in ('http', 'https') or parsed.netloc != request.host:
        return '模型源管理仅允许从当前服务页面发起'
    return None


_plan_lock = threading.Lock()
_plan_cancel = threading.Event()


@bp.post('/model-sources/chatgpt')
def manage_chatgpt():
    # Only a same-origin browser on a personal loopback installation may start a login.
    if (not current_app.extensions['nyaliv3_auth'].local
            or request.remote_addr not in ('127.0.0.1', '::1')
            or request.headers.get('Origin') != request.host_url.rstrip('/')
            or not request.is_json):
        return jsonify(error='仅允许本机页面管理 ChatGPT 登录'), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get('profile'), str):
        return jsonify(error='缺少账号别名'), 400
    from chatgpt_oauth import login, logout, sync_models, OAuthError
    name, action = data['profile'], data.get('action')
    if action == 'cancel':
        _plan_cancel.set()
        return jsonify(message='已请求取消')
    if action not in ('login', 'sync', 'logout'):
        return jsonify(error='未知操作'), 400
    if not _plan_lock.acquire(blocking=False):
        return jsonify(error='本机正在处理另一个 ChatGPT 操作'), 409
    try:
        _plan_cancel.clear()
        if action == 'logout':
            revoked = logout(name, store=current_app.config['MODEL_SOURCE_STORE'])
            return jsonify(message='已退出并撤销授权' if revoked else '已本地退出，请在 ChatGPT 设置中检查远端授权')
        if action == 'login':
            proxy = {k: data[k] for k in ('proxy_mode', 'proxy_url') if k in data}
            login(name, consent=data.get('consent') is True, cancel=_plan_cancel,
                  proxy=proxy, store=current_app.config['MODEL_SOURCE_STORE'])
        models = sync_models(name, current_app.config['MODEL_SOURCE_STORE'])
        return jsonify(message=f'{name} 已同步 {len(models)} 个模型，请在模型选择器中选择。')
    except (OAuthError, ModelSourceError) as exc:
        return jsonify(error=str(exc)), 400
    except Exception as exc:
        emit('api.account_operation_failed', level='ERROR', exc=exc)
        return jsonify(error='ChatGPT 操作失败，请检查本机浏览器、依赖和凭据目录'), 500
    finally:
        _plan_lock.release()


@bp.get('/model-sources')
def list_model_sources():
    """按连接源分组列出模型；连接凭据仅返回 has_api_key。"""
    store = current_app.config['MODEL_SOURCE_STORE']
    sources = store.list_sources(public=True)
    for source in sources:
        if source['provider'].startswith('chatgpt:'):
            from chatgpt_oauth import account_info
            info = account_info(source['provider'])
            source['plan_status'] = info['plan_status']
            if current_app.extensions['nyaliv3_auth'].local and 'plan_usage' in info:
                source['plan_usage'] = info['plan_usage']
    return jsonify({'sources': sources, 'chatgpt_local': current_app.extensions['nyaliv3_auth'].local})


FETCH_MODELS_LIMIT = 500
_CONTEXT_KEYS = ('context_length', 'context_window', 'max_context_length', 'max_model_len', 'context')


def _extract_remote_models(body) -> list[dict]:
    """把 ``GET {base}/models`` 的常见响应形态规整成 ``[{id, context?}]``。

    兼容 OpenAI 风格 ``{"data": [...]}``、``{"models": [...]}`` 与裸数组；条目可以是
    字符串或带 id/name/model 的对象。非法 id（不满足本地 ID 规则）会被丢弃。
    """
    if isinstance(body, dict):
        items = body.get('data')
        if not isinstance(items, list):
            items = body.get('models')
    else:
        items = body
    result: list[dict] = []
    seen: set[str] = set()
    for item in items if isinstance(items, list) else []:
        raw_id = item if isinstance(item, str) else None
        context = None
        if isinstance(item, dict):
            raw_id = item.get('id') or item.get('name') or item.get('model')
            for key in _CONTEXT_KEYS:
                value = item.get(key)
                if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                    context = value
                    break
        if not isinstance(raw_id, str) or not MODEL_ID_RE.fullmatch(raw_id) or raw_id in seen:
            continue
        seen.add(raw_id)
        entry = {'id': raw_id}
        if context:
            entry['context'] = context
        result.append(entry)
        if len(result) >= FETCH_MODELS_LIMIT:
            break
    return result


@bp.post('/model-sources/fetch-models')
def fetch_remote_models():
    """代理拉取上游 ``{endpoint}/models``，返回可批量添加的模型 id 列表。

    请求体：``{"endpoint": str, "api_key"?: str}`` 或 ``{"source_id": int}``（追加到
    既有连接源，使用已保存的 Key，Key 不回显）。同源写保护，因为它会携带凭据外发请求。

    响应：``{"models": [{"id", "context"?}], "existing": [本地已存在的 id],
    "url": "<实际请求地址>"}``。
    """
    origin_error = _same_origin_write()
    if origin_error:
        return jsonify({'error': origin_error}), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400
    store = current_app.config['MODEL_SOURCE_STORE']
    source = None
    source_id = data.get('source_id')
    if source_id is not None:
        if isinstance(source_id, bool) or not isinstance(source_id, int):
            return jsonify({'error': '字段 "source_id" 必须是整数'}), 400
        source = next((s for s in store.list_sources() if s['id'] == source_id), None)
        if source is None:
            return jsonify({'error': f'连接源不存在：{source_id}'}), 404
        if source['provider'].startswith('chatgpt:'):
            return jsonify({'error': '请在本机使用 chatgpt_oauth sync 同步套餐目录'}), 400
        endpoint, api_key = source['endpoint'], source.get('api_key') or ''
        # 表单里临时填写了新的 endpoint / Key 时优先使用（编辑连接源场景）
        if isinstance(data.get('endpoint'), str) and data['endpoint'].strip():
            endpoint = data['endpoint'].strip()
        if isinstance(data.get('api_key'), str) and data['api_key']:
            api_key = data['api_key']
    else:
        endpoint, api_key = data.get('endpoint'), data.get('api_key') or ''
    try:
        proxy = validate_proxy(data, source)
        endpoint = store._validate_connection(
            {'endpoint': endpoint, 'api_type': 'completion', 'api_key': api_key,
             'provider': 'custom'},
            require_name=False,
        )['endpoint']
    except ModelSourceError as exc:
        return jsonify({'error': str(exc)}), 400
    url = models_endpoint(endpoint)
    headers = {'Accept': 'application/json'}
    if api_key:
        headers['Authorization'] = 'Bearer ' + api_key
    try:
        with proxy_errors(proxy):
            resp = network_call('model.list', requests.get, url, headers=headers, timeout=(10, 30),
                                **proxy_kwargs(proxy))
    except requests.RequestException as exc:
        return jsonify({'error': f'请求模型列表失败：{type(exc).__name__}，请检查网络及代理设置'}), 502
    if resp.status_code == 407:
        return jsonify({'error': '代理认证失败（HTTP 407）'}), 502
    if resp.status_code != 200:
        return jsonify({
            'error': f'上游返回 HTTP {resp.status_code}：{resp.text[:300]}',
        }), 502
    try:
        body = resp.json()
    except ValueError:
        emit('api.model_list_invalid', level='WARNING', reason='invalid_json')
        return jsonify({'error': '上游 /models 返回的不是 JSON'}), 502
    models = _extract_remote_models(body)
    existing = [m['id'] for m in models if store.contains(m['id'])]
    return jsonify({'models': models, 'existing': existing, 'url': url})


@bp.post('/model-sources')
def create_model_source():
    """原子创建具名连接源及其 1~50 个模型。"""
    origin_error = _same_origin_write()
    if origin_error:
        return jsonify({'error': origin_error}), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400
    store = current_app.config['MODEL_SOURCE_STORE']
    try:
        source = store.create_source(data)
    except ModelSourceExistsError as exc:
        return jsonify({'error': str(exc)}), 409
    except ModelSourceError as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify({'source': store.public_source(source)}), 201


@bp.post('/model-sources/<int:source_id>/models')
def add_source_models(source_id: int):
    """向既有连接源原子添加 1~50 个模型。"""
    origin_error = _same_origin_write()
    if origin_error:
        return jsonify({'error': origin_error}), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400
    store = current_app.config['MODEL_SOURCE_STORE']
    try:
        models = store.add_models(source_id, data.get('models'))
    except UnknownModelSourceError as exc:
        return jsonify({'error': str(exc)}), 404
    except ModelSourceExistsError as exc:
        return jsonify({'error': str(exc)}), 409
    except ModelSourceError as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify({'models': [store.public(model) for model in models]}), 201


@bp.patch('/model-sources/<int:source_id>')
def update_model_source(source_id: int):
    """部分更新连接源及网络策略；provider 不可改，proxy_url 永不回显。

    ``api_key`` 留空表示保持原 Key；``clear_api_key: true`` 才清空已保存凭据。
    """
    origin_error = _same_origin_write()
    if origin_error:
        return jsonify({'error': origin_error}), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400
    store = current_app.config['MODEL_SOURCE_STORE']
    try:
        source = store.update_source(source_id, data)
    except UnknownModelSourceError as exc:
        return jsonify({'error': str(exc)}), 404
    except ModelSourceExistsError as exc:
        return jsonify({'error': str(exc)}), 409
    except ModelSourceError as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify({'source': store.public_source(source)})


@bp.delete('/model-sources/<int:source_id>')
def delete_model_source(source_id: int):
    """删除连接源；非空源默认 409，仅 cascade=true 时级联删除模型。"""
    origin_error = _same_origin_write()
    if origin_error:
        return jsonify({'error': origin_error}), 403
    cascade = request.args.get('cascade', '').lower() == 'true'
    store = current_app.config['MODEL_SOURCE_STORE']
    try:
        deleted = store.delete_source(source_id, cascade=cascade)
    except ModelSourceNotEmptyError as exc:
        return jsonify({'error': str(exc)}), 409
    if not deleted:
        return jsonify({'error': f'连接源不存在：{source_id}'}), 404
    return ('', 204)


@bp.post('/models')
def create_model():
    """新增模型源；endpoint 必须是完整的 completion/responses 地址。"""
    origin_error = _same_origin_write()
    if origin_error:
        return jsonify({'error': origin_error}), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400
    store = current_app.config['MODEL_SOURCE_STORE']
    try:
        source = store.create(data)
    except ModelSourceExistsError as exc:
        return jsonify({'error': str(exc)}), 409
    except ModelSourceError as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify({'model': store.public(source)}), 201


@bp.patch('/models/<path:model_id>')
def update_model(model_id: str):
    """部分更新模型：display_name/api_model/context/能力开关/price；本地 ID 只读。"""
    origin_error = _same_origin_write()
    if origin_error:
        return jsonify({'error': origin_error}), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400
    store = current_app.config['MODEL_SOURCE_STORE']
    try:
        model = store.update_model(model_id, data)
    except UnknownModelError as exc:
        return jsonify({'error': str(exc)}), 404
    except ModelSourceExistsError as exc:
        return jsonify({'error': str(exc)}), 409
    except ModelSourceError as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify({'model': store.public(model)})


@bp.delete('/models/<path:model_id>')
def delete_model(model_id: str):
    """删除任意已入库模型源；引用它的历史会话保留但不能继续发送。"""
    origin_error = _same_origin_write()
    if origin_error:
        return jsonify({'error': origin_error}), 403
    store = current_app.config['MODEL_SOURCE_STORE']
    if not store.delete(model_id):
        return jsonify({'error': f'模型源不存在：{model_id}'}), 404
    return ('', 204)


# ---- 用户级 Skills ----

@bp.get('/skills')
def list_skills():
    """扫描用户主目录下的 Skill Frontmatter 索引（不返回 SKILL.md 正文）。"""
    catalog = current_app.config['SKILL_CATALOG']
    try:
        return jsonify({'skills': catalog.list_public(), 'root': str(catalog.root)})
    except SkillError as exc:
        return jsonify({'error': str(exc)}), 400


@bp.post('/skills')
def install_skill():
    """上传 ZIP 文档 Skill，安全解压后安装到 ~/<数据目录>/skills/<name>（默认 ~/.nyaliv3/skills）。"""
    origin_error = _same_origin_write()
    if origin_error:
        return jsonify({'error': origin_error}), 403
    package = request.files.get('package')
    if package is None or not package.filename:
        return jsonify({'error': '请以 multipart 字段 "package" 上传 Skill ZIP 包'}), 400
    if not package.filename.lower().endswith('.zip'):
        return jsonify({'error': 'Skill 安装包必须是 .zip 文件'}), 400
    catalog = current_app.config['SKILL_CATALOG']
    try:
        skill = catalog.install_zip(package.stream)
    except SkillExistsError as exc:
        return jsonify({'error': str(exc)}), 409
    except SkillError as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify({'skill': skill.public()}), 201


@bp.delete('/skills/<name>')
def uninstall_skill(name: str):
    """卸载一个一级安装目录下的 Skill。"""
    origin_error = _same_origin_write()
    if origin_error:
        return jsonify({'error': origin_error}), 403
    catalog = current_app.config['SKILL_CATALOG']
    try:
        catalog.uninstall(name)
    except SkillNotFoundError as exc:
        return jsonify({'error': str(exc)}), 404
    except SkillError as exc:
        return jsonify({'error': str(exc)}), 400
    return ('', 204)


# ---- 角色设置 ----

@bp.get('/settings/roles')
def get_role_settings():
    reg = current_app.config['PROMPT_REGISTRY']
    result = reg.role_settings()
    if getattr(reg, 'cards_enabled', False):
        result['cards_enabled'] = True
    return jsonify(result)


@bp.get('/settings/roles/<key>/export')
def export_role_card(key: str):
    reg = current_app.config['PROMPT_REGISTRY']
    if not getattr(reg, 'cards_enabled', False):
        return jsonify(error='未启用文件角色库'), 404
    try:
        data = reg.export_card(key)
    except KeyError:
        return jsonify(error='角色不存在或不可导出'), 404
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(card=base64.b64encode(data).decode('ascii')), 200, {'Cache-Control': 'no-store'}


@bp.post('/settings/role-cards/preview', defaults={'confirm': False})
@bp.post('/settings/role-cards/import', defaults={'confirm': True})
def receive_role_card(confirm: bool):
    origin_error = _same_origin_write()
    if origin_error:
        return jsonify(error=origin_error), 403
    reg = current_app.config['PROMPT_REGISTRY']
    if not getattr(reg, 'cards_enabled', False):
        return jsonify(error='未启用文件角色库'), 404
    request.max_content_length = 4 * ((MAX_CARD_BYTES + 2) // 3) + 1024
    try:
        body = request.get_json(silent=True)
    except RecursionError:
        body = None
    if not isinstance(body, dict) or set(body) != {'card'} or not isinstance(body['card'], str):
        return jsonify(error='请提供 Base64 格式的角色卡'), 400
    try:
        data = base64.b64decode(body['card'], validate=True)
    except ValueError:
        return jsonify(error='角色卡编码无效'), 400
    if len(data) > MAX_CARD_BYTES:
        return jsonify(error='角色卡不得超过 1 MiB'), 413
    try:
        if confirm:
            return jsonify(key=reg.import_card(data)), 201
        return jsonify(role=reg.preview_card(data)), 200, {'Cache-Control': 'no-store'}
    except ValueError as exc:
        return jsonify(error=str(exc)), 400


@bp.post('/settings/roles')
def create_role_settings():
    origin_error = _same_origin_write()
    if origin_error:
        return jsonify({'error': origin_error}), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400
    try:
        key = current_app.config['PROMPT_REGISTRY'].create_role(data)
    except KeyError as exc:
        return jsonify({'error': str(exc)}), 404
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify({'key': key}), 201


@bp.put('/settings/roles/<key>')
@bp.delete('/settings/roles/<key>')
@bp.post('/settings/roles/<key>/restore')
@bp.post('/settings/roles/<key>/reset')
def update_role_settings(key: str):
    origin_error = _same_origin_write()
    if origin_error:
        return jsonify({'error': origin_error}), 403
    reg = current_app.config['PROMPT_REGISTRY']
    try:
        if request.method == 'PUT':
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                return jsonify({'error': '请求体必须是 JSON 对象'}), 400
            reg.update_role(key, data)
        elif request.method == 'DELETE':
            reg.archive_role(key)
        elif request.path.endswith('/restore'):
            reg.restore_role(key)
        else:
            reg.reset_role(key)
    except KeyError as exc:
        return jsonify({'error': str(exc)}), 404
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify({'key': key})


# ---- 实例级个性化设置 ----

@bp.get('/settings/personalization')
def get_personalization_settings():
    return jsonify(current_app.config['SETTINGS_STORE'].get_personalization())


@bp.patch('/settings/personalization')
def update_personalization_settings():
    origin_error = _same_origin_write()
    if origin_error:
        return jsonify({'error': origin_error}), 403
    data = request.get_json(silent=True)
    try:
        saved = current_app.config['SETTINGS_STORE'].patch_personalization(data)
    except PersonalizationError as exc:
        return jsonify({'error': str(exc)}), 400
    if current_app.config.get('BIND_PROCESS_DEFAULTS'):
        set_data_dir_name(saved['data_dir'])
    return jsonify(saved)


# ---- 全局设置：工具权限授予机制 ----

@bp.get('/settings/permission')
def get_permission_settings():
    """读取全局权限授予策略。

    响应：{"mode": "allow_all"|"ask"|"auto", "approval_model": str}
    未设置过时返回默认值 {"mode": "ask", "approval_model": ""}。
    """
    store = current_app.config['SETTINGS_STORE']
    data = store.get_permission()
    data['modes'] = list(PERMISSION_MODES)
    return jsonify(data)


@bp.put('/settings/permission')
def update_permission_settings():
    """更新全局权限授予策略（同源写保护）。

    请求体：{"mode": "allow_all"|"ask"|"auto", "approval_model"?: str}

    - mode='auto' 时必须给出 approval_model，且该模型必须存在、在允许清单内
      （Chat Completions 与 Responses 协议均可，契约见 server/approval.py）；
    - 其他模式下 approval_model 可留空；若非空则同样校验，避免存下脏配置。
    """
    origin_error = _same_origin_write()
    if origin_error:
        return jsonify({'error': origin_error}), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400

    mode = data.get('mode')
    if mode not in PERMISSION_MODES:
        return jsonify({
            'error': f'字段 "mode" 必须是 {"/".join(PERMISSION_MODES)} 之一',
        }), 400

    approval_model = data.get('approval_model') or ''
    if not isinstance(approval_model, str):
        return jsonify({'error': '字段 "approval_model" 必须是字符串'}), 400
    approval_model = approval_model.strip()

    if mode == MODE_AUTO and not approval_model:
        return jsonify({'error': '自动批准模式必须指定权限审批模型'}), 400
    if approval_model:
        error = _approval_model_error(approval_model)
        if error:
            return jsonify({'error': error}), 400

    store = current_app.config['SETTINGS_STORE']
    try:
        saved = store.set_permission(mode, approval_model)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    saved['modes'] = list(PERMISSION_MODES)
    return jsonify(saved)


def _highlight_payload(rules: list) -> dict:
    return {
        'rules': rules,
        'limits': {
            'max_groups': HIGHLIGHT_MAX_GROUPS,
            'max_keywords': HIGHLIGHT_MAX_KEYWORDS,
            'max_keyword_len': HIGHLIGHT_MAX_KEYWORD_LEN,
        },
    }


@bp.get('/settings/highlight')
def get_highlight_settings():
    """读取思维链关键词高亮规则。

    响应：{"rules": [{"color": "#rrggbb", "keywords": [str]}], "limits": {...}}
    未配置时 rules 为空数组；数组顺序即优先级。
    """
    store = current_app.config['SETTINGS_STORE']
    return jsonify(_highlight_payload(store.get_highlight()))


@bp.put('/settings/highlight')
def update_highlight_settings():
    """整体覆盖高亮规则（同源写保护）。

    请求体：{"rules": [{"color": "#rrggbb", "keywords": [str]}]}
    返回归一化后的规则（去重 / 去空 / 颜色小写）。
    """
    origin_error = _same_origin_write()
    if origin_error:
        return jsonify({'error': origin_error}), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400
    store = current_app.config['SETTINGS_STORE']
    try:
        saved = store.set_highlight(data.get('rules'))
    except HighlightError as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify(_highlight_payload(saved))


# ---- 全局设置：子代理模型列表 ----

def _subagent_payload(models: list) -> dict:
    return {
        'models': models,
        'efforts': list(SUBAGENT_EFFORTS),
        'limits': {
            'max_models': SUBAGENT_MAX_MODELS,
            'max_note_len': SUBAGENT_MAX_NOTE_LEN,
        },
    }


@bp.get('/settings/subagent')
def get_subagent_settings():
    """读取子代理模型列表。

    响应：{"models": [{"model": str, "note": str, "effort": str|null}],
           "efforts": [...], "limits": {...}}
    未配置时 models 为空数组（主代理只能让子代理沿用自己的模型）。
    """
    store = current_app.config['SETTINGS_STORE']
    return jsonify(_subagent_payload(store.get_subagent_models()))


@bp.put('/settings/subagent')
def update_subagent_settings():
    """整体覆盖子代理模型列表（同源写保护）。

    请求体：{"models": [{"model": str, "note": str, "effort"?: str|null}]}

    每个模型必须真实存在且在允许清单内；列表与说明会在下一次请求时写入主代理
    system（「# 子代理模型」块），正在运行的回合不受影响。
    """
    origin_error = _same_origin_write()
    if origin_error:
        return jsonify({'error': origin_error}), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400
    try:
        models = normalize_subagent_models(data.get('models'))
    except SubagentSettingsError as exc:
        return jsonify({'error': str(exc)}), 400
    allowlist = current_app.config['MODEL_ALLOWLIST']
    for item in models:
        error = _model_error(item['model'], allowlist)
        if error:
            return jsonify({'error': f'子代理模型无效：{error}'}), 400
    store = current_app.config['SETTINGS_STORE']
    try:
        saved = store.set_subagent_models(models)
    except SubagentSettingsError as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify(_subagent_payload(saved))


def _approval_model_error(model: str) -> str | None:
    """审批模型必须真实存在；Chat Completions 与 Responses 两种协议均支持结构化审批。"""
    return _model_error(model, current_app.config['MODEL_ALLOWLIST'])


def _model_error(model: object, allowlist: list[str] | None) -> str | None:
    if not isinstance(model, str) or not model:
        return '字段 "model" 必须是非空字符串'
    if allowlist and model not in allowlist:
        return f'不支持的模型 "{model}"'
    store = current_app.config['MODEL_SOURCE_STORE']
    if not store.contains(model):
        return f'模型源不存在或已删除：{model}'
    return None


# ---- 历史会话（数据库） ----

SAMPLING_RANGES = {'temperature': (0.0, 2.0), 'top_p': (0.0, 1.0)}
SAMPLING_FIELDS = (*SAMPLING_RANGES, 'service_tier', 'reasoning_deadline')


def _sampling_value(data: dict, key: str) -> tuple[bool, float | str | None, str | None]:
    """解析请求里的采样参数 → (是否出现, 值, 错误)；null / 空串 = 恢复默认（None）。"""
    if key not in data:
        return False, None, None
    raw = data[key]
    if raw is None or raw == '':
        return True, None, None
    if key == 'reasoning_deadline':
        if not isinstance(raw, str):
            return True, None, '字段 "reasoning_deadline" 必须是字符串或 null'
        value = raw.strip()
        if len(value) > 64:
            return True, None, '字段 "reasoning_deadline" 最多 64 个字符'
        return True, value or None, None
    if key == 'service_tier':
        if raw == 'priority':
            return True, 'priority', None
        return True, None, '字段 "service_tier" 只能是 "priority" 或 null'
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return True, None, f'字段 "{key}" 必须是数字或 null'
    low, high = SAMPLING_RANGES[key]
    value = float(raw)
    if not low <= value <= high:   # NaN 同样不满足
        return True, None, f'字段 "{key}" 必须在 {low:g}~{high:g} 之间'
    return True, round(value, 4), None


def _group_name_error(name: object) -> str | None:
    """分组名校验：非空字符串，去空白后非空且不超过上限。"""
    if not isinstance(name, str):
        return '字段 "name" 必须是字符串'
    if not name.strip():
        return '字段 "name" 不能为空'
    if len(name.strip()) > GROUP_NAME_MAX:
        return f'字段 "name" 最多 {GROUP_NAME_MAX} 个字符'
    return None


@contextmanager
def _idle_guard(conversation_ids):
    """在运行时锁内产出「其中仍在后台执行」的会话 id 列表。

    删除类写操作必须放在本块内：Runtime 的提交入口会被这把锁挡住，
    因此「检查忙闲 → 删除」是一个原子步骤，不存在 check-delete 竞态。
    ``conversation_ids`` 可以是 id 列表，也可以是在锁内求值的可调用对象
    （级联删除用它把「枚举组内会话」一并纳入原子区间）。
    Runtime 未启用（旧路径 / 精简测试 app）时退化为「无活跃会话」。
    块内只做短事务，不得等待模型或网络。
    """
    runtime = current_app.config.get('RUN_MANAGER')
    if runtime is None:
        yield []
        return
    with runtime.busy_guard(conversation_ids) as busy:
        yield busy


def _group_conversation_ids(store, gid: str) -> list[str]:
    """分页遍历取出分组内的全部会话 id（ConversationStore 无专用查询）。"""
    ids: list[str] = []
    page = 1
    while True:
        items, has_more = store.list(page=page, page_size=200, group=gid)
        ids.extend(item['id'] for item in items)
        if not has_more or page >= GROUP_SCAN_MAX_PAGES:
            return ids
        page += 1


def _resolve_group_filter(store) -> tuple[str | None, str | None]:
    """解析列表 / 搜索的 group 查询参数。

    Returns:
        (group, error)：group 为 'all' / 'none' / 分组 id；缺省 'all'，
        与升级前的行为一致。分组不存在时 error 非空（由调用方返回 404）。
    """
    group = (request.args.get('group') or '').strip() or GROUP_ALL
    if group in (GROUP_ALL, GROUP_NONE):
        return group, None
    if not store.contains_group(group):
        return None, f'分组不存在：{group}'
    return group, None


@bp.get('/groups')
def list_groups():
    """列出会话分组（按创建时间升序）与未分组会话数量。

    返回：
        {"groups": [{"id", "name", "conversation_count", "created_at", "updated_at"}, ...],
         "ungrouped_count": int}
    """
    store = current_app.config['CONVERSATION_STORE']
    return jsonify({
        'groups': store.list_groups(),
        'ungrouped_count': store.ungrouped_count(),
    })


@bp.post('/groups')
def create_group():
    """新建分组：{"name": str}（同名不去重，由用户自行区分）。"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400
    error = _group_name_error(data.get('name'))
    if error:
        return jsonify({'error': error}), 400
    store = current_app.config['CONVERSATION_STORE']
    return jsonify({'group': store.create_group(data['name'].strip())}), 201


@bp.patch('/groups/<gid>')
def rename_group(gid: str):
    """重命名分组：{"name": str}。"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400
    error = _group_name_error(data.get('name'))
    if error:
        return jsonify({'error': error}), 400
    store = current_app.config['CONVERSATION_STORE']
    group = store.rename_group(gid, data['name'].strip())
    if group is None:
        return jsonify({'error': f'分组不存在：{gid}'}), 404
    return jsonify({'group': group})


@bp.delete('/groups/<gid>')
def delete_group(gid: str):
    """删除分组。

    查询参数：
        cascade —— 1/true/yes 时连同组内会话（及其消息 / 状态）一并删除；
                   缺省 0，组内会话移回「未分组」并保留。

    级联删除会先在运行时锁内枚举组内会话：只要有一个仍在后台执行
    （queued / running / waiting_input）就整组拒绝（409），绝不把正在
    跑的会话连同历史一起删掉。非级联删除只改归属，不受此限制。

    返回：
        {"id": str, "name": str, "moved": int, "deleted": int}
        moved 为移回未分组的会话数，deleted 为级联删除的会话数。
    """
    cascade = (request.args.get('cascade') or '').strip().lower() in ('1', 'true', 'yes')
    store = current_app.config['CONVERSATION_STORE']
    if not cascade:
        result = store.delete_group(gid, cascade=False)
        if result is None:
            return jsonify({'error': f'分组不存在：{gid}'}), 404
    else:
        if not store.contains_group(gid):
            return jsonify({'error': f'分组不存在：{gid}'}), 404
        # 枚举与删除都在运行时锁内：块中 Runtime 无法提交新回合，
        # 因此「组内是否有活跃会话」的判定和删除之间不存在竞态。
        with _idle_guard(lambda: _group_conversation_ids(store, gid)) as busy:
            if busy:
                return jsonify({
                    'error': f'该分组内有 {len(busy)} 个会话正在后台执行，'
                             f'请先取消或等待完成再删除分组',
                    'busy_conversation_ids': busy,
                }), 409
            result = store.delete_group(gid, cascade=True)
        if result is None:
            return jsonify({'error': f'分组不存在：{gid}'}), 404
    # 级联删除的会话不再有归属，立刻移除其进程内计划任务，避免无主后台触发。
    for cid in result['deleted_conversation_ids']:
        _schedule_manager().remove_conversation(cid)
    return jsonify({
        'id': result['id'],
        'name': result['name'],
        'moved': result['moved'],
        'deleted': len(result['deleted_conversation_ids']),
    })


@bp.get('/conversations')
def list_conversations():
    """列出历史会话（按最近更新倒序，不含完整消息）。

    查询参数：
        page      —— 页码（可选，默认 1，从 1 开始）
        page_size —— 每页条数（可选，默认 50，最大 200）
        group     —— 分组过滤（可选，默认 all）：all 全部 / none 仅未分组 / 分组 id

    返回：
        {"conversations": [...], "page": int, "page_size": int,
         "group": str, "has_more": bool}
        has_more 表示按当前排序是否还有下一页。
    """
    page = request.args.get('page', 1, type=int)
    page = max(1, page)
    page_size = request.args.get('page_size', 50, type=int)
    page_size = 50 if page_size <= 0 else min(page_size, 200)
    store = current_app.config['CONVERSATION_STORE']
    group, group_error = _resolve_group_filter(store)
    if group_error:
        return jsonify({'error': group_error}), 404
    items, has_more = store.list(page=page, page_size=page_size, group=group)
    return jsonify({
        'conversations': [_with_run_status(item) for item in items],
        'page': page,
        'page_size': page_size,
        'group': group,
        'has_more': has_more,
    })


@bp.post('/conversations')
def create_conversation():
    """新建会话：只在此时选择场景（ScenarioPrompt）。

    请求体：{"role": str（必填）, "model"?, "effort"?, "thinking"?, "title"?,
            "cwd"?, "group_id"?, "temperature"?, "top_p"?, "service_tier"?, "reasoning_deadline"?}
    cwd 为会话工作目录（工具默认执行目录）；省略或空串表示未设置，
    引擎回退为进程当前目录；非空时必须为已存在的目录。
    group_id 为所属分组；省略 / null 表示未分组，非空时分组必须存在。
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400

    reg: PromptRegistry = current_app.config['PROMPT_REGISTRY']
    role = data.get('role')
    if not isinstance(role, str) or not role:
        return jsonify({'error': '字段 "role" 必须是非空字符串'}), 400
    if role in RETIRED_ROLES:
        return jsonify({'error': '该角色已退役，不能新建会话', 'read_only': True}), 403
    if not reg.contains(role):
        return jsonify({'error': f'未知场景 "{role}"，可用场景：{reg.keys()}'}), 400

    model = data.get('model')
    model_error = _model_error(model, current_app.config['MODEL_ALLOWLIST'])
    if model_error:
        return jsonify({'error': model_error}), 400

    effort = normalize_effort(data.get('effort', 'high'))
    if effort not in VALID_EFFORTS:
        return jsonify({'error': f'字段 "effort" 只能是 {" / ".join(VALID_EFFORTS)}'}), 400

    thinking = data.get('thinking', True)
    if not isinstance(thinking, bool):
        return jsonify({'error': '字段 "thinking" 必须是布尔值'}), 400

    title = data.get('title')
    if title is not None:
        if not isinstance(title, str):
            return jsonify({'error': '字段 "title" 必须是字符串'}), 400
        title = title.strip()
        if len(title) > CONVERSATION_TITLE_MAX:
            return jsonify({
                'error': f'字段 "title" 最多 {CONVERSATION_TITLE_MAX} 个字符',
            }), 400

    # 工作目录：needs_cwd=False 的角色固定桌面，忽略请求字段；否则校验存在性
    cwd, cwd_error = _resolve_cwd_for_role(reg, role, data.get('cwd'))
    if cwd_error:
        return jsonify({'error': cwd_error}), 400

    store = current_app.config['CONVERSATION_STORE']
    group_id = data.get('group_id')
    if group_id is not None:
        if not isinstance(group_id, str):
            return jsonify({'error': '字段 "group_id" 必须是字符串或 null'}), 400
        group_id = group_id.strip() or None
        if group_id and not store.contains_group(group_id):
            return jsonify({'error': f'分组不存在：{group_id}'}), 404

    sampling: dict[str, float | str | None] = {}
    for key in SAMPLING_FIELDS:
        _present, value, sampling_error = _sampling_value(data, key)
        if sampling_error:
            return jsonify({'error': sampling_error}), 400
        sampling[key] = value

    _engine_effort, thinking = _resolve_effort_thinking(model, effort, thinking)
    conv = store.create(
        role, model, effort, thinking,
        title=title or '', cwd=cwd, group_id=group_id,
        **sampling,
    )
    return jsonify({'conversation': _with_run_status(conv)})


@bp.post('/conversations/move')
def move_conversations():
    """批量把会话移入分组 / 移出到「未分组」。

    请求体：{"ids": [str, ...]（必填，1 ~ 200 个）, "group_id": str | null}
    group_id 为 null 或空串表示移出分组；非空时分组必须存在。
    会话 updated_at 不变（分组归属不算内容更新，不影响列表时间排序）。

    返回：{"moved": int, "group_id": str | null}
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400
    ids = data.get('ids')
    if not isinstance(ids, list) or not ids:
        return jsonify({'error': '字段 "ids" 必须是非空数组'}), 400
    if len(ids) > MOVE_IDS_MAX:
        return jsonify({'error': f'字段 "ids" 单次最多 {MOVE_IDS_MAX} 个会话'}), 400
    if not all(isinstance(cid, str) and cid for cid in ids):
        return jsonify({'error': '字段 "ids" 的元素必须是非空字符串'}), 400

    group_id = data.get('group_id')
    if group_id is not None and not isinstance(group_id, str):
        return jsonify({'error': '字段 "group_id" 必须是字符串或 null'}), 400
    group_id = (group_id or '').strip() or None

    store = current_app.config['CONVERSATION_STORE']
    if group_id and not store.contains_group(group_id):
        return jsonify({'error': f'分组不存在：{group_id}'}), 404
    return jsonify({'moved': store.set_group(ids, group_id), 'group_id': group_id})


@bp.get('/conversations/search')
def search_conversations():
    """按标题 / 消息内容搜索会话，按最近更新倒序（最晚修改在前）。

    查询参数：
        q     —— 搜索关键词（必填；空白时返回空列表）
        limit —— 返回条数上限（可选，默认 50，最大 200）
        group —— 分组过滤（可选，默认 all）：all 全部 / none 仅未分组 / 分组 id，
                 用于「进入分组后搜索只在该组内命中」
    """
    store = current_app.config['CONVERSATION_STORE']
    group, group_error = _resolve_group_filter(store)
    if group_error:
        return jsonify({'error': group_error}), 404
    q = (request.args.get('q') or '').strip()
    if not q:
        return jsonify({'conversations': [], 'group': group})
    limit = request.args.get('limit', 50, type=int)
    limit = max(1, min(limit, 200))
    return jsonify({
        'conversations': [_with_run_status(item) for item in store.search(q, limit=limit, group=group)],
        'group': group,
    })


@bp.get('/conversations/<cid>')
def get_conversation(cid: str):
    """读取某会话的完整记录（含消息历史），用于续聊与回放。

    消息不含 ``response_items``（仅在服务端流转）；``history_revision`` 与消息同一快照。
    """
    store = current_app.config['CONVERSATION_STORE']
    conv = store.get(cid, public=True)
    if conv is None:
        return jsonify({'error': f'会话不存在：{cid}'}), 404
    conv['subagent_resumes'] = {}
    if _subagent_resume_runtime() is not None and not conv.get('read_only'):
        for _, record, call_id in interrupted_subagent_records(conv['messages']):
            resume_id = record['resume_id']
            checkpoint = store.get_state(cid, SUBAGENT_RESUME_NAMESPACE, resume_id)
            if checkpoint and (checkpoint['id'], checkpoint['parent_call_id']) == (record['id'], call_id):
                conv['subagent_resumes'][record['id']] = resume_id
    return jsonify({'conversation': _with_run_status(conv)})


def _history_cursor(name: str) -> int | None:
    value = request.args.get(name, type=int)
    return value if value is not None and 0 <= value < 2**63 else None


def _history_conflict_response(exc: HistoryConflict):
    return jsonify({'error': HISTORY_CONFLICT, 'code': 'history_conflict',
                    'history_revision': exc.revision}), 409


@bp.get('/conversations/<cid>/history')
def get_conversation_history(cid: str):
    """按绝对位置分页；delta 可替换已有后缀，不连续的基线返回最近页 reset。"""
    store = current_app.config['CONVERSATION_STORE']
    delta = 'since_revision' in request.args or 'start' in request.args
    older = 'before' in request.args
    before, revision = _history_cursor('before'), _history_cursor('revision')
    if (('revision' in request.args and not older)
            or (older and (delta or before is None or revision is None))):
        return jsonify({'error': '旧页请求需提供非负整数 before 和 revision，且不可与增量参数混用'}), 400
    try:
        conv = store.get_history_page(
            cid, before=before, revision=revision, delta=delta,
            since_revision=_history_cursor('since_revision'), loaded_start=_history_cursor('start'),
            include_resumes=_subagent_resume_runtime() is not None,
        )
    except HistoryConflict as exc:
        return _history_conflict_response(exc)
    except IndexError as exc:
        return jsonify({'error': str(exc)}), 400
    if conv is None:
        return jsonify({'error': f'会话不存在：{cid}'}), 404
    return jsonify({'conversation': _with_run_status(conv)})


@bp.get('/conversations/<cid>/history/<int:index>')
def get_conversation_history_message(cid: str, index: int):
    revision = _history_cursor('revision')
    if revision is None:
        return jsonify({'error': '详情请求需提供非负整数 revision'}), 400
    store = current_app.config['CONVERSATION_STORE']
    try:
        message = store.get_history_message(cid, index, revision)
    except HistoryConflict as exc:
        return _history_conflict_response(exc)
    except IndexError as exc:
        return jsonify({'error': str(exc)}), 404
    if message is None:
        return jsonify({'error': f'会话不存在：{cid}'}), 404
    return jsonify({'message': message})

@bp.get('/conversations/<cid>/generated-images/<image_id>')
def get_generated_image(cid: str, image_id: str):
    """返回该会话历史中已授权的生成图片。"""
    store = current_app.config['CONVERSATION_STORE']
    conv = store.get(cid, public=True)
    if conv is None:
        return jsonify({'error': f'会话不存在：{cid}'}), 404
    artifacts = []
    for message in conv.get('messages') or []:
        artifacts.extend(message.get('image_outputs') or [])
        if message.get('role') == 'subagent':
            try:
                subagent_data = json.loads(message.get('content') or '{}')
            except (TypeError, ValueError):
                subagent_data = {}
            artifacts.extend(
                event.get('image')
                for event in subagent_data.get('events') or []
                if event.get('type') == 'image' and isinstance(event.get('image'), dict)
            )
    artifact = next((image for image in artifacts if image.get('id') == image_id), None)
    if artifact is None:
        return jsonify({'error': '生成图片不存在'}), 404
    try:
        path = generated_image_path(artifact, cwd=conv.get('cwd') or None)
    except (FileNotFoundError, ValueError):
        return jsonify({'error': '生成图片不存在或已损坏'}), 404
    return send_file(
        path,
        mimetype=artifact.get('mime_type') or 'application/octet-stream',
        as_attachment=False,
        conditional=True,
    )


@bp.post('/conversations/<cid>/branch')
def branch_conversation(cid: str):
    """从源会话开头复制到指定消息（含）并创建独立会话。

    请求体：{"message_index": int}，message_index 对应消息历史中的零基序号。
    window=1 时须附 expected_history_revision，返回新会话的最近历史页；
    否则兼容旧式完整历史，可选提供版本以检测冲突。
    新会话继承场景、模型设置与 cwd，不复制累计费用及会话状态。
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400
    message_index = data.get('message_index')
    if isinstance(message_index, bool) or not isinstance(message_index, int) or message_index < 0:
        return jsonify({'error': '字段 "message_index" 必须是非负整数'}), 400

    window = request.args.get('window') == '1'
    revision = data.get('expected_history_revision')
    if (window or 'expected_history_revision' in data) and (
        isinstance(revision, bool) or not isinstance(revision, int) or not 0 <= revision < 2**63
    ):
        return jsonify({'error': 'expected_history_revision 必须是非负整数'}), 400
    store = current_app.config['CONVERSATION_STORE']
    source = store.get_history_head(cid)
    if source and source['role'] in RETIRED_ROLES:
        return jsonify({'error': '该角色已退役，不能创建新分支', 'read_only': True}), 403
    try:
        conv = store.branch(cid, message_index, public=True, window=window,
                            expected_history_revision=revision)
    except HistoryConflict as exc:
        return _history_conflict_response(exc)
    except IndexError:
        return jsonify({'error': f'消息序号越界：{message_index}'}), 400
    if conv is None:
        return jsonify({'error': f'会话不存在：{cid}'}), 404
    return jsonify({'conversation': _with_run_status(conv)}), 201


def _compaction_response(store, cid: str, msgs: list[dict], *, outline: bool):
    """折叠线 + 对当前历史的效果统计（可选附带滑条大纲）。

    库里的折叠线与当前历史对不上（历史被编辑 / 截断）时按「未折叠」报告，
    并带 ``stale=true`` 让前端提示；不改库，用户重新设定即覆盖。
    """
    state = compaction.load_state(store, cid)
    stale = False
    if state.active and not compaction.validate(state, msgs):
        stale = True
        state = compaction.CompactionState()
    info = compaction.describe(state, msgs)
    info['stale'] = stale
    payload = {'compaction': info}
    if outline:
        payload['outline'] = compaction.build_outline(msgs)
    return payload


def _compaction_guard(cid: str):
    """折叠接口的公共前置校验：返回 ``(store, msgs, error_response)``。"""
    store = current_app.config['CONVERSATION_STORE']
    conv = store.get(cid)
    if conv is None:
        return store, None, (jsonify({'error': f'会话不存在：{cid}'}), 404)
    if request.method != 'GET' and conv.get('read_only'):
        return store, None, (jsonify({'error': '该角色已退役，历史会话只读'}), 403)
    return store, compaction.non_system(conv.get('messages') or []), None


def _compaction_busy(cid: str):
    """会话有运行中 / 等待输入的 Run 时拒绝改写折叠线（避免与执行中的回合交错）。"""
    runtime = current_app.config.get('RUN_MANAGER')
    if runtime is not None and runtime.is_busy(cid):
        return jsonify({'error': '会话正在运行或等待输入，请先停止后再调整折叠线'}), 409
    return None


@bp.get('/conversations/<cid>/compact')
def get_compaction(cid: str):
    """读取上下文折叠线与滑条大纲。

    「轮」= 一条 assistant 消息及其全部 tool 响应（一次模型请求与它的工具调用）。

    响应：
        {"compaction": {"active", "fold_before_round", "prune_upto", "total_rounds",
                        "folded_tool_outputs", "folded_arguments", "dropped_reasoning",
                        "chars_before", "chars_after",
                        "stale", ...},
         "outline": {"total_rounds", "rounds": [{"round", "msg_index", "preview",
                     "tools", "tool_calls", "foldable_chars", "reasoning_chars",
                     "current_turn"}, ...]}}
    ``chars_*`` / ``foldable_chars`` 是字符数；不提供 token 估算（字符到 token 的比例随
    语言、代码、JSON 差异很大，粗估会严重失真）。大纲一次取回，拖动滑条无需再请求。
    """
    store, msgs, error = _compaction_guard(cid)
    if error:
        return error
    return jsonify(_compaction_response(store, cid, msgs, outline=True))


@bp.post('/conversations/<cid>/compact')
def set_compaction(cid: str):
    """设定折叠线：轮 ``[0, fold_before_round)`` 的旧工具输出 / 大参数不再发给模型
    （最近一条用户消息之前的轮还会移除旧思考）。

    只作用于发给模型的视图；数据库中的消息原文与前端回放不受影响。
    请求体：{"fold_before_round": int}（0 = 撤销；最大 = 总轮数 - 1，最后一轮受保护）。
    可前进也可后退。会话运行中 / 等待输入时 409（需先停止）。
    折叠会使提示词缓存在折叠线之后失效一次。
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400
    store, msgs, error = _compaction_guard(cid)
    if error:
        return error
    busy = _compaction_busy(cid)
    if busy:
        return busy
    try:
        compaction.apply(
            msgs, data.get('fold_before_round'), store=store, conversation_id=cid,
        )
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify(_compaction_response(store, cid, msgs, outline=False))


@bp.delete('/conversations/<cid>/compact')
def clear_compaction(cid: str):
    """撤销折叠（等价于 ``fold_before_round = 0``），回到原文视图。"""
    store, msgs, error = _compaction_guard(cid)
    if error:
        return error
    busy = _compaction_busy(cid)
    if busy:
        return busy
    compaction.clear(store=store, conversation_id=cid)
    return jsonify(_compaction_response(store, cid, msgs, outline=False))


@bp.get('/conversations/<cid>/state')
def get_conversation_state(cid: str):
    """读取会话某 namespace 的状态快照（前端打开页面 / 切会话时恢复状态卡）。

    查询参数：
        namespace —— 状态语义命名空间（必填，如 todo）
    返回：
        {"namespace": str, "data": [{"key": str, "value": any, "updated_at": float}, ...]}
        data 按行插入顺序（创建顺序）排列。
    """
    ns = (request.args.get('namespace') or '').strip()
    if not ns:
        return jsonify({'error': '查询参数 "namespace" 必填'}), 400
    store = current_app.config['CONVERSATION_STORE']
    if not store.contains(cid):
        return jsonify({'error': f'会话不存在：{cid}'}), 404
    # 子代理恢复检查点含完整上游上下文，只能在服务端按 token 读取。
    if ns == SUBAGENT_RESUME_NAMESPACE:
        return jsonify({'error': '状态命名空间不存在'}), 404
    # schedule 是刻意不持久化的进程内状态；其余公开 namespace 仍由 SQLite 通用 KV 提供。
    if ns == 'schedule':
        return jsonify({
            'namespace': ns,
            'data': _schedule_manager().get_namespace(cid),
            # 独立水位保证一次性任务完成并移除后，前端仍会同步后台新增消息。
            'latest_run_at': _schedule_manager().get_latest_run_at(cid),
        })
    data = store.get_namespace(cid, ns)
    return jsonify({'namespace': ns, 'data': data})


@bp.post('/conversations/<cid>/schedule/<task_id>/trigger')
def trigger_schedule(cid: str, task_id: str):
    """由用户主动提前触发一个尚可执行的计划任务。"""
    store, _conv, error = _workbench_conversation(cid, write=True)
    if error:
        return error
    try:
        task = _schedule_manager().trigger_now(cid, task_id)
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 503
    if task is None:
        return jsonify({'error': '任务不存在，或当前正在执行 / 等待交互，无法提前触发'}), 409
    return jsonify({
        'task': task,
        'data': _schedule_manager().get_namespace(cid),
        'latest_run_at': _schedule_manager().get_latest_run_at(cid),
    }), 202


@bp.delete('/conversations/<cid>/schedule/<task_id>')
def remove_schedule(cid: str, task_id: str):
    """取消并移除一个尚未运行的计划任务；退役会话保持只读。"""
    store, _conv, error = _workbench_conversation(cid, write=True)
    if error:
        return error
    if not _schedule_manager().remove(cid, task_id):
        return jsonify({'error': '任务不存在，或当前正在执行 / 等待交互，无法取消'}), 409
    return jsonify({
        'data': _schedule_manager().get_namespace(cid),
        'latest_run_at': _schedule_manager().get_latest_run_at(cid),
    })


@bp.patch('/conversations/<cid>')
def update_conversation(cid: str):
    """更新会话设置（title / model / effort / thinking / cwd / group_id 及采样参数）。

    temperature（0~2）/ top_p（0~1）：null 或空串表示恢复默认（不下发给上游）。
    service_tier：priority 开启 Fast；null 或空串恢复默认（不下发）。
    reasoning_deadline：去除首尾空白后最多 64 个字符；null 或空串恢复 24h。
    group_id 单独走分组接口语义：null 或空串表示移出分组，非空时分组必须存在。
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400
    fields = {k: v for k, v in data.items() if k in ('title', 'model', 'effort', 'thinking', 'cwd')}

    store = current_app.config['CONVERSATION_STORE']
    conv = store.get(cid)
    if conv is None:
        return jsonify({'error': f'会话不存在：{cid}'}), 404
    if conv.get('read_only'):
        return jsonify({'error': '该角色已退役，旧会话只读', 'read_only': True}), 403

    if 'group_id' in data:
        group_id = data['group_id']
        if group_id is not None and not isinstance(group_id, str):
            return jsonify({'error': '字段 "group_id" 必须是字符串或 null'}), 400
        group_id = (group_id or '').strip() or None
        if group_id and not store.contains_group(group_id):
            return jsonify({'error': f'分组不存在：{group_id}'}), 404
        store.set_group([cid], group_id)

    if 'title' in fields:
        title = fields['title']
        if not isinstance(title, str):
            return jsonify({'error': '字段 "title" 必须是字符串'}), 400
        title = title.strip()
        if len(title) > CONVERSATION_TITLE_MAX:
            return jsonify({
                'error': f'字段 "title" 最多 {CONVERSATION_TITLE_MAX} 个字符',
            }), 400
        fields['title'] = title

    if 'model' in fields:
        model_error = _model_error(fields['model'], current_app.config['MODEL_ALLOWLIST'])
        if model_error:
            return jsonify({'error': model_error}), 400

    if 'cwd' in fields:
        reg: PromptRegistry = current_app.config['PROMPT_REGISTRY']
        if not _role_needs_cwd(reg, conv['role']):
            # 角色不需要用户指定目录（固定桌面）：忽略 cwd 修改请求
            fields.pop('cwd')
        else:
            cwd_error = _validate_cwd(fields['cwd'])
            if cwd_error:
                return jsonify({'error': cwd_error}), 400
            fields['cwd'] = (fields['cwd'] or '').strip()

    effort = normalize_effort(fields.get('effort'))
    if effort is not None:
        fields['effort'] = effort
    if effort is not None and effort not in VALID_EFFORTS:
        return jsonify({'error': f'字段 "effort" 只能是 {" / ".join(VALID_EFFORTS)}'}), 400
    thinking = fields.get('thinking')
    if thinking is not None and not isinstance(thinking, bool):
        return jsonify({'error': '字段 "thinking" 必须是布尔值'}), 400
    if effort is not None:
        _engine_effort, fields['thinking'] = _resolve_effort_thinking(
            fields.get('model', conv['model']), effort,
            thinking if thinking is not None else True,
        )

    for key in SAMPLING_FIELDS:
        present, value, sampling_error = _sampling_value(data, key)
        if sampling_error:
            return jsonify({'error': sampling_error}), 400
        if present:
            fields[key] = value

    conv = store.update(cid, **fields)
    if conv is None:
        return jsonify({'error': f'会话不存在：{cid}'}), 404
    return jsonify({'conversation': _with_run_status(conv)})


@bp.delete('/conversations/<cid>')
def delete_conversation(cid: str):
    """删除会话（后台仍在执行的会话拒绝删除）。"""
    store = current_app.config['CONVERSATION_STORE']
    with _idle_guard([cid]) as busy:
        # 判定与删除在运行时锁内一次完成：不会出现「查到空闲 → 新回合提交
        # → 才执行删除」的竞态，worker 也就不会继续往已删会话写库。
        if busy:
            return jsonify({'error': '该会话正在后台执行，请先取消当前对话再删除'}), 409
        if not store.delete(cid):
            return jsonify({'error': f'会话不存在：{cid}'}), 404
    # 计划任务不落库；会话删除后立刻移除其进程内任务，避免无主后台触发。
    _schedule_manager().remove_conversation(cid)
    return ('', 204)


@bp.get('/runs/active')
def active_runs():
    """认证边界内的轻量运行列表；只包含 busy 根 Run 的会话 id 和状态。"""
    runtime = current_app.config.get('RUN_MANAGER')
    return jsonify({'runs': runtime.active_statuses() if runtime is not None else {}})


@bp.get('/conversations/<cid>/run')
def get_run_status(cid: str):
    """读取会话的后台 Run 状态快照（前端打开 / 切换会话时先查此接口）。

    查询参数：
        replay —— 1/true/yes 时附带根回合恢复快照 `run.recovery`；
                  缺省不带（忙闲轮询不必搬运整段历史）。

    返回：
        {"status": "idle|queued|running|waiting_input|done|failed|cancelled",
         "run": {...} | null, "last_seq": int, "base_seq": int}

    `last_seq` 是事件游标上界；`base_seq` 之前的事件已不可回放
    （此时订阅会先收到 reset 段，前端应改为 replay=1 重取恢复快照）。

    `run.recovery`（仅 replay=1）：
        {"messages": [...],  # 本根回合提交给引擎的消息前缀（含本轮用户消息）
         "events":   [...],  # 该根回合公开事件的有序无损压缩快照
         "cursor":   int,    # 快照覆盖到的最后一个 seq
         "history_start_index": int, "replay_since": int,
         "root_run_id": str, "truncated": bool}
    前端据 messages 回放前缀、据 events 重建活跃回合，再
    `GET /events?since=cursor` 接续实时输出。恢复快照不受事件环形缓冲
    淘汰影响；消息前缀尚未确定时不会下发半截 recovery（键缺席）。
    """
    store = current_app.config['CONVERSATION_STORE']
    if not store.contains(cid):
        return jsonify({'error': f'会话不存在：{cid}'}), 404
    runtime = current_app.config.get('RUN_MANAGER')
    if runtime is None:
        return jsonify({
            'conversation_id': cid, 'status': 'idle', 'run': None,
            'last_seq': 0, 'base_seq': 0,
        })
    replay = (request.args.get('replay') or '').strip().lower() in ('1', 'true', 'yes')
    if replay and request.args.get('window') == '1':
        return jsonify(runtime.status(cid, include_recovery=True, history_window=(HISTORY_PAGE_TURNS, HISTORY_PAGE_MAX)))
    return jsonify(runtime.status(cid, include_recovery=replay))


def _authenticated_mode() -> bool:
    auth = current_app.extensions.get('nyaliv3_auth')
    return auth is not None and not auth.local


def _stream_access_check():
    auth = current_app.extensions.get('nyaliv3_auth')
    return auth.capture_stream_check() if auth is not None and not auth.local else None


@bp.get('/conversations/<cid>/events')
def stream_run_events(cid: str):
    """订阅会话事件流（NDJSON，含 run_start / run_wait / run_end / ping 控制段）。

    查询参数：
        since —— 已消费的最大事件 seq（默认 0，即从缓冲最早处补播）

    与 /chat 的兼容桥不同，本接口在 Run 进入 waiting_input 时**不结束**，
    用户回答后的恢复段会继续推给同一订阅。客户端断开只取消订阅。
    """
    store = current_app.config['CONVERSATION_STORE']
    if not store.contains(cid):
        return jsonify({'error': f'会话不存在：{cid}'}), 404
    raw_since = request.args.get('since') or '0'
    try:
        since = int(raw_since)
    except ValueError:
        return jsonify({'error': '查询参数 "since" 必须是整数'}), 400
    runtime = current_app.config.get('RUN_MANAGER')
    if runtime is None:
        return jsonify({'error': '运行时未启用'}), 503

    access_check = _stream_access_check()

    def generate():
        for item in runtime.subscribe(
            cid, since, include_control=True, stop_on_waiting=False, ping=True,
            access_check=access_check,
        ):
            yield json.dumps(item, ensure_ascii=False) + '\n'

    return Response(
        stream_with_context(generate()),
        mimetype='application/x-ndjson',
        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
    )


@bp.post('/conversations/<cid>/cancel')
def cancel_run(cid: str):
    """协作取消会话当前的后台 Run（断开 HTTP 不再等于停止生成）。"""
    store = current_app.config['CONVERSATION_STORE']
    if not store.contains(cid):
        return jsonify({'error': f'会话不存在：{cid}'}), 404
    runtime = current_app.config.get('RUN_MANAGER')
    if runtime is None:
        return jsonify({'error': '当前没有正在执行的对话'}), 409
    ok, error = runtime.cancel(cid)
    if not ok:
        return jsonify({'error': error}), 409
    return jsonify(runtime.status(cid)), 202


@bp.post('/conversations/<cid>/run/messages')
def append_run_message(cid: str):
    if _same_origin_write():
        return jsonify({'error': '追加消息仅允许从当前服务页面发起'}), 403
    store = current_app.config['CONVERSATION_STORE']
    if not store.contains(cid):
        return jsonify({'error': f'会话不存在：{cid}'}), 404
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400
    for key in ('root_run_id', 'client_message_id', 'content'):
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            return jsonify({'error': f'字段 "{key}" 必须是非空字符串'}), 400
    runtime = current_app.config.get('RUN_MANAGER')
    if runtime is None or not runtime.enqueue_user_message(
        cid, data['root_run_id'], data['client_message_id'], data['content'],
    ):
        return jsonify({'error': '当前根回合不接受该消息，或消息 ID 已被使用'}), 409
    return ('', 202)


@bp.post('/conversations/<cid>/retry-now')
def retry_run_now(cid: str):
    if _same_origin_write():
        return jsonify({'error': '立即重试仅允许从当前服务页面发起'}), 403
    store = current_app.config['CONVERSATION_STORE']
    if not store.contains(cid):
        return jsonify({'error': f'会话不存在：{cid}'}), 404
    data = request.get_json(silent=True)
    retry_id = data.get('retry_id') if isinstance(data, dict) else None
    if not isinstance(retry_id, str) or not re.fullmatch(r'[0-9a-f]{32}', retry_id):
        return jsonify({'error': '缺少有效的 retry_id'}), 400
    runtime = current_app.config.get('RUN_MANAGER')
    if runtime is None or not runtime.retry_now(cid, retry_id):
        return jsonify({'error': '该次重试已开始、结束或不再可控制'}), 409
    return ('', 202)

def _bridge_stream(
    runtime, conversation_id: str, run, since: int | None = None, follow: bool = False,
) -> Response:
    """NDJSON 客户端桥：订阅后台 Run 的事件并按原格式流式返回。

    默认（follow=False）与改造前逐段一致：过滤控制段、在 waiting_input 处结束流，
    旧前端随后 POST /answer 开新流。差别只有两点：事件多一个 `seq` 字段
    （旧前端忽略），以及**断开不再终止执行**。

    follow=True 供新前端使用：一条流贯穿整个回合（含多次挂起恢复），
    并产出 run_start / run_wait / run_end 控制段供状态机使用。
    """
    start = run.first_seq if since is None else since
    access_check = _stream_access_check()

    def generate():
        for item in runtime.subscribe(
            conversation_id, start,
            include_control=follow, stop_on_waiting=not follow, ping=follow,
            access_check=access_check,
        ):
            yield json.dumps(item, ensure_ascii=False) + '\n'

    return Response(
        stream_with_context(generate()),
        mimetype='application/x-ndjson',
        headers={
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no',
            'X-Run-Id': run.id,
            'X-Event-Since': str(start),
        },
    )


def _chat_events(
    *,
    instance,
    role: str,
    model: str,
    effort: str,
    thinking: bool,
    messages: list[dict],
    max_rounds: int | None,
    skill_catalog,
    store,
    conversation_id: str | None,
    conversation_cwd: str,
    cancel_event=None,
    reasoning_deadline: str | None = None,
):
    """构造本回合的引擎事件生成器（产出 dict 段，不做 JSON 序列化）。

    旧请求绑定路径与 Runtime 后台路径共用同一段逻辑，避免双实现漂移。

    Args:
        cancel_event: 协作取消信号（Runtime 路径传 ``run.cancel``，旧请求
            绑定路径传 None）。引擎在模型请求、退避等待与工具边界检查它，
            置位后按「已取消」收敛，绝不降级成一次普通失败后继续重试。
    """
    prompt = prepare_prompt(instance, model, skill_catalog=skill_catalog)
    if conversation_cwd:
        # 会话工作目录注入 system prompt（环境信息「工作目录」行）；
        # 未设置时保留默认（进程当前目录）。
        prompt.cwd = conversation_cwd
    seq = MessageSeq()
    seq.system(prompt.build())

    for m in messages:
        # Skill 与时间都已冻结在可信 user_meta 中；原始 content 永不改写。
        seq.append(
            m['role'],
            m.get('content', ''),
            reasoning=m.get('reasoning_content'),
            reasoning_summary=m.get('reasoning_summary'),
            tool_calls=m.get('tool_calls'),
            tool_call_id=m.get('tool_call_id'),
            tool_results=m.get('tool_results'),
            image_inputs=m.get('image_inputs'),
            image_outputs=m.get('image_outputs'),
            response_items=m.get('response_items'),
            response_origin=m.get('response_origin'),
            timing=m.get('timing') if m['role'] == 'assistant' else None,
            user_meta=m.get('user_meta'),
        )

    # 会话被中断（挂起提问/确认未回答、工具执行 OOM/中断、客户端断开）时，
    # 历史中可能残留「assistant 带 tool_calls 但没有 tool 响应」的未闭合
    # 序列，直接请求模型 API 会因 tool_call_id 无对应响应返回 400。
    # 这里先补全缺失的 tool 响应再进入引擎；修复后的干净序列也会在本轮
    # 结束时由 _persist_conversation 写回会话数据库，实现历史自愈。
    repaired = seq.repair_unanswered_tool_calls()
    if repaired:
        yield {
            'type': 'tool_result',
            'content': f'检测到 {repaired} 个未完成的工具调用（会话中断残留），已自动收尾',
            'ok': False,
        }

    yield from run_agent(
        seq,
        prompt,
        model=model,
        effort=effort,
        thinking=thinking,
        max_rounds=max_rounds,
        role=role,
        conversation_store=store,
        conversation_id=conversation_id,
        cwd=conversation_cwd or None,
        cancel_event=cancel_event,
        reasoning_deadline=reasoning_deadline,
    )


def _prepare_user_message(data, store, cid, skill_catalog, model):
    """只由服务端构造新 user 消息，客户端不能携带历史或冻结元数据。"""
    manual_skill = data.get('manual_skill')
    if manual_skill is not None and not isinstance(manual_skill, str):
        return None, '字段 "manual_skill" 必须是 Skill name 字符串'
    offset = data.get('timezone_offset')
    if offset is not None and (type(offset) is not int or not -1439 <= offset <= 1439):
        return None, 'timezone_offset 必须是 -1439～1439 的整数'
    try:
        skill_prompt = skill_catalog.loaded_prompt(manual_skill) if manual_skill is not None else None
        files, images = resolve_attachments(store, cid, data.get('attachment_ids', []))
    except (SkillError, AttachmentError, OSError, ValueError) as exc:
        return None, str(exc)
    kinds = {file.get('media_kind') for file in files}
    if images or kinds.intersection({'audio', 'video'}):
        cfg = current_app.config['MODEL_SOURCE_STORE'].require(model)
        if images and not cfg.get('supports_vision', True):
            return None, '当前模型不支持图片，请切换视觉模型后发送'
        if 'audio' in kinds and (cfg.get('api_type') != 'responses' or not cfg.get('supports_audio', False)):
            return None, '当前模型不支持原生音频输入，请切换支持音频的 Responses 模型'
        if 'video' in kinds and not video_enabled(cfg):
            return None, '当前模型不支持视频和文件 API，请切换支持视频的 Responses 模型'
        try:
            for file in files:
                if file.get('media_kind') in ('audio', 'video'):
                    read_media(store, cid, file['id'], file['media_kind'])
                    if file['media_kind'] == 'audio' and not cfg.get('supports_file_api'):
                        audio_prefix(file['mime'], file['size'])
        except ValueError as exc:
            return None, str(exc)
    message = {
        'role': 'user', 'content': data.get('content', ''),
        'user_meta': freeze_user_meta(
            timezone_offset=offset,
            skill={'name': manual_skill, 'title': manual_skill, 'content': skill_prompt}
                  if skill_prompt is not None else None,
            files=files,
        ),
    }
    if images:
        message['image_inputs'] = images
    return message, None


def _chat_saved(data, reg, store, skill_catalog, max_rounds):
    cid = data['conversation_id']
    if not isinstance(cid, str) or not cid:
        return jsonify({'error': '字段 "conversation_id" 必须是非空字符串'}), 400
    if 'messages' in data:
        return jsonify({'error': '已保存会话只接受操作，不接受 messages 历史'}), 400
    operation = data.get('operation')
    if operation not in ('append', 'edit', 'regenerate'):
        return jsonify({'error': 'operation 必须是 append、edit 或 regenerate'}), 400
    revision = data.get('expected_history_revision')
    if type(revision) is not int or revision < 0:
        return jsonify({'error': 'expected_history_revision 必须是非负整数'}), 400
    turn_id = data.get('client_turn_id')
    if not isinstance(turn_id, str) or not turn_id.strip() or len(turn_id) > 128:
        return jsonify({'error': 'client_turn_id 必须是 1～128 字符的非空字符串'}), 400
    index = data.get('message_index')
    if operation == 'append' and 'message_index' in data:
        return jsonify({'error': 'append 不接受 message_index'}), 400
    if operation != 'append' and (type(index) is not int or not 0 <= index < 2**63):
        return jsonify({'error': 'message_index 必须是有效的非负整数'}), 400
    if operation == 'regenerate':
        if any(key in data for key in ('content', 'manual_skill', 'attachment_ids', 'timezone_offset')):
            return jsonify({'error': 'regenerate 只使用原有消息，不接受新内容、附件、Skill 或时间'}), 400
    else:
        content = data.get('content')
        if not isinstance(content, str) or (not content.strip() and not data.get('attachment_ids')):
            return jsonify({'error': 'content 必须是字符串，空消息至少需要一个附件'}), 400

    model = data['model']
    effort = normalize_effort(data.get('effort', 'high'))
    _, thinking = _resolve_effort_thinking(model, effort, data.get('thinking', True))
    settings = {'model': model, 'effort': effort, 'thinking': thinking}
    for key in SAMPLING_FIELDS:
        present, value, error = _sampling_value(data, key)
        if error:
            return jsonify({'error': error}), 400
        if present:
            settings[key] = value

    user = None
    if operation != 'regenerate':
        user, error = _prepare_user_message(data, store, cid, skill_catalog, model)
        if error:
            return jsonify({'error': error}), 400

    runtime = current_app.config.get('RUN_MANAGER')
    if runtime is None:
        return jsonify({'error': '已保存会话需要后台运行时', 'code': 'runtime_unavailable'}), 503

    rejection = None

    def admit():
        nonlocal rejection
        head = store.get_history_head(cid, index)
        if head is None:
            rejection = (404, {'error': f'会话不存在：{cid}'})
        elif head['role'] in RETIRED_ROLES:
            rejection = (403, {'error': '该角色已退役，旧会话仅允许查看历史', 'read_only': True})
        elif head['history_revision'] != revision:
            rejection = (409, {'error': HISTORY_CONFLICT, 'code': 'history_conflict',
                               'history_revision': head['history_revision']})
        elif operation == 'edit' and head['target_role'] != 'user':
            rejection = (400, {'error': 'edit 必须指向现有的用户消息'})
        elif operation == 'regenerate' and head['target_role'] not in ('assistant', 'subagent'):
            rejection = (400, {'error': 'regenerate 必须指向现有的回复消息'})
        return rejection[1]['error'] if rejection else None

    def events(run):
        # 在会话执行锁内才加载整段模型历史；HTTP 接受阶段只读取版本和目标角色。
        conv = store.get(cid)
        if conv is None or conv['history_revision'] != revision:
            raise RuntimeError(HISTORY_CONFLICT)
        instance = reg.get(conv['role'])
        if instance is None:
            raise RuntimeError(f'会话角色已不可用：{conv["role"]}')
        if store.update(cid, expected_history_revision=revision, **settings) is None:
            raise RuntimeError(HISTORY_CONFLICT)
        messages = conv['messages'] if operation == 'append' else conv['messages'][:index]
        if user is not None:
            messages.append(user)
        runtime.attach_initial_messages(run, messages)
        yield from _chat_events(
            instance=instance, role=conv['role'], model=model, effort=effort, thinking=thinking,
            messages=messages, max_rounds=max_rounds, skill_catalog=skill_catalog,
            store=store, conversation_id=cid, conversation_cwd=conv['cwd'] or '',
            cancel_event=run.cancel,
        )

    run, error = runtime.submit(cid, events, kind='chat', client_turn_id=turn_id, admit=admit)
    if run is None:
        if rejection:
            status, body = rejection
            return jsonify(body), status
        return jsonify({'error': error, 'code': 'run_busy'}), 409
    return _bridge_stream(runtime, cid, run, follow=bool(data.get('follow')))


@contextmanager
def _local_stream_log(kind: str, pending_id: str | None = None):
    """仅覆盖未经过 RunManager 的本机流；不保留事件或修改 NDJSON。"""
    started = time.monotonic()
    status = 'done'

    def observe(item):
        nonlocal status
        if not isinstance(item, dict) or status == 'engine_error':
            return
        if item.get('type') == 'error':
            status = 'engine_error'
        elif item.get('type') in ('question', 'confirm') and item.get('id') and not item.get('auto'):
            status = 'waiting_input'

    emit('local_stream.started', kind=kind, pending_id=pending_id)
    try:
        yield observe
    except GeneratorExit:
        if status == 'done':
            status = 'closed'
        raise
    except BaseException as exc:
        status = 'failed'
        emit('local_stream.exception', level='ERROR', kind=kind, pending_id=pending_id, exc=exc)
        raise
    finally:
        emit('local_stream.finished', level='ERROR' if status in ('failed', 'engine_error') else 'INFO',
             kind=kind, pending_id=pending_id, status=status,
             elapsed_ms=int((time.monotonic() - started) * 1000))


@bp.post('/chat')
def chat():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400

    reg: PromptRegistry = current_app.config['PROMPT_REGISTRY']
    error = _validate_chat_settings(data, current_app.config['MODEL_ALLOWLIST'])
    if error:
        return jsonify({'error': error}), 400
    store = current_app.config['CONVERSATION_STORE']
    skill_catalog = current_app.config['SKILL_CATALOG']
    max_rounds = current_app.config['MAX_ROUNDS']
    if data.get('conversation_id') is not None:
        return _chat_saved(data, reg, store, skill_catalog, max_rounds)

    error = _validate_ephemeral_chat(data, reg)
    if error:
        return jsonify({'error': error}), 400
    _, _, error = _sampling_value(data, 'service_tier')
    if error:
        return jsonify({'error': error}), 400
    _, deadline, error = _sampling_value(data, 'reasoning_deadline')
    if error:
        return jsonify({'error': error}), 400
    model = data['model']
    effort = normalize_effort(data.get('effort', 'high'))
    _, thinking = _resolve_effort_thinking(model, effort, data.get('thinking', True))
    messages = data['messages']
    if any(m.get('image_inputs') or m.get('image_outputs') for m in messages):
        return jsonify({'error': '未关联会话时不能提交图片 Artifact 引用'}), 400
    for message in messages:
        message.pop('response_items', None)
        message.pop('response_origin', None)
    reconcile_user_meta(messages, [])
    if messages[-1]['role'] == 'user':
        user, error = _prepare_user_message({**data, 'content': messages[-1].get('content', '')},
                                            store, None, skill_catalog, model)
        if error:
            return jsonify({'error': error}), 400
        messages[-1]['user_meta'] = user['user_meta']
    elif any(data.get(key) is not None for key in ('manual_skill', 'timezone_offset')) or data.get('attachment_ids'):
        return jsonify({'error': 'Skill、附件与时间只能用于最新 user 消息'}), 400

    def events(cancel_event=None):
        instance = reg.get(data['role'])
        if instance is None:
            raise RuntimeError(f'会话角色已不可用：{data["role"]}')
        yield from _chat_events(
            instance=instance, role=data['role'], model=model, effort=effort, thinking=thinking,
            messages=messages, max_rounds=max_rounds, skill_catalog=skill_catalog,
            store=store, conversation_id=None, conversation_cwd='', cancel_event=cancel_event,
            reasoning_deadline=deadline,
        )

    if _authenticated_mode():
        runtime = current_app.config.get('RUN_MANAGER')
        if runtime is None:
            return jsonify({'error': '认证模式需要后台运行时', 'code': 'runtime_unavailable'}), 503
        runtime_key = 'ephemeral-' + uuid4().hex
        run, error = runtime.submit(runtime_key, lambda run: events(run.cancel),
                                    kind='chat', initial_messages=messages)
        if run is None:
            return jsonify({'error': error}), 409
        return _bridge_stream(runtime, runtime_key, run, follow=bool(data.get('follow')))

    def generate():
        try:
            with _local_stream_log('chat') as observe, closing(events()) as gen:
                for item in gen:
                    observe(item)
                    yield json.dumps(item, ensure_ascii=False) + '\n'
        except Exception as exc:
            yield json.dumps({'type': 'error', 'content': f'{type(exc).__name__}: {exc}'},
                             ensure_ascii=False) + '\n'

    return Response(stream_with_context(generate()), mimetype='application/x-ndjson',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@bp.post('/answer')
def answer():
    """回答挂起的问题，恢复 Agent 对话（NDJSON 流式返回后续输出）。

    请求体：{"question_id": str, "answer": str}

    校验失败返回 400；question_id 不存在或已过期时，流中返回 error 段。
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '请求体必须是 JSON 对象'}), 400

    qid = data.get('question_id')
    if not isinstance(qid, str) or not qid:
        return jsonify({'error': '字段 "question_id" 必须是非空字符串'}), 400

    ans = data.get('answer')
    if not isinstance(ans, str) or not ans:
        return jsonify({'error': '字段 "answer" 必须是非空字符串'}), 400

    reg: PromptRegistry = current_app.config['PROMPT_REGISTRY']
    store = current_app.config['CONVERSATION_STORE']
    # 先窥视真实挂起上下文；resume_agent 仍以 pending claim 原子认领/消费。
    # RunManager 再校验当前状态，避免并发双答（包括没有 cid 的遗留入口）。
    pending = pending_store.get(qid)
    if pending is None:
        emit('pending.answer_rejected', pending_id=qid, reason='missing')
        return jsonify({'error': '挂起的问题不存在或已被处理'}), 409
    action_error = validate_pending_answer(pending, ans)
    if action_error:
        emit('pending.answer_rejected', pending_id=qid, reason='invalid_answer')
        return jsonify({'error': action_error}), 400
    pending_conversation_id = pending.get('conversation_id')
    pending_conv = store.get(pending_conversation_id) if pending_conversation_id else None
    if pending.get('role') in RETIRED_ROLES or (pending_conv and pending_conv.get('role') in RETIRED_ROLES):
        emit('pending.answer_rejected', pending_id=qid, reason='read_only')
        return jsonify({'error': '该角色已退役，不能恢复历史任务', 'read_only': True}), 403
    skill_catalog = current_app.config['SKILL_CATALOG']

    def _resume(cancel_event=None):
        return resume_agent(
            qid, ans, reg, conversation_store=store, skill_catalog=skill_catalog,
            cancel_event=cancel_event,
        )

    def _resume_events(run):
        """恢复段的事件生成器：先补一个「该问题已回答」的公开事件。

        它同时进入实时事件流与根回合快照，因此刷新 / 重连后回放到这里时，
        历史授权卡片会被标成已回答，只有 run.pending 指向的那个问题可交互。
        """
        yield {'type': 'question_answered', 'id': qid, 'answer': ans}
        yield from _resume(cancel_event=run.cancel)

    # Authenticated answers also run detached for legacy/no-cid clients.
    runtime = current_app.config.get('RUN_MANAGER')
    authenticated = _authenticated_mode()
    if (authenticated or pending_conversation_id) and runtime is None:
        return jsonify({'error': '恢复该回合需要后台运行时', 'code': 'runtime_unavailable'}), 503
    if runtime is not None and (authenticated or pending_conversation_id):
        runtime_key = (pending_conversation_id or runtime.conversation_for_pending(qid)
                       or ('ephemeral-answer-' + qid))
        # 同一孤立 qid 使用稳定键：两个请求都在 submit 前完成 get 时也只能
        # 有一个恢复段。兼容开关仅由这个已检查真实 pending 的内部入口传入。
        retry_checkpoint = (pending.get('subagent') or pending).get('model_retry') or {}
        run, submit_error = runtime.submit(
            runtime_key,
            _resume_events,
            kind='subagent_resume' if pending.get('subagent_resume') else 'answer',
            resume_qid=qid,
            allow_orphan_resume=True,
            resume_question=retry_checkpoint.get('event'),
            # 正常情况下恢复段继承同一个根快照，这份前缀只在根快照已丢失
            # （进程重启后的遗留挂起、LRU 淘汰）时兜底，避免前端反复空转。
            # 挂起状态里存的是引擎真实历史（[0] 是 system，不外发）；
            # 拿不到就传 None——宁可不给 recovery，也不能用空前缀抹掉历史。
            initial_messages=((pending.get('messages') or [])[1:] or None) if pending else None,
        )
        if run is None:
            return jsonify({'error': submit_error}), 409
        if data.get('stream') is False:
            # 新前端：答案只做投递，后续事件仍从既有的 /chat follow 流或
            # /events 订阅推送，避免同一事件被两条流重复渲染。
            return jsonify({
                'run_id': run.id,
                'conversation_id': pending_conversation_id,
                'since': run.first_seq,
            }), 202
        return _bridge_stream(runtime, runtime_key, run)

    def _generate_unlocked():
        gen = None
        try:
            with _local_stream_log('answer', qid) as observe:
                gen = _resume()
                try:
                    for item in gen:
                        observe(item)
                        yield json.dumps(item, ensure_ascii=False) + '\n'
                finally:
                    # 客户端断开（GeneratorExit）或迭代终止时，显式关闭引擎链
                    gen.close()
        except GeneratorExit:
            raise
        except Exception as e:
            yield json.dumps(
                {'type': 'error', 'content': f'{type(e).__name__}: {e}'},
                ensure_ascii=False,
            ) + '\n'

    def generate():
        with conversation_activity.hold(pending_conversation_id):
            yield from _generate_unlocked()

    return Response(
        stream_with_context(generate()),
        mimetype='application/x-ndjson',
        headers={
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no',
        },
    )



def _workbench_conversation(cid, *, write=False):
    store = current_app.config['CONVERSATION_STORE']
    conv = store.get(cid, public=True)
    if conv is None:
        return store, None, (jsonify({'error': f'会话不存在：{cid}'}), 404)
    if write and conv.get('read_only'):
        return store, conv, (jsonify({'error': '该角色已退役，历史会话只读', 'read_only': True}), 403)
    return store, conv, None


@bp.route('/conversations/<cid>/tools', methods=['GET', 'PUT'])
def conversation_tools(cid):
    store, conv, error = _workbench_conversation(cid, write=request.method == 'PUT')
    if error:
        return error
    instance = current_app.config['PROMPT_REGISTRY'].get(conv['role'])
    if instance is None:
        return jsonify({'tools': [], 'disabled': sorted(tool_policy.disabled_tools(store, cid))})
    available_model = conv['model'] if current_app.config['MODEL_SOURCE_STORE'].contains(conv['model']) else None
    prompt = prepare_prompt(instance, available_model, skill_catalog=current_app.config['SKILL_CATALOG'])
    payload = tool_policy.policy_payload(prompt, store, cid)
    if request.method == 'PUT':
        origin_error = _same_origin_write()
        if origin_error:
            return jsonify({'error': origin_error}), 403
        data = request.get_json(silent=True)
        disabled = data.get('disabled') if isinstance(data, dict) else None
        names = {item['name'] for item in payload['tools']}
        if not isinstance(disabled, list) or any(not isinstance(name, str) or name not in names for name in disabled):
            return jsonify({'error': 'disabled 必须是当前会话可选择工具的名称数组'}), 400
        store.set_state(cid, tool_policy.NAMESPACE, tool_policy.KEY, sorted(set(disabled)))
        payload = tool_policy.policy_payload(prompt, store, cid)
    return jsonify(payload)


def _subagent_resume_runtime():
    if _authenticated_mode() or current_app.config.get('RUNTIME_V1_ENABLED'):
        return current_app.config.get('RUN_MANAGER')
    return None


def _submit_subagent_resume(store, cid, sid, resume_id):
    if not isinstance(resume_id, str) or not re.fullmatch(r'[0-9a-f]{32}', resume_id):
        return jsonify({'error': '缺少有效的子代理中断检查点'}), 400
    runtime = _subagent_resume_runtime()
    if runtime is None:
        return jsonify({'error': '手动继续子代理需要后台运行时'}), 409
    reg = current_app.config['PROMPT_REGISTRY']
    catalog = current_app.config['SKILL_CATALOG']
    max_rounds = current_app.config['MAX_ROUNDS']
    with runtime.busy_guard([cid]) as busy:
        if busy:
            return jsonify({'error': '请等待当前会话运行结束，再继续中断的子代理'}), 409
        checkpoint = store.get_state(cid, SUBAGENT_RESUME_NAMESPACE, resume_id)
        conv = store.get(cid)
        if not checkpoint or checkpoint['id'] != sid or not conv or not any(
            (record['id'], record['resume_id'], call_id) == (sid, resume_id, checkpoint['parent_call_id'])
            for _, record, call_id in interrupted_subagent_records(conv['messages'])
        ):
            return jsonify({'error': '该子代理不在可继续的中断状态，或检查点已被处理'}), 409
        model = checkpoint['model']
        allowlist = current_app.config.get('MODEL_ALLOWLIST')
        if (not current_app.config['MODEL_SOURCE_STORE'].contains(model)
                or (allowlist and model not in allowlist)):
            return jsonify({'error': '子代理的模型不可用或不在允许列表中'}), 409
        prompt = reg.get(conv['role'])
        if (prompt is None or not getattr(prompt.get_tool_by_name('subagent'), 'streaming', False)
                or tool_policy.is_disabled(store, cid, 'subagent')):
            return jsonify({'error': '当前会话不能运行子代理'}), 409

        def events(run):
            yield from resume_interrupted_subagent(
                store.get(cid), store, reg, catalog, resume_id, checkpoint, max_rounds, run.cancel,
            )

        run, failure = runtime.submit(cid, events, kind='subagent_resume', initial_messages=conv['messages'])
        if failure:
            return jsonify({'error': failure}), 409
        return jsonify({'accepted': True, 'id': sid, 'state': run.status, 'run_id': run.id}), 202


@bp.post('/conversations/<cid>/subagents/<sid>/control')
def control_subagent(cid, sid):
    store, _conv, error = _workbench_conversation(cid, write=True)
    if error:
        return error
    origin_error = _same_origin_write()
    if origin_error:
        return jsonify({'error': origin_error}), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get('action') not in ('stop', 'switch_model', 'resume'):
        return jsonify({'error': 'action 必须是 stop、switch_model 或 resume'}), 400
    action = data['action']
    if action in ('stop', 'resume') and any(key in data for key in ('model', 'effort')):
        return jsonify({'error': f'{action} 不接受 model / effort'}), 400
    if action == 'resume':
        return _submit_subagent_resume(store, cid, sid, data.get('resume_id'))
    model, effort = data.get('model'), data.get('effort')
    if action == 'switch_model':
        if not isinstance(model, str) or not model.strip():
            return jsonify({'error': 'switch_model 需要有效 model'}), 400
        if effort is not None and effort not in ('low', 'medium', 'high', 'xhigh', 'max'):
            return jsonify({'error': 'effort 必须是 low/medium/high/xhigh/max'}), 400
        allowlist = current_app.config.get('MODEL_ALLOWLIST')
        if (not current_app.config['MODEL_SOURCE_STORE'].contains(model)
                or (allowlist and model not in allowlist)):
            return jsonify({'error': '目标模型不可用或不在允许列表中'}), 409
    runtime = current_app.config.get('RUN_MANAGER')
    if runtime is None:
        return jsonify({'error': '当前未提供子代理运行时控制'}), 409
    result, failure = runtime.control_child(
        cid, sid, action, model=model, effort=effort, resolve=resolve_effort_thinking,
    )
    if failure:
        return jsonify({'error': failure}), 409
    return jsonify(result), 202


@bp.get('/conversations/<cid>/context')
def conversation_context(cid):
    store, _conv, error = _workbench_conversation(cid)
    if error:
        return error
    return jsonify(store.get_state(cid, context_usage.NAMESPACE, context_usage.KEY) or context_usage.empty_snapshot())


@bp.get('/conversations/<cid>/async-tasks')
def conversation_async_tasks(cid):
    _store, _conv, error = _workbench_conversation(cid)
    if error:
        return error
    from tools.shell_tools import list_async_tasks
    keys = ('id', 'cmd', 'cwd', 'status', 'started_at', 'finished_at', 'exit_code', 'subagent_id')
    return jsonify({'tasks': [{key: task.get(key) for key in keys} for task in list_async_tasks(cid)]})


@bp.get('/files')
def list_files():
    error = _directory_origin_error()
    if error:
        return jsonify({'error': error}), 403
    roots = _directory_roots()
    raw = request.args.get('path', '').strip()
    if not raw:
        return jsonify({'path': '', 'parent': '', 'entries': [dict(r, is_dir=True, size=0) for r in roots], 'roots': roots})
    try:
        path = local_path(raw)
        entries = []
        with os.scandir(path) as items:
            for item in items:
                try:
                    is_dir = item.is_dir()
                    entries.append({'name': item.name, 'path': item.path, 'is_dir': is_dir,
                                    'size': 0 if is_dir else item.stat().st_size})
                except OSError:
                    continue
    except AttachmentError as exc:
        return jsonify({'error': str(exc)}), 400
    except (FileNotFoundError, NotADirectoryError):
        return jsonify({'error': '目录不存在'}), 404
    except OSError:
        return jsonify({'error': '没有权限读取此目录'}), 403
    entries.sort(key=lambda item: (not item['is_dir'], item['name'].casefold()))
    return jsonify({'path': str(path), 'parent': str(path.parent) if path.parent != path else '',
                    'entries': entries, 'roots': roots})


@bp.post('/conversations/<cid>/attachments')
def conversation_attachments(cid):
    error = _same_origin_write()
    if error:
        return jsonify({'error': error}), 403
    store, conv, error = _workbench_conversation(cid, write=True)
    if error:
        return error
    request.max_content_length = MAX_BATCH + 1024 * 1024  # multipart 头有独立的有界余量
    try:
        if request.is_json:
            data = request.get_json(silent=True)
            result = register_attachments(store, conv, paths=data.get('paths') if isinstance(data, dict) else None)
        else:
            result = register_attachments(store, conv, uploads=request.files.getlist('files'))
        return jsonify({'attachments': result}), 201
    except (AttachmentError, ValueError, OSError) as exc:
        return jsonify({'error': str(exc)}), 400


@bp.get('/conversations/<cid>/attachments/<aid>/preview')
def attachment_preview(cid, aid):
    store, _conv, error = _workbench_conversation(cid)
    if error:
        return error
    try:
        path, mime = preview_path(store, cid, aid)
    except (AttachmentError, ValueError, OSError):
        return jsonify({'error': '图片附件未授权、不存在或已损坏'}), 404
    return send_file(path, mimetype=mime, as_attachment=False, conditional=True)


@bp.route('/settings/title', methods=['GET', 'PUT'])
def title_settings():
    from .title_generation import NAMESPACE, KEY
    store = current_app.config['SETTINGS_STORE']
    if request.method == 'PUT':
        origin_error = _same_origin_write()
        if origin_error:
            return jsonify({'error': origin_error}), 403
        data = request.get_json(silent=True)
        model = data.get('model') if isinstance(data, dict) else None
        error = _model_error(model, current_app.config['MODEL_ALLOWLIST'])
        if error:
            return jsonify({'error': error}), 400
        store.set(NAMESPACE, KEY, model)
    return jsonify({'model': store.get(NAMESPACE, KEY, '')})


def _with_run_status(conv):
    runtime = current_app.config.get('RUN_MANAGER')
    status = runtime.status(conv['id']).get('status', 'idle') if runtime else 'idle'
    if status not in ('queued', 'running', 'waiting_input'):
        # 兼容尚未启用 Runtime 的直连入口；只读既有协调器，不另造持久化忙闲状态。
        with conversation_activity._guard:
            lock = conversation_activity._locks.get(conv['id'])
            running = lock is not None and lock.locked()
        if running:
            status = 'running'
        else:
            with pending_store._lock:
                if any(item.get('conversation_id') == conv['id'] for item in pending_store._items.values()):
                    status = 'waiting_input'
    conv['run_status'] = status
    conv['read_only'] = conv.get('role') in RETIRED_ROLES
    return conv


def _validate_chat_settings(data: dict, model_allowlist: list[str] | None) -> str | None:
    model = data.get('model')
    model_error = _model_error(model, model_allowlist)
    if model_error:
        return model_error

    effort = normalize_effort(data.get('effort', 'high'))
    if effort not in VALID_EFFORTS:
        return f'字段 "effort" 只能是 {" / ".join(VALID_EFFORTS)}，收到：{effort!r}'

    thinking = data.get('thinking', True)
    if not isinstance(thinking, bool):
        return '字段 "thinking" 必须是布尔值'
    return None


def _validate_ephemeral_chat(data: dict, reg: PromptRegistry) -> str | None:
    role = data.get('role')
    if not isinstance(role, str) or not role:
        return '字段 "role" 必须是非空字符串'
    if role in RETIRED_ROLES:
        return '该角色已退役，旧会话仅允许查看历史，不能继续聊天'
    if not reg.contains(role):
        return f'未知角色 "{role}"，可用角色：{reg.keys()}'
    messages = data.get('messages')
    if not isinstance(messages, list) or not messages:
        return '字段 "messages" 必须是非空数组'

    for i, m in enumerate(messages):
        if not isinstance(m, dict):
            return f'messages[{i}] 必须是对象'
        r = m.get('role')
        if r not in VALID_HISTORY_ROLES:
            return (
                f'messages[{i}].role 只能是 {" / ".join(VALID_HISTORY_ROLES)}'
                '（system 由 role 字段自动生成），收到：' + repr(r)
            )
        if not isinstance(m.get('content', ''), str):
            return f'messages[{i}].content 必须是字符串'
        if 'reasoning_summary' in m and (
            not isinstance(m.get('reasoning_summary'), list)
            or not all(isinstance(x, str) for x in m.get('reasoning_summary'))
        ):
            return f'messages[{i}].reasoning_summary 必须是字符串数组'
        if 'response_items' in m and not isinstance(m.get('response_items'), list):
            return f'messages[{i}].response_items 必须是数组'
        if 'image_inputs' in m:
            refs = m.get('image_inputs')
            if not isinstance(refs, list):
                return f'messages[{i}].image_inputs 必须是数组'
            for j, ref in enumerate(refs):
                if not isinstance(ref, dict):
                    return f'messages[{i}].image_inputs[{j}] 必须是对象'
                for key in ('id', 'path', 'mime_type'):
                    if not isinstance(ref.get(key), str) or not ref.get(key):
                        return f'messages[{i}].image_inputs[{j}].{key} 必须是非空字符串'
                if 'label' in ref and not isinstance(ref.get('label'), str):
                    return f'messages[{i}].image_inputs[{j}].label 必须是字符串'
                if 'size' in ref and (
                    isinstance(ref.get('size'), bool) or not isinstance(ref.get('size'), int)
                ):
                    return f'messages[{i}].image_inputs[{j}].size 必须是整数'
        if 'image_outputs' in m:
            refs = m.get('image_outputs')
            if not isinstance(refs, list):
                return f'messages[{i}].image_outputs 必须是数组'
            if r not in ('assistant', 'tool'):
                return f'messages[{i}].image_outputs 只能属于 assistant 或 tool 消息'
            for j, ref in enumerate(refs):
                if not isinstance(ref, dict):
                    return f'messages[{i}].image_outputs[{j}] 必须是对象'
                for key in ('id', 'path', 'mime_type', 'filename'):
                    if not isinstance(ref.get(key), str) or not ref.get(key):
                        return f'messages[{i}].image_outputs[{j}].{key} 必须是非空字符串'
                if 'size' in ref and (
                    isinstance(ref.get('size'), bool) or not isinstance(ref.get('size'), int)
                ):
                    return f'messages[{i}].image_outputs[{j}].size 必须是整数'

    return None
