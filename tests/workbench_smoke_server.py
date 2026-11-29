"""隔离、离线的 Workbench v2 浏览器冒烟服务；仅供单独进程运行，不是生产服务。

从项目根目录运行（由操作者授权后执行，Agent 不会自行启动）：
    python tests/workbench_smoke_server.py                 # 专属端口 15031
    python tests/workbench_smoke_server.py --port 0        # 系统分配的随机回环端口
    python tests/workbench_smoke_server.py --seconds 900 --info-file tests/artifacts/wb-smoke.json

隔离保证：
* 只绑定 127.0.0.1；端口被占用即失败，绝不查询、复用或终止其他服务；
* 对话库 / 模型库 / 设置库 / Skill 目录 / 附件目录全部位于系统临时目录，正常退出时回收；
* 模型流被离线桩替换，requests / socket 出站被拒绝；仅固定 subagent 调用可由真实引擎执行，
  所有普通工具（包括子代理工具）均在执行边界拒绝；
* 接口按 endpoint + method 白名单开放（含 Workbench v2 新接口）；文件浏览与附件登记
  只允许临时目录内的路径；
* GET /__workbench_smoke__ 返回固定服务标识与随机 nonce，浏览器脚本据此确认连接的就是本服务；
* 到期（--seconds，默认 600）后自然退出，只回收本进程创建的监听器和临时资源；没有任何
  “关闭服务”接口，也不会停止当前 Agent。
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import secrets
import socket
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from flask import g, jsonify, request
import requests
from werkzeug.serving import make_server

from message_format import model_user_messages
from model_sources import ModelSourceStore, use_model_source_store
from prompt.base_prompt import ScenarioPrompt
from reasoning_state import origin_for
from server import api, context_usage, engine
from server.app import create_app
from server.auth import AuthConfig
from server.conversations import ConversationStore
from server.pending import PendingQuestionStore
from server.registry import PromptRegistry
from server.settings import SettingsStore, use_settings_store
from tools import ListDirTool, ReadFileTool, SCHEDULE_TOOL, TODO_TOOL

SERVICE = 'nyaliv3-workbench-smoke'
DEFAULT_PORT = 15031
ROLE = 'workbench-smoke-offline'
RETIRED_ROLE = 'ohos_compile_agent'   # 与生产的退役角色同名，用于只读会话检查
CLAUDE = 'wb-smoke-claude'
GPT = 'wb-smoke-gpt'
SKILLS = {
    'wb-writer': ('把零散需求整理成条目', '离线冒烟用 Skill：整理需求。'),
    'wb-reviewer': ('审阅一段文字', '离线冒烟用 Skill：审阅。'),
}
TITLE_MAIN = '工作台冒烟 · 主会话'
TITLE_MATH = '公式与分组 · 学习'
TITLE_BLANK = '空白冒烟会话'
TITLE_OHOS = '旧编译 Agent（只读历史）'
TITLE_LONG = '长历史分页 · 冒烟'
LONG_TURNS = 14          # 每轮 4 条：user / assistant(tool_calls) / tool / assistant → 共 56 条
LONG_TOOL_TAIL = 'WB_TOOL_TAIL_'   # 只出现在 400 字符预览之后，用于证明详情确实按需加载
LONG_SHORT_TURN = 12     # 此轮工具结果很短，内联返回，不会触发详情请求
GROUP_LEARN = '学习资料'
GROUP_SPRINT = '项目冲刺'
FORMULA_REPLY = (
    '四种公式分隔符：行内 $a^2+b^2=c^2$，行内 \\(x+y\\)；\n\n'
    '$$\\int_0^1 x\\,dx=\\frac12$$\n\n'
    '\\[E=mc^2\\]\n\n'
    '转义美元 \\$5 与代码 `$code$` 保持原样。'
)
SLOW_SECONDS = 12.0
SWITCH_TEXT = 'WB_BROWSER_SWITCH_CHILD'
STOP_TEXT = 'WB_BROWSER_STOP_CHILD'
CHILD_TASKS = {
    'WB_CHILD_SWITCH_WORK': 'work',
    'WB_CHILD_STOP_READ': 'read',
    'WB_CHILD_SIBLING_READ': 'read',
}
REAL_EXECUTE_ONE = engine._execute_one_tool


def fixed_subagent_execution(seq, prompt, call, **kwargs):
    """仅放行已知的无副作用子代理编排；绝不进入普通工具 execute/resume 路径。

    仍由真实 engine 建立 ChildRun、检查点、并行兄弟和控制安全边界。
    子代理模型不发工具；未来桩误发任何普通工具或嵌套任务也在此硬拒绝。
    """
    fn = call.get('function') or {}
    args = json.loads(fn.get('arguments') or '{}')
    task = args.get('task')
    if (getattr(seq, '_subagent_id', None) or fn.get('name') != 'subagent'
            or task not in CHILD_TASKS
            or args != {'type': CHILD_TASKS[task], 'task': task}):
        raise RuntimeError('Workbench 冒烟仅允许固定的根级 subagent 调用')
    return (yield from REAL_EXECUTE_ONE(seq, prompt, call, **kwargs))


class OfflinePrompt(ScenarioPrompt):
    display_name = '工作台离线冒烟（仅固定子代理可运行）'
    self_identity = 'Workbench 离线冒烟：无网络、无真实工具；只允许固定子代理控制测试。'
    tools = [ReadFileTool(), ListDirTool(), TODO_TOOL, SCHEDULE_TOOL]
    needs_cwd = False
    enable_read_image = False
    enable_image_generation = False
    enable_document_conversion = False
    enable_browser = False
    enable_subagent = True
    enable_visualization = False
    enable_context_fold = False


def deny_outbound(*args, **kwargs):
    raise RuntimeError('Workbench 冒烟禁止出站连接')


def offline_stream(seq, *, model, cancel_event=None, **kwargs):
    """确定性模型桩：按最新用户消息的内容选择回复，并报告带缓存命中的用量。

    * 含「公式」→ 返回四种公式分隔符；
    * 含「慢速」→ 先输出一段，再等待至多 SLOW_SECONDS（可被协作取消），用于“运行态”检查；
    * 其余 → 回显服务端冻结后的模型视图要点（skill / 附件 / 正文），证明 user_meta 链路。
    """
    if model not in (CLAUDE, GPT):
        raise RuntimeError('冒烟只允许两种离线模型')
    view = model_user_messages(seq.to_list(include_tool_results=True))
    users = [m for m in view if m.get('role') == 'user' and isinstance(m.get('content'), str)]
    last = ET.fromstring(users[-1]['content']) if users else ET.Element('user')
    text = last.findtext('text', '').strip()
    yield {'type': '_response_origin', 'origin': origin_for(engine.model_config(model))}
    if getattr(seq, '_subagent_id', None):
        # 切模型后的真实引擎会在末尾临时附加 CONTINUATION_PROMPT；
        # 子任务身份来自首条原始 user，而不是续写脚手架。保持完整 MessageSeq 不改写。
        original = ET.fromstring(users[0]['content']) if users else last
        text = original.findtext('text', '').strip()
        if text not in CHILD_TASKS:
            raise RuntimeError('未知离线子任务')
        switched = text == 'WB_CHILD_SWITCH_WORK' and model == GPT
        yield {'type': 'content', 'content': f'子代理离线流开始｜{text}｜{model}；'}
        duration = 0.5 if switched else (7 if text == 'WB_CHILD_SIBLING_READ' else 24)
        deadline = time.monotonic() + duration
        tick = 0
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                return  # 真实引擎辨认 child stop / switch，不伪造 done/model_changed
            time.sleep(0.15)
            tick += 1
            if tick % 5 == 0:
                yield {'type': 'content', 'content': '离线进展；'}
        result = ('WB_SWITCHED_RESULT' if switched else
                  'WB_SIBLING_DONE' if text == 'WB_CHILD_SIBLING_READ' else 'WB_ORIGINAL_CHILD_DONE')
        yield {'type': 'content', 'content': f'\n{result}｜模型={model}'}
    elif text in (SWITCH_TEXT, STOP_TEXT):
        # 已有本轮工具结果时必须回到父模型完成，不重复创建子代理。
        latest_user = max(i for i, m in enumerate(view) if m.get('role') == 'user')
        completed = any(m.get('role') == 'tool' for m in view[latest_user + 1:])
        if completed:
            yield {'type': 'content', 'content': (
                'WB_PARENT_SWITCH_DONE' if text == SWITCH_TEXT else 'WB_PARENT_STOP_DONE')}
        else:
            tasks = ['WB_CHILD_SWITCH_WORK'] if text == SWITCH_TEXT else [
                'WB_CHILD_STOP_READ', 'WB_CHILD_SIBLING_READ']
            for index, task in enumerate(tasks):
                yield {'type': 'tool', 'id': f'wb-{task}', 'index': index,
                       'name': 'subagent', 'new': True,
                       'content': json.dumps({'type': CHILD_TASKS[task], 'task': task})}
            yield {'type': 'usage', 'usage': {'prompt_tokens': 100, 'completion_tokens': 10,
                                             'total_tokens': 110}}
            yield {'type': 'finish', 'content': 'tool_calls'}
            return
    elif '慢速' in text:
        yield {'type': 'content', 'content': '离线慢速运行已开始，等待停止或超时……'}
        deadline = time.monotonic() + SLOW_SECONDS
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                break
            time.sleep(0.1)
        yield {'type': 'content', 'content': '（慢速运行结束）'}
    elif '公式' in text:
        yield {'type': 'content', 'content': FORMULA_REPLY}
    else:
        skill_node = last.find('skill')
        skill = skill_node.get('title') if skill_node is not None else None
        files = [file.get('name', '') for file in last.findall('file')]
        yield {'type': 'content', 'content': (
            f'离线回声｜模型={model}｜skill={skill or "无"}｜附件={len(files)}'
            + (f'（{"、".join(files)}）' if files else '') + f'｜正文：{text}')}
    yield {'type': 'finish', 'content': 'stop'}
    yield {'type': 'usage', 'usage': {
        'prompt_tokens': 1000, 'completion_tokens': 60, 'total_tokens': 1060,
        'prompt_cache_hit_tokens': 700, 'prompt_cache_miss_tokens': 300,
    }}


# 按 endpoint + method 白名单开放；未列出的技能安装、权限写入、远程拉取模型等全部拒绝。
READ = frozenset({
    'api.list_roles', 'api.list_models', 'api.list_model_sources', 'api.list_skills',
    'api.get_permission_settings', 'api.get_highlight_settings', 'api.get_subagent_settings',
    'api.list_groups', 'api.list_conversations', 'api.search_conversations',
    'api.get_conversation', 'api.get_conversation_history', 'api.get_conversation_history_message',
    'api.get_conversation_state', 'api.get_run_status', 'api.active_runs',
    'api.stream_run_events', 'api.cwd_options', 'api.list_directories', 'api.list_files',
    'api.conversation_tools', 'api.conversation_context', 'api.conversation_async_tasks',
    'api.attachment_preview', 'api.title_settings', 'api.get_compaction',
    'api.get_personalization_settings',
    'smoke_identity',
})
WRITE = {
    'api.create_conversation': {'POST'}, 'api.update_conversation': {'PATCH'},
    'api.delete_conversation': {'DELETE'}, 'api.chat': {'POST'}, 'api.answer': {'POST'},
    'api.cancel_run': {'POST'}, 'api.create_group': {'POST'}, 'api.rename_group': {'PATCH'},
    'api.delete_group': {'DELETE'}, 'api.move_conversations': {'POST'},
    'api.branch_conversation': {'POST'}, 'api.set_compaction': {'POST'},
    'api.clear_compaction': {'DELETE'},
    'api.conversation_tools': {'PUT'}, 'api.conversation_attachments': {'POST'},
    'api.title_settings': {'PUT'}, 'api.trigger_schedule': {'POST'},
    'api.remove_schedule': {'DELETE'}, 'api.control_subagent': {'POST'},
    'api.update_personalization_settings': {'PATCH'},
}
PATH_ENDPOINTS = {'api.list_directories', 'api.list_files'}


def _inside(root: Path, raw: str) -> bool:
    try:
        Path(raw).resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def long_history() -> list[dict]:
    """确定性长历史：第 t 轮占绝对序号 4t..4t+3（user / assistant+tool_calls / tool / assistant）。

    最近页从第 5 个用户回合边界起页，因此首屏窗口起点非 0（56 条时为 36），
    再向前两页依次到 16、0。除 LONG_SHORT_TURN 外，工具结果超过 400 字符预览上限，
    带 detail_deferred；LONG_TOOL_TAIL 标记只在预览之外，只有按需详情请求才会读到。
    """
    messages: list[dict] = []
    for turn in range(LONG_TURNS):
        call_id = f'long-call-{turn}'
        messages.append({'role': 'user', 'content': f'长历史第 {turn:02d} 轮提问'})
        messages.append({
            'role': 'assistant', 'content': f'第 {turn:02d} 轮：先读取资料。',
            'tool_calls': [{'id': call_id, 'type': 'function', 'function': {
                'name': 'read_file', 'arguments': json.dumps({'path': f'notes-{turn:02d}.txt'})}}],
        })
        if turn == LONG_SHORT_TURN:
            body = f'SHORT_RESULT_{turn:02d}'
        else:
            body = (f'第 {turn:02d} 轮资料开头。\n' + '这是一行用于撑过预览上限的填充文字。\n' * 40
                    + f'{LONG_TOOL_TAIL}{turn:02d}')
        messages.append({'role': 'tool', 'tool_call_id': call_id, 'content': body})
        messages.append({'role': 'assistant', 'content': (
            f'第 {turn:02d} 轮回复：\n\n- 要点一：保持现状\n- 要点二：继续观察\n- 要点三：记录结论\n'
            '- 要点四：安排复盘\n- 要点五：同步团队\n\n以上为离线冒烟生成的确定性内容。')})
    return messages


def seed(app, store: ConversationStore, root: Path) -> dict[str, str]:
    """预置会话、分组、待办、上下文快照与计划任务（全部在临时库 / 进程内存里）。"""
    cwd = str(root)
    learn = store.create_group(GROUP_LEARN)['id']
    sprint = store.create_group(GROUP_SPRINT)['id']

    def conv(title, role=ROLE, model=CLAUDE, group=None):
        return store.create(role, model, 'high', True, title=title, cwd=cwd, group_id=group)['id']

    main = conv(TITLE_MAIN, group=sprint)
    store.save_messages(main, [
        {'role': 'user', 'content': '第一条问题：请介绍这个冒烟环境。'},
        {'role': 'assistant', 'content': '这是第一条离线回复。'},
        {'role': 'user', 'content': '第二条问题：继续。'},
        {'role': 'assistant', 'content': '这是第二条离线回复。'},
    ])
    math = conv(TITLE_MATH, group=learn)
    store.save_messages(math, [
        {'role': 'user', 'content': '给我几个公式'},
        {'role': 'assistant', 'content': FORMULA_REPLY},
    ])
    blank = conv(TITLE_BLANK)
    ohos = conv(TITLE_OHOS, role=RETIRED_ROLE)
    store.save_messages(ohos, [
        {'role': 'user', 'content': '旧会话：帮我编译一个库。'},
        {'role': 'assistant', 'content': '旧会话历史仍然可读，但不能继续。'},
    ])
    long = conv(TITLE_LONG)
    store.save_messages(long, long_history())
    for index, (title, status) in enumerate([
            ('整理周报', 'completed'), ('核对数据口径', 'in_progress'), ('发送给团队', 'pending')], 1):
        store.set_state(main, 'todo', str(index), {'title': title, 'status': status, 'detail': '冒烟用待办'})
    store.set_state(main, context_usage.NAMESPACE, context_usage.KEY, {
        'basis': 'utf8', 'total_bytes': 36000, 'available': True, 'updated_at': time.time(),
        'categories': [
            {'key': 'system', 'label': '系统指令', 'bytes': 12000, 'count': 1},
            {'key': 'tool_schema', 'label': '工具定义', 'bytes': 9000, 'count': 4},
            {'key': 'user', 'label': '用户消息', 'bytes': 6000, 'count': 2},
            {'key': 'assistant', 'label': '助手回复', 'bytes': 9000, 'count': 2},
        ]})
    manager = app.config['SCHEDULE_MANAGER']
    # 调度器不启动（start_runtime=False）：任务只展示、倒计时由前端本地推进，永远不会真正触发。
    soon = manager.create(main, '把本周数据汇总成周报并发给团队。' * 8, '0 0 1 1 *', True, title='每周汇总')
    manager.create(main, '提醒我检查附件目录。', '0 0 1 1 *', False, title='一次性提醒')
    manager.create(ohos, '旧会话遗留的计划任务。', '0 0 1 1 *', False, title='旧会话任务')
    with manager._lock:   # 让第一个任务在几秒后“到点”，验证本地倒计时而不是轮询
        row = manager._tasks[main][soon['id']]
        row['next_run_at'] = time.time() + 8
        row['created_at'] = time.time() - 52
    return {'main': main, 'math': math, 'blank': blank, 'ohos': ohos, 'long': long,
            'learn': learn, 'sprint': sprint}


def make_app(root: Path, port: int, nonce: str, expires_at: float):
    skills = root / 'skills'
    for name, (description, body) in SKILLS.items():
        folder = skills / name
        folder.mkdir(parents=True)
        (folder / 'SKILL.md').write_text(
            f'---\nname: {name}\ndescription: {description}\n---\n{body}\n', encoding='utf-8')
    conversations = ConversationStore(root / 'conversations.sqlite3')
    models = ModelSourceStore(root / 'models.sqlite3')
    settings = SettingsStore(root / 'settings.sqlite3')
    price = {'hit': 0.1, 'miss': 1, 'out': 2, 'write': 0}
    models.create_source({
        'name': '离线模型组', 'endpoint': 'https://offline.invalid/v1',
        'api_type': 'responses', 'api_key': '',
        'models': [
            {'id': CLAUDE, 'api_model': 'offline-claude', 'display_name': '离线 Claude',
             'context': 100000, 'price': price},
            {'id': GPT, 'api_model': 'offline-gpt', 'display_name': '离线 GPT',
             'context': 100000, 'price': price},
        ],
    })
    registry = PromptRegistry()
    registry.register(ROLE, OfflinePrompt, description='Workbench v2 离线冒烟；仅固定子代理可运行')
    origins = (f'http://127.0.0.1:{port}', f'http://localhost:{port}')
    config = AuthConfig(mode='local', origins=origins, rp_id='localhost',
                        key_file=root / 'authorized_keys.json', state_file=root / 'auth.sqlite3')
    app = create_app(registry=registry, model_allowlist=[CLAUDE, GPT], conversation_store=conversations,
                     model_source_store=models, settings_store=settings, skill_root=str(skills),
                     runtime_v1_enabled=True, start_runtime=False, bind_process_defaults=False,
                     auth_config=config)
    app.config['MAX_CONTENT_LENGTH'] = 64 * 1024 * 1024
    ids = seed(app, conversations, root)

    def cwd_options():
        return jsonify(current=str(root), desktop=str(root), desktop_exists=True, recent=[str(root)])

    app.view_functions['api.cwd_options'] = cwd_options

    def smoke_identity():
        return jsonify(service=SERVICE, nonce=nonce, port=port, pid=os.getpid(),
                       expires_at=expires_at, root=str(root), conversations=ids)

    app.add_url_rule('/__workbench_smoke__', endpoint='smoke_identity', view_func=smoke_identity)

    @app.before_request
    def restrict_scope_and_bind_stores():
        endpoint = request.endpoint or ''
        method = request.method
        permitted = ((method in ('GET', 'HEAD', 'OPTIONS') and
                      (endpoint in READ or endpoint in ('web.index', 'web.static')
                       or endpoint.startswith('auth.')))
                     or method in WRITE.get(endpoint, set()))
        if not permitted:
            return jsonify(error='接口不在 Workbench 冒烟范围内', code='smoke_scope'), 403
        if endpoint in PATH_ENDPOINTS:
            raw = request.args.get('path', '').strip()
            if not raw or not _inside(root, raw):
                return jsonify(error='冒烟环境只允许浏览临时目录内的路径', code='smoke_scope'), 403
        if endpoint == 'api.conversation_attachments' and request.is_json:
            body = request.get_json(silent=True)
            paths = body.get('paths') if isinstance(body, dict) else None
            if not isinstance(paths, list) or not all(isinstance(p, str) and _inside(root, p) for p in paths):
                return jsonify(error='冒烟环境只允许引用临时目录内的文件', code='smoke_scope'), 403
        data = request.get_json(silent=True) if method in ('POST', 'PATCH', 'PUT') else None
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
    parser = argparse.ArgumentParser(description='隔离离线 Workbench v2 浏览器冒烟')
    parser.add_argument('--port', type=int, default=DEFAULT_PORT,
                        help=f'回环端口（默认 {DEFAULT_PORT}；0 = 系统随机分配）')
    parser.add_argument('--seconds', type=int, default=600, help='存活秒数（120–1800，默认 600）')
    parser.add_argument('--info-file', type=Path, default=None,
                        help='把 {url, port, nonce, pid} 写到该 JSON 文件，退出时删除')
    args = parser.parse_args(argv)
    if not 120 <= args.seconds <= 1800:
        parser.error('--seconds 必须介于 120 和 1800')
    if not 0 <= args.port <= 65535:
        parser.error('--port 无效')
    temp_base = Path(tempfile.gettempdir()).resolve()
    if temp_base.drive.upper() == 'Y:':
        raise SystemExit('系统临时目录位于 Y:；请先配置非 Y: 的 TEMP/TMP。')
    nonce = secrets.token_hex(8)
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory(
            prefix='nyaliv3-workbench-smoke-', dir=temp_base)))
        # 先绑定端口（失败即退出；port=0 时得到真实端口），再构造 app 与允许的 Origin。
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind(('127.0.0.1', args.port))
        port = probe.getsockname()[1]
        probe.close()
        expires_at = time.time() + args.seconds
        pending = PendingQuestionStore()
        stack.enter_context(patch.object(requests.sessions.Session, 'request', deny_outbound))
        stack.enter_context(patch.object(socket, 'create_connection', deny_outbound))
        stack.enter_context(patch.object(socket.socket, 'connect', deny_outbound))
        stack.enter_context(patch.object(socket.socket, 'connect_ex', deny_outbound))
        stack.enter_context(patch.object(engine, 'pending_store', pending))
        stack.enter_context(patch.object(api, 'pending_store', pending))
        stack.enter_context(patch.object(engine, 'stream_completions', offline_stream))
        stack.enter_context(patch.object(engine, '_execute_one_tool', fixed_subagent_execution))
        # 固定并行上限，stop 检查必须真的同时运行两个 read 兄弟；switch 单测使用 work。
        stack.enter_context(patch.dict(os.environ, {'NYALIV3_PARALLEL_TOOLS': '2'}))
        stack.enter_context(patch.object(api, '_desktop', return_value=str(root)))
        app, close = make_app(root, port, nonce, expires_at)
        stack.callback(close)
        server = make_server('127.0.0.1', port, app, threaded=True)
        stack.callback(server.server_close)
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.2},
                                  name='workbench-smoke-listener', daemon=True)
        thread.start()

        def stop_owned_listener():
            server.shutdown()
            thread.join(timeout=3)

        stack.callback(stop_owned_listener)
        info = {'service': SERVICE, 'url': f'http://127.0.0.1:{port}/', 'port': port,
                'nonce': nonce, 'pid': os.getpid(), 'expires_at': expires_at, 'root': str(root)}
        if args.info_file:
            args.info_file.parent.mkdir(parents=True, exist_ok=True)
            args.info_file.write_text(json.dumps(info, ensure_ascii=False), encoding='utf-8')
            stack.callback(lambda: args.info_file.unlink(missing_ok=True))
        print(f'WORKBENCH_SMOKE_READY {json.dumps(info, ensure_ascii=False)}', flush=True)
        print(f'离线冒烟：http://127.0.0.1:{port}/ （{args.seconds} 秒后自动退出）', flush=True)
        print(f'临时资源目录：{root}', flush=True)
        print('预置：主会话/公式/空白/只读 OHOS 会话、两个分组、待办、上下文快照、3 个计划任务；'
              '无外网、无普通工具执行，仅固定离线子代理；无关闭服务接口。', flush=True)
        try:
            threading.Event().wait(args.seconds)
        except KeyboardInterrupt:
            pass
        print('结束：仅回收本脚本监听器与临时资源。', flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
