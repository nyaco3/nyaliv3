"""隔离、离线的人工浏览器重试冒烟；仅供单独进程运行，不是生产服务。

从项目根目录运行：python tests/retry_smoke_server.py [--seconds 300]
只监听 127.0.0.1:15024；占用即失败。到期仅回收本进程创建的资源。
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from pathlib import Path
import socket
import sys
import tempfile
import threading
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from flask import g, jsonify, request
import requests
from werkzeug.serving import make_server

from client import ModelAPIError
from model_sources import ModelSourceStore, use_model_source_store
from prompt.base_prompt import ScenarioPrompt
from reasoning_state import origin_for
from server import api, engine
from server.app import create_app
from server.auth import AuthConfig
from server.conversations import ConversationStore
from server.pending import PendingQuestionStore
from server.registry import PromptRegistry
from server.settings import SettingsStore, use_settings_store

PORT = 15024
ROLE = 'retry-smoke-offline'
CLAUDE = 'retry-smoke-claude'
GPT = 'retry-smoke-gpt'
PRICE = {'hit': 0, 'miss': 0, 'out': 0, 'write': 0}


class OfflinePrompt(ScenarioPrompt):
    display_name = '离线重试冒烟（无工具）'
    self_identity = '离线重试冒烟环境，不访问网络、不调用工具。'
    tools = []
    needs_cwd = False
    enable_read_image = False
    enable_image_generation = False
    enable_document_conversion = False
    enable_browser = False
    enable_subagent = False
    enable_visualization = False
    enable_context_fold = False


def deny_outbound(*args, **kwargs):
    raise RuntimeError('离线冒烟禁止出站连接')


def deny_tool_execution(*args, **kwargs):
    # Fail closed even if some future engine change tries to dispatch a tool.
    raise RuntimeError('离线冒烟禁止执行任何工具')
    yield  # pragma: no cover — retain the generator protocol


def offline_stream(seq, *, model, **kwargs):
    """首次发出完整推理项和部分正文后 400；人工恢复时产生确定性续写。"""
    messages = seq.to_list(include_tool_results=True)
    users = [m.get('content', '') for m in messages if m.get('role') == 'user']
    scaffold = any(isinstance(s, str) and s.startswith(engine.CONTINUATION_PROMPT)
                   for s in users)
    real_users = [s for s in users if isinstance(s, str)
                  and not s.startswith(engine.CONTINUATION_PROMPT)]
    again = bool(real_users and '再次' in real_users[-1])
    origin = origin_for(engine.model_config(model))
    yield {'type': '_response_origin', 'origin': origin}
    if not again and scaffold:
        yield {'type': 'content', 'content': '离线续写成功，原有部分正文已保留。'}
        yield {'type': 'finish', 'content': 'stop'}
        yield {'type': 'usage', 'usage': {'prompt_tokens': 10, 'completion_tokens': 8,
                                           'total_tokens': 18}}
        return
    yield {'type': '_reasoning_item', 'item': {'type': 'reasoning', 'id': 'rs_offline',
                                               'encrypted_content': 'offline-smoke-only'}}
    yield {'type': 'content', 'content': '离线模拟：这是一段已输出的部分正文。'}
    raise ModelAPIError('offline smoke: simulated HTTP 400', status=400,
                        detail='offline smoke: simulated HTTP 400', protocol='responses')


# 按 endpoint + method 白名单开放；未列出的文件、技能安装、权限写入等全部拒绝。
READ = frozenset({
    'api.list_roles', 'api.list_models', 'api.list_model_sources', 'api.list_skills',
    'api.get_permission_settings', 'api.get_highlight_settings', 'api.get_subagent_settings',
    'api.list_groups', 'api.list_conversations', 'api.search_conversations',
    'api.get_conversation', 'api.get_conversation_state', 'api.get_run_status',
    'api.stream_run_events', 'api.cwd_options', 'api.get_personalization_settings',
    'api.get_conversation_history', 'api.active_runs',
})
WRITE = {
    'api.create_conversation': {'POST'}, 'api.update_conversation': {'PATCH'},
    'api.delete_conversation': {'DELETE'}, 'api.chat': {'POST'}, 'api.answer': {'POST'},
    'api.cancel_run': {'POST'}, 'api.create_model_source': {'POST'},
    'api.add_source_models': {'POST'}, 'api.update_model_source': {'PATCH'},
    'api.delete_model_source': {'DELETE'}, 'api.create_model': {'POST'},
    'api.update_model': {'PATCH'}, 'api.delete_model': {'DELETE'},
}


def make_app(root: Path, pending: PendingQuestionStore):
    skills = root / 'skills'
    skills.mkdir()
    conversations = ConversationStore(root / 'conversations.sqlite3')
    models = ModelSourceStore(root / 'models.sqlite3')
    settings = SettingsStore(root / 'settings.sqlite3')
    models.create_source({
        'name': '离线模型组', 'endpoint': 'https://offline.invalid/v1',
        'api_type': 'responses', 'api_key': '',
        'models': [
            {'id': CLAUDE, 'api_model': 'offline-claude', 'display_name': '离线 Claude',
             'context': 4096, 'price': PRICE},
            {'id': GPT, 'api_model': 'offline-gpt', 'display_name': '离线 GPT',
             'context': 4096, 'price': PRICE},
        ],
    })
    conversations.create(ROLE, CLAUDE, 'high', True, title='重试挂起冒烟', cwd=str(root))
    registry = PromptRegistry()
    registry.register(ROLE, OfflinePrompt, description='离线 HTTP 400 与人工恢复；无工具')
    config = AuthConfig(mode='local', origins=(f'http://127.0.0.1:{PORT}',
                                               f'http://localhost:{PORT}'),
                        rp_id='localhost', key_file=root / 'authorized_keys.json',
                        state_file=root / 'auth.sqlite3')
    app = create_app(registry=registry, model_allowlist=None, conversation_store=conversations,
                     model_source_store=models, settings_store=settings, skill_root=str(skills),
                     runtime_v1_enabled=True, start_runtime=False, bind_process_defaults=False,
                     auth_config=config)
    app.config['MAX_CONTENT_LENGTH'] = 1024 * 1024

    def cwd_options():
        return jsonify(current=str(root), desktop=str(root), desktop_exists=True, recent=[str(root)])

    app.view_functions['api.cwd_options'] = cwd_options

    @app.before_request
    def restrict_scope_and_bind_stores():
        endpoint = request.endpoint or ''
        method = request.method
        permitted = ((method in ('GET', 'HEAD', 'OPTIONS') and
                      (endpoint in READ or endpoint in ('web.index', 'web.static')
                       or endpoint.startswith('auth.')))
                     or method in WRITE.get(endpoint, set()))
        if not permitted:
            return jsonify(error='接口不在离线重试冒烟范围内', code='smoke_scope'), 403
        data = request.get_json(silent=True) if method in ('POST', 'PATCH') else None
        if isinstance(data, dict) and data.get('cwd') and data['cwd'] != str(root):
            return jsonify(error='只允许临时工作目录', code='smoke_scope'), 400
        stack = ExitStack()
        g.smoke_stores = stack
        stack.enter_context(use_model_source_store(models))
        stack.enter_context(use_settings_store(settings))
        return None

    @app.teardown_request
    def release_request_stores(_error):
        stack = g.pop('smoke_stores', None)
        if stack is not None:
            stack.close()

    def close():
        app.config['RUN_MANAGER'].shutdown(wait=True)
        conversations._engine.dispose()
        settings._engine.dispose()
        import gc
        gc.collect()

    return app, close


def main(argv=None):
    parser = argparse.ArgumentParser(description='隔离离线浏览器重试冒烟')
    parser.add_argument('--seconds', type=int, default=300, help='存活秒数（300–600，默认 300）')
    args = parser.parse_args(argv)
    if not 300 <= args.seconds <= 600:
        parser.error('--seconds 必须介于 300 和 600')
    temp_base = Path(tempfile.gettempdir()).resolve()
    if temp_base.drive.upper() == 'Y:':
        raise SystemExit('系统临时目录位于 Y:；请先配置非 Y: 的 TEMP/TMP。')
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory(
            prefix='nyaliv3-retry-smoke-', dir=temp_base)))
        pending = PendingQuestionStore()
        stack.enter_context(patch.object(requests.sessions.Session, 'request', deny_outbound))
        stack.enter_context(patch.object(socket, 'create_connection', deny_outbound))
        stack.enter_context(patch.object(socket.socket, 'connect', deny_outbound))
        stack.enter_context(patch.object(socket.socket, 'connect_ex', deny_outbound))
        stack.enter_context(patch.object(engine, 'pending_store', pending))
        stack.enter_context(patch.object(api, 'pending_store', pending))
        stack.enter_context(patch.object(engine, 'stream_completions', offline_stream))
        stack.enter_context(patch.object(engine, '_execute_calls', deny_tool_execution))
        stack.enter_context(patch.object(api, '_desktop', return_value=str(root)))
        app, close = make_app(root, pending)
        stack.callback(close)
        # make_server 绑定失败直接退出；不查询、终止或复用其他服务。
        server = make_server('127.0.0.1', PORT, app, threaded=True)
        stack.callback(server.server_close)
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.2},
                                  name='retry-smoke-listener', daemon=True)
        thread.start()

        def stop_owned_listener():
            server.shutdown()
            thread.join(timeout=3)

        stack.callback(stop_owned_listener)
        print(f'离线冒烟：http://127.0.0.1:{PORT} （{args.seconds} 秒后自动退出）', flush=True)
        print(f'临时资源目录：{root}', flush=True)
        print('预置会话：重试挂起冒烟；无外网、无工具、无关闭服务接口。', flush=True)
        try:
            threading.Event().wait(args.seconds)
        except KeyboardInterrupt:
            pass
        print('结束：仅回收本脚本监听器与临时资源。', flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
