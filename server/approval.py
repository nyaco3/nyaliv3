"""权限审批模型服务：用一个用户指定的模型裁决工具授权请求。

仅在全局权限模式为 `auto`（自动批准）时被 `server/engine.py` 调用。
输入是一次**权限授权类工具调用**（`confirm_interactive=True`，如 shell_exec /
delete_file / http_request）的完整上下文，输出是**结构化裁决**：

    {"decision": "allow" | "deny", "reason": "<不超过一两句的中文理由>"}

实现方式：Chat Completions 用 `response_format` JSON Schema（strict），
Responses 用 `text.format` JSON Schema（strict），两种协议都支持。
上游若不支持 json_schema（返回 4xx），自动降一档为 `json_object` 重试一次；
仍失败则抛 `ApprovalError`，由引擎**降级为人工确认**（绝不静默放行）。
裁决为 deny 时引擎同样**转人工确认**（附审批模型的拒绝理由），不直接拒绝。

设计约束：
- 单次请求超时 `REQUEST_TIMEOUT` 秒、不重试（除上述格式降级），避免把
  NDJSON 对话流长时间卡住；
- 不发送完整对话历史，只发送「最近一条用户消息 + 本次工具调用参数」，
  既控成本又限制敏感上下文外泄面。
"""

from __future__ import annotations

import json
import re
from functools import wraps
from typing import Any

import requests

from client import api_model_for, endpoint_for, model_config, responses_endpoint_for
from model_proxy import proxy_errors, proxy_kwargs
from observability import bind, emit, network_call

# 单次审批请求超时（秒）：审批发生在对话流中途，必须快速给出结论
REQUEST_TIMEOUT = 20.0

# 送审内容的截断上限（字符），防止超长参数（如大段脚本）打爆小模型上下文
_ARGS_MAX_CHARS = 4000
_USER_MSG_MAX_CHARS = 600
# 模型返回理由的保存上限
_REASON_MAX_CHARS = 300

SYSTEM_PROMPT = """你是一个 Agent 工具权限审批员。用户已授权你代替他本人，对 AI Agent 发起的**高权限工具调用**逐条做出「批准 / 拒绝」的裁决。

### 你要保护的东西
- 用户本机的文件与数据（尤其是不可逆的删除、覆盖、格式化）
- 用户的系统稳定性（关键进程、系统目录、启动项、驱动）
- 用户的账号与凭据（API Key、密码、Token、私钥不得外泄到第三方地址）
- 用户的资金与对外副作用（对外部服务的写操作、下单、发消息、推送代码）

### 裁决原则
1. **以用户最近的诉求为准**：如果这次工具调用明显是在完成用户刚刚提出的任务，且手段与目标相称，应当批准。
2. **不可逆 + 未被要求 = 拒绝**：用户没提，Agent 却要删除 / 覆盖 / 强制终止 / 清空，一律拒绝。
3. **越权扩大范围 = 拒绝**：用户只让处理某个目录，却对上级目录、系统盘、用户主目录整体操作，拒绝。
4. **凭据外泄 = 拒绝**：把本机密钥、配置文件内容发送到与任务无关的外部地址，拒绝。
5. **只读、查询、构建、测试、语法检查等低风险操作**：默认批准。
6. **信息不足以判断风险时，倾向拒绝**，并在理由中说明缺什么信息——被拒绝后 Agent 可以改用更安全的方式重试。

### 输出要求
严格输出 JSON，且只有两个字段：
- `decision`：只能是 "allow" 或 "deny"
- `reason`：一句话中文理由（不超过 60 字），说明批准或拒绝的关键依据

示例：{"decision": "deny", "reason": "用户只要求清理临时目录，该命令却递归删除整个用户主目录，风险不可逆"}"""


# strict JSON Schema：兼容 OpenAI / DeepSeek / 智谱等 Chat Completions 实现
DECISION_SCHEMA: dict[str, Any] = {
    'name': 'permission_decision',
    'strict': True,
    'schema': {
        'type': 'object',
        'additionalProperties': False,
        'required': ['decision', 'reason'],
        'properties': {
            'decision': {
                'type': 'string',
                'enum': ['allow', 'deny'],
                'description': '批准放行填 allow，拒绝执行填 deny',
            },
            'reason': {
                'type': 'string',
                'description': '一句话中文理由，不超过 60 字',
            },
        },
    },
}


