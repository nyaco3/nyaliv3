"""Disposable, offline browser smoke servers; never imports a running app.

From the repository root (operator runs this, not the Agent):
    python tests/auth_smoke_server.py
    python tests/auth_smoke_server.py --local-port 16022 --auth-port 16023

Two independently injected apps bind ONLY 127.0.0.1. They expire after 15 minutes.
All databases, skills and public-key/state files live in an OS temporary directory
and are removed on normal exit. No scheduler, real model, dangerous tool, outbound
network access or shutdown HTTP route is provided. This is not a production server.

The authenticated app intentionally starts WITHOUT a trusted key. Generate a
candidate in its browser UI, export the proved public package, then approve with
the exact --file and --state paths printed by this program. No private key should
be uploaded, copied to this program or placed in the authorized-key file.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from pathlib import Path
import socket
import sys
import tempfile
import threading
from types import SimpleNamespace
from unittest.mock import patch

# Support direct execution as tests/auth_smoke_server.py as well as module import.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from flask import current_app, jsonify, request
import requests
from werkzeug.serving import make_server

import client as model_client
from model_sources import ModelSourceStore, use_model_source_store
from prompt.base_prompt import ScenarioPrompt
from server import api
from server.app import create_app
from server.auth import AuthConfig
from server.conversations import ConversationStore
from server.pending import PendingQuestionStore
from server.registry import PromptRegistry
from server.runtime import RunManager
from server.settings import SettingsStore, use_settings_store

LIFETIME_SECONDS = 15 * 60
MODEL = "auth-smoke-offline"
ROLE = "auth-smoke-offline"


class OfflinePrompt(ScenarioPrompt):
    display_name = "认证冒烟 · 离线回声（无工具）"
    tools = []
    self_identity = "离线认证演示；仅回显文字，不调用任何模型和工具。"
    needs_cwd = True
    enable_read_image = False
    enable_image_generation = False
    enable_document_conversion = False
    enable_browser = False
    enable_subagent = False
    enable_visualization = False
    enable_context_fold = False


class AppPendingProxy:
    """Resolve only explicitly injected pending stores; never touch the default."""

    # api._with_run_status inspects the store's lock/items directly.
    @property
    def _lock(self):
        return current_app.config["SMOKE_PENDING"]._lock

    @property
    def _items(self):
        return current_app.config["SMOKE_PENDING"]._items

    @staticmethod
    def get(qid):
        return current_app.config["SMOKE_PENDING"].get(qid)

    @staticmethod
    def pop(qid):
        return current_app.config["SMOKE_PENDING"].pop(qid)

    @staticmethod
    def contains(qid):
        return current_app.config["SMOKE_PENDING"].contains(qid)


def deny_outbound(*args, **kwargs):
    raise RuntimeError("离线认证冒烟服务禁止所有出站网络与真实模型请求")


def fake_run_agent(seq, prompt, *, conversation_store=None, conversation_id=None,
                   cancel_event=None, **kwargs):
    """Deterministic and bounded: no actual Agent loop, tools or model transport."""
    if conversation_store is not current_app.config["CONVERSATION_STORE"]:
        raise RuntimeError("Smoke engine requires the app's injected temporary store")
    messages = [m for m in seq.to_list(include_tool_results=True) if m.get("role") != "system"]
    latest = next((m.get("content", "") for m in reversed(messages) if m.get("role") == "user"), "")
    if not isinstance(latest, str):
        latest = "（非文本输入）"
    content = "离线冒烟回声（未调用模型、未执行工具）：" + latest[:256]
    for offset in range(0, len(content), 32):
        if cancel_event is not None and cancel_event.is_set():
            return
        yield {"type": "content", "content": content[offset:offset + 32]}
        if cancel_event is not None:
            if cancel_event.wait(0.03):
                return
    if conversation_id and conversation_store.contains(conversation_id):
        conversation_store.save_messages(conversation_id, messages + [{"role": "assistant", "content": content}])
    yield {"type": "finish", "content": "stop"}


def fake_resume_agent(question_id, answer, registry, *, cancel_event=None, **kwargs):
    # This stub never creates a question. Even arbitrary /answer requests stay
    # offline and consult ONLY this app's explicitly injected pending store.
    row = current_app.config["SMOKE_PENDING"].pop(question_id)
    if row is None:
        yield {"type": "error", "content": "离线冒烟环境没有此挂起问题；未调用真实引擎。"}
        return
    if cancel_event is None or not cancel_event.is_set():
        yield {"type": "content", "content": "离线回答：" + answer[:256]}
        yield {"type": "finish", "content": "stop"}


_READ_ONLY_ENDPOINTS = frozenset({
    "api.list_roles", "api.list_models", "api.list_model_sources", "api.list_skills",
    "api.get_permission_settings", "api.get_highlight_settings", "api.get_subagent_settings",
    "api.list_groups", "api.list_conversations", "api.search_conversations", "api.get_conversation",
    "api.get_conversation_state", "api.get_run_status", "api.stream_run_events", "api.cwd_options",
})
_TEMP_WRITE_ENDPOINTS = frozenset({
    "api.create_conversation", "api.update_conversation", "api.delete_conversation",
    "api.move_conversations", "api.branch_conversation", "api.create_group", "api.rename_group",
    "api.delete_group", "api.chat", "api.answer", "api.cancel_run",
})


def make_smoke_app(root: Path, mode: str, port: int):
    """Construct isolated resources, never process defaults or production paths."""
    if root.drive.upper() == "Y:":
        raise ValueError("Smoke resources must not be written to Y:")
    root.mkdir(parents=True, exist_ok=False)
    skills = root / "skills"
    skills.mkdir()
    conversations = ConversationStore(root / "conversations.sqlite3")
    models = ModelSourceStore(root / "models.sqlite3")
    settings = SettingsStore(root / "settings.sqlite3")
    models.create({"id": MODEL, "api_model": "offline-echo", "display_name": "离线回声 · 不联网",
                   "endpoint": "https://offline.invalid/v1", "api_type": "completion",
                   "api_key": "", "context": 4096, "supports_vision": False})
    registry = PromptRegistry()
    registry.register(ROLE, OfflinePrompt, description="仅验证认证、临时会话和流式展示；无工具、无外网")
    config = AuthConfig(mode=mode,
                        origins=(f"http://127.0.0.1:{port}", f"http://localhost:{port}"),
                        rp_id="localhost", key_file=root / "authorized_keys.json",
                        state_file=root / "auth.sqlite3")
    app = create_app(registry=registry, model_allowlist=[MODEL],
                     conversation_store=conversations, model_source_store=models,
                     settings_store=settings, skill_root=str(skills),
                     runtime_v1_enabled=True, start_runtime=False,
                     bind_process_defaults=False, auth_config=config)
    app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024
    pending = PendingQuestionStore()
    app.config["SMOKE_PENDING"] = pending

    def context():
        stack = ExitStack()
        stack.enter_context(app.app_context())
        stack.enter_context(use_model_source_store(models))
        stack.enter_context(use_settings_store(settings))
        return stack

    app.config["RUN_MANAGER"].shutdown(wait=True)  # This unused manager owns no workers.
    manager = RunManager(max_workers=2, context_factory=context,
                         pending_probe=pending.contains, pending_drop=pending.pop)
    app.config["RUN_MANAGER"] = manager

    def pinned_cwd_options():
        return jsonify(current=str(root), desktop=str(root), desktop_exists=True, recent=[str(root)])

    app.view_functions["api.cwd_options"] = pinned_cwd_options

    @app.before_request
    def smoke_scope():
        # Installed AFTER auth_boundary: this sandbox does not bypass authentication.
        endpoint = request.endpoint or ""
        if endpoint.startswith("auth.") or endpoint in ("web.index", "web.static"):
            return None
        if request.method in ("GET", "HEAD", "OPTIONS") and endpoint in _READ_ONLY_ENDPOINTS:
            return None
        if endpoint in _TEMP_WRITE_ENDPOINTS:
            data = request.get_json(silent=True)
            if isinstance(data, dict) and data.get("cwd"):
                if data["cwd"] != str(root):
                    return jsonify(error="冒烟环境只允许打印出的临时工作目录", code="smoke_scope"), 400
            return None
        # No host filesystem browsing/media reads, skill installation, model-source
        # fetch/configuration, scheduler triggers or permission-policy writes.
        return jsonify(error="此接口不在离线认证冒烟范围内", code="smoke_scope"), 403

    def close():
        # Only resources created in THIS function; never a running service handle.
        manager.shutdown(wait=True)
        conversations._engine.dispose()
        settings._engine.dispose()
        # Legacy model-store SQLite handles may participate in reference cycles.
        # Release them before TemporaryDirectory cleanup on Windows.
        import gc
        gc.collect()

    return SimpleNamespace(app=app, root=root, auth_config=config, close=close)


def parse_options(argv=None):
    parser = argparse.ArgumentParser(description="15 分钟双应用离线认证冒烟（仅 127.0.0.1）")
    parser.add_argument("--local-port", type=int, default=15022)
    parser.add_argument("--auth-port", type=int, default=15023)
    options = parser.parse_args(argv)
    if not all(1 <= port <= 65535 for port in (options.local_port, options.auth_port)):
        parser.error("端口必须为 1..65535")
    if options.local_port == options.auth_port:
        parser.error("两个独立应用必须使用不同端口")
    return options


def _stop_owned_server(server, thread):
    # No PID lookup, subprocess command, production service reference or kill.
    server.shutdown()
    thread.join(timeout=3.0)


def main(argv=None):
    options = parse_options(argv)
    temp_base = Path(tempfile.gettempdir()).resolve()
    if temp_base.drive.upper() == "Y:":
        raise SystemExit("系统临时目录位于 Y:，已拒绝创建；请在启动前配置非 Y: 的 TEMP/TMP。")
    with ExitStack() as stack:
        folder = stack.enter_context(tempfile.TemporaryDirectory(prefix="nyaliv3-auth-smoke-", dir=temp_base))
        root = Path(folder)
        # These patches are scoped to this separately launched script. Listening
        # sockets/accept remain available; every Python outbound connect is denied.
        stack.enter_context(patch.object(requests.sessions.Session, "request", deny_outbound))
        stack.enter_context(patch.object(socket, "create_connection", deny_outbound))
        stack.enter_context(patch.object(socket.socket, "connect", deny_outbound))
        stack.enter_context(patch.object(socket.socket, "connect_ex", deny_outbound))
        stack.enter_context(patch.object(model_client, "stream_completions", deny_outbound))
        stack.enter_context(patch.object(api, "run_agent", fake_run_agent))
        stack.enter_context(patch.object(api, "resume_agent", fake_resume_agent))
        stack.enter_context(patch.object(api, "pending_store", AppPendingProxy()))
        apps = []
        for mode, port in (("local", options.local_port), ("authenticated", options.auth_port)):
            env = make_smoke_app(root / mode, mode, port)
            stack.callback(env.close)
            apps.append((env, port))
        # If a port is occupied, make_server fails; never stop/reuse its owner.
        for env, port in apps:
            server = make_server("127.0.0.1", port, env.app, threaded=True)
            stack.callback(server.server_close)
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2},
                                      name=f"auth-smoke-{port}", daemon=True)
            thread.start()
            stack.callback(_stop_owned_server, server, thread)

        auth = apps[1][0]
        print("\n离线认证冒烟已启动；15 分钟自动退出；Ctrl+C 可提前结束本脚本。", flush=True)
        print("没有启动 scheduler，没有真实模型或工具，也不会访问已有服务/数据库。", flush=True)
        print(f"local（免认证）：http://127.0.0.1:{options.local_port}", flush=True)
        print(f"authenticated：http://localhost:{options.auth_port} （回环也必须登录）", flush=True)
        print(f"临时资源根目录：{root}", flush=True)
        for env, _ in apps:
            print(f"  {env.auth_config.mode} 工作目录：{env.root}", flush=True)
            print(f"  公钥文件：{env.auth_config.key_file}", flush=True)
            print(f"  认证状态：{env.auth_config.state_file}", flush=True)
        print("\nauthenticated 初始无首钥：浏览器生成候选并导出已证明的公开 package。", flush=True)
        print("在另一个终端从项目根目录执行以下模板（由操作者手动执行）：", flush=True)
        print(f'python -m server.auth_keys --file "{auth.auth_config.key_file}" '
              f'--state "{auth.auth_config.state_file}" add --package "PATH_TO_DOWNLOADED_PACKAGE.json"', flush=True)
        print("请核对候选指纹；包必须来自本实例且未过期；服务器不接收私钥。", flush=True)
        print("授信后在同一站点登录；localhost 与 127.0.0.1 是不同浏览器身份来源。", flush=True)
        print("退出后临时状态和临时受信名单会删除；不修改项目真实配置。\n", flush=True)
        try:
            threading.Event().wait(LIFETIME_SECONDS)
        except KeyboardInterrupt:
            pass
        print("离线冒烟结束，仅回收本脚本创建的两个测试监听器和临时资源。", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