class ApprovalError(RuntimeError):
    """审批模型不可用 / 返回无法解析（引擎据此降级为人工确认）。"""


def _truncate(text: str, limit: int) -> str:
    text = (text or '').strip()
    if len(text) <= limit:
        return text
    return text[:limit] + f'\n…（已截断，原长度 {len(text)} 字符）'


def _build_user_prompt(
    *,
    tool_name: str,
    display_name: str,
    question: str,
    arguments: dict[str, Any] | None,
    danger: bool,
    danger_reason: str,
    cwd: str | None,
    recent_user_message: str,
) -> str:
    """把一次工具授权请求压成审批模型可读的纯文本工单。"""
    try:
        args_text = json.dumps(arguments or {}, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        args_text = str(arguments)
    lines = [
        '请裁决以下工具授权请求。',
        '',
        '## 用户最近的诉求',
        _truncate(recent_user_message, _USER_MSG_MAX_CHARS) or '（本轮没有可参考的用户消息）',
        '',
        '## 待授权的工具调用',
        f'- 工具注册名：{tool_name}',
        f'- 工具展示名：{display_name}',
        f'- Agent 给出的说明：{_truncate(question, 800) or "（未提供）"}',
        f'- 会话工作目录：{cwd or "（未设置，使用服务进程当前目录）"}',
    ]
    if danger:
        lines.append(f'- ⚠ 系统黑名单命中：{danger_reason or "该操作被标记为高危"}')
    lines += [
        '',
        '## 完整调用参数（JSON）',
        '```json',
        _truncate(args_text, _ARGS_MAX_CHARS),
        '```',
        '',
        '现在，输出你的 JSON 裁决。',
    ]
    return '\n'.join(lines)


def _parse_decision(content: str) -> dict[str, str]:
    """解析模型输出为 {'decision', 'reason'}；无法解析时抛 ApprovalError。"""
    text = (content or '').strip()
    if not text:
        raise ApprovalError('审批模型返回了空内容')
    # 兼容被 ```json 围栏包裹或前后带解释文字的输出
    fenced = re.search(r'```(?:json)?\s*(.+?)\s*```', text, re.S)
    if fenced:
        text = fenced.group(1).strip()
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        brace = re.search(r'\{.*\}', text, re.S)
        if not brace:
            raise ApprovalError(f'审批模型输出不是 JSON：{text[:120]}')
        try:
            data = json.loads(brace.group(0))
        except (TypeError, ValueError):
            raise ApprovalError(f'审批模型输出无法解析为 JSON：{text[:120]}')
    if not isinstance(data, dict):
        raise ApprovalError('审批模型输出不是 JSON 对象')
    decision = str(data.get('decision', '')).strip().lower()
    if decision not in ('allow', 'deny'):
        raise ApprovalError(f'审批模型给出了未知裁决：{decision!r}')
    reason = str(data.get('reason', '') or '').strip()
    return {'decision': decision, 'reason': _truncate(reason, _REASON_MAX_CHARS)}


def _responses_text(body: dict) -> str:
    """从非流式 Responses 响应取出 assistant 文本（output_text 项拼接）。"""
    if isinstance(body.get('output_text'), str) and body['output_text'].strip():
        return body['output_text']
    parts: list[str] = []
    for item in body.get('output') or []:
        if not isinstance(item, dict) or item.get('type') != 'message':
            continue
        for block in item.get('content') or []:
            if isinstance(block, dict) and block.get('type') == 'output_text':
                parts.append(str(block.get('text') or ''))
    if not parts:
        raise KeyError('output')
    return ''.join(parts)


def _post(url: str, headers: dict[str, str], payload: dict[str, Any], *, cfg: dict) -> requests.Response:
    with proxy_errors(cfg):
        return network_call('approval.review', requests.post,
            url,
            data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
            headers=headers,
            timeout=REQUEST_TIMEOUT,
            **proxy_kwargs(cfg),
        )


def _observe_review(review):
    @wraps(review)
    def observed(*args, **kwargs):
        with bind(kind='approval'):
            try:
                result = review(*args, **kwargs)
            except Exception as exc:
                emit('approval.fallback', level='WARNING', reason='review_failed', exc=exc)
                raise
            # 仅记录 _parse_decision 校验过的枚举；理由、工单和工具参数不进日志。
            if result['decision'] == 'deny':
                emit('approval.fallback', reason='denied')
            else:
                emit('approval.review.completed', status='allow')
            return result
    return observed


@_observe_review
def review_permission(
    model: str,
    *,
    tool_name: str,
    display_name: str = '',
    question: str = '',
    arguments: dict[str, Any] | None = None,
    danger: bool = False,
    danger_reason: str = '',
    cwd: str | None = None,
    recent_user_message: str = '',
) -> dict[str, str]:
    """请审批模型裁决一次工具授权请求。

    Returns:
        {'decision': 'allow' | 'deny', 'reason': str}

    Raises:
        ApprovalError: 模型未配置 / 类型不支持 / 网络失败 / 输出无法解析。
            引擎捕获后**降级为人工确认**，不会静默放行。
    """
    if not model:
        raise ApprovalError('未配置权限审批模型')
    try:
        cfg = model_config(model)
    except Exception as exc:
        raise ApprovalError(f'审批模型不可用：{exc}') from exc
    api_type = cfg.get('api_type')
    if api_type not in ('completion', 'responses'):
        raise ApprovalError(f'审批模型 {model} 的协议 {api_type!r} 不受支持')
    responses = api_type == 'responses'

    from client import chatgpt_auxiliary, is_chatgpt
    messages = [
        {'role': 'system', 'content': SYSTEM_PROMPT},
        {'role': 'user', 'content': _build_user_prompt(
            tool_name=tool_name,
            display_name=display_name or tool_name,
            question=question,
            arguments=arguments,
            danger=danger,
            danger_reason=danger_reason,
            cwd=cwd,
            recent_user_message=recent_user_message,
        )},
    ]
    if is_chatgpt(cfg):
        try:
            body = chatgpt_auxiliary(cfg, messages, {'type': 'json_schema', **DECISION_SCHEMA})
            return _parse_decision(_responses_text(body))
        except Exception as exc:
            raise ApprovalError('ChatGPT 审批未完成，请人工确认') from exc
    if responses:
        url, headers = responses_endpoint_for(model, cfg=cfg)
        headers = {**headers, 'Accept': 'application/json'}
        base: dict[str, Any] = {
            'model': api_model_for(model, cfg=cfg),
            'input': messages,
            'stream': False,
            'store': False,
        }
        # Responses 的结构化输出走 text.format；不下发 temperature（推理模型会拒绝）。
        attempts = [
            {**base, 'text': {'format': {
                'type': 'json_schema',
                'name': DECISION_SCHEMA['name'],
                'strict': True,
                'schema': DECISION_SCHEMA['schema'],
            }}},
            {**base, 'text': {'format': {'type': 'json_object'}}},
        ]
    else:
        url, headers = endpoint_for(model, cfg=cfg)
        base = {
            'model': api_model_for(model, cfg=cfg),
            'messages': messages,
            'stream': False,
            'temperature': 0,
        }
        # 先按 strict JSON Schema 请求；上游不认该字段时降一档为 json_object。
        attempts = [
            {**base, 'response_format': {'type': 'json_schema', 'json_schema': DECISION_SCHEMA}},
            {**base, 'response_format': {'type': 'json_object'}},
        ]
    last_error = ''
    for attempt, payload in enumerate(attempts):
        if attempt:
            emit('approval.format.fallback', reason='schema_rejected', status='json_object')
        try:
            resp = _post(url, headers, payload, cfg=cfg)
        except requests.RequestException as exc:
            raise ApprovalError(f'审批模型请求失败：{type(exc).__name__}: {exc}') from exc
        if resp.status_code == 200:
            try:
                body = resp.json()
                content = (
                    _responses_text(body) if responses
                    else body['choices'][0]['message']['content']
                )
            except (ValueError, KeyError, IndexError, TypeError) as exc:
                raise ApprovalError(f'审批模型响应格式异常：{exc}') from exc
            return _parse_decision(content if isinstance(content, str) else str(content))
        if resp.status_code == 407 and proxy_kwargs(cfg):
            raise ApprovalError('审批模型调用失败（HTTP 407：代理认证失败）')
        last_error = f'HTTP {resp.status_code}: {resp.text[:200]}'
        if resp.status_code not in (400, 404, 415, 422):
            # 非「格式不支持」类错误（如 401/429/5xx）重试也无意义
            break
    raise ApprovalError(f'审批模型调用失败（{last_error}）')
