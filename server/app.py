"""nyaliv3 Agent HTTP 服务应用工厂。

导入本模块不会创建生产数据库、Flask app 或后台线程。生产入口由
``python -m server`` 显式构造默认依赖并启动后台服务；测试和嵌入式调用方
可以向 :func:`create_app` 注入隔离依赖。
"""

from __future__ import annotations

from contextlib import ExitStack

from flask import Flask

from client import normalize_effort, resolve_effort_thinking
from data_dir import set_data_dir_name
from message import MessageSeq
from model_sources import (
    ModelSourceStore,
    get_default_model_source_store,
    set_default_model_source_store,
    use_model_source_store,
)
from observability import bind, emit

from .api import bp as api_bp
from .auth import AuthConfig, install_auth
from .conversations import ConversationStore
from .engine import prepare_prompt, run_agent
from .registry import RETIRED_ROLES, PromptRegistry, default_registry
from .runtime import RunManager
from .scheduler import ScheduleManager
from .settings import (
    SettingsStore,
    set_default_settings_store,
    use_settings_store,
)
from .skills import SkillCatalog
from .web import bp as web_bp

__all__ = ['create_app']


# 这些槽位本身不创建资源。测试 fixture 可在 create_app() 前注入临时实例；
# 生产入口不设置它们，由工厂在被显式调用时创建默认 Store。
_default_store: ConversationStore | None = None
_default_model_store: ModelSourceStore | None = None
_default_settings_store: SettingsStore | None = None


def _scheduled_events(
    task: dict,
    registry: PromptRegistry,
    store: ConversationStore,
    max_rounds: int | None,
    skill_catalog: SkillCatalog,
    run=None,
    run_manager: RunManager | None = None,
):
    """计划任务的引擎事件生成器（在 Run worker 的会话锁内构造）。

    历史在锁内读取，因此与同会话的 HTTP 回合严格串行、永远基于最新消息。

    ``run`` / ``run_manager`` 同时给出时，把锁内读到的真实消息前缀回填进
    该 Run 的根回合恢复快照（``GET /run?replay=1`` 的 recovery.messages），
    并把 ``run.cancel`` 作为协作取消信号贯通给引擎。
    """
    cid = task['conversation_id']
    conv = store.get(cid)
    if conv is None:
        # 排队期间会话被删除
        emit('schedule.preparation_failed', level='WARNING', reason='conversation_missing')
        yield {'type': 'error', 'content': f'会话不存在：{cid}'}
        return
    if conv.get('read_only') or conv.get('role') in RETIRED_ROLES:
        emit('schedule.preparation_failed', level='WARNING', reason='read_only')
        yield {'type': 'error', 'content': '该角色已退役，历史会话只读，不能执行计划任务'}
        return
    instance = registry.get(conv['role'])
    if instance is None:
        emit('schedule.preparation_failed', level='WARNING', reason='role_missing')
        yield {'type': 'error', 'content': f'计划任务关联的角色不存在：{conv["role"]!r}'}
        return
    prompt = prepare_prompt(instance, conv['model'], skill_catalog=skill_catalog)
    if conv.get('cwd'):
        prompt.cwd = conv['cwd']
    seq = MessageSeq()
    seq.system(prompt.build())
    for message in conv['messages']:
        seq.append(
            message['role'], message.get('content', ''),
            reasoning=message.get('reasoning_content'),
            reasoning_summary=message.get('reasoning_summary'),
            tool_calls=message.get('tool_calls'),
            tool_call_id=message.get('tool_call_id'),
            tool_results=message.get('tool_results'),
            image_inputs=message.get('image_inputs'),
            image_outputs=message.get('image_outputs'),
            response_items=message.get('response_items'),
            response_origin=message.get('response_origin'),
            user_meta=message.get('user_meta'),
            timing=message.get('timing'),
        )
    seq.repair_unanswered_tool_calls()
    trigger_note = (
        '【用户提前触发的计划任务】'
        if task.get('triggered_early')
        else '【计划任务触发】'
    )
    from message_format import freeze_user_meta
    seq.user(trigger_note + '\n' + task['prompt'], user_meta=freeze_user_meta())
    if run is not None and run_manager is not None:
        # 恢复快照的消息前缀必须与本次实际提交给引擎的历史一致，
        # 因此在锁内读完、拼好触发消息之后才回填。
        run_manager.attach_initial_messages(run, seq.to_list(include_tool_results=True)[1:])
    effort = normalize_effort(conv.get('effort') or 'high')
    _, thinking = resolve_effort_thinking(
        conv['model'], effort, bool(conv.get('thinking', True)),
    )
    yield from run_agent(
        seq,
        prompt,
        model=conv['model'],
        effort=effort,
        thinking=thinking,
        max_rounds=max_rounds,
        role=conv['role'],
        conversation_store=store,
        conversation_id=cid,
        cwd=conv.get('cwd') or None,
        cancel_event=getattr(run, 'cancel', None),
    )


def _run_scheduled_task(
    task: dict,
    registry: PromptRegistry,
    store: ConversationStore,
    max_rounds: int | None,
    skill_catalog: SkillCatalog,
    manager: ScheduleManager,
    run_manager: RunManager,
) -> None:
    """把计划任务交给 RunManager 执行：与 HTTP 回合共用唯一执行入口。

    事件因此进入会话事件流，前端打开该会话即可实时看到 cron 的执行过程；
    调度器线程订阅同一事件流等待完成，任务状态语义与改造前一致。
    """
    cid = task['conversation_id']
    task_id = task['id']
    # 任务排队等待期间会话可能已删除；只信任实时数据库。
    if not store.contains(cid):
        manager.drop_if_exists(cid, task_id)
        return
    if not manager.mark_running(cid, task_id):
        return

    agent_run, submit_error = run_manager.submit(
        cid,
        lambda run: _scheduled_events(
            task, registry, store, max_rounds, skill_catalog,
            run=run, run_manager=run_manager,
        ),
        kind='schedule',
        # 提交时先给一份数据库前缀兜底；worker 在会话锁内读到真实历史后
        # 会用 attach_initial_messages 覆盖它，恢复快照始终有可用前缀。
        # 取不到就传 None：宁可暂时没有 recovery，也不给空前缀抹掉历史。
        initial_messages=(store.get(cid) or {}).get('messages') or None,
    )
    if agent_run is None:
        # 会话正忙（HTTP 回合或等待人工输入）：本次触发按失败记录，可手动重触发
        emit('schedule.run_rejected', level='WARNING', conversation_id=cid, task_id=task_id)
        manager.finish(cid, task_id, error=submit_error)
        return

    error = None
    pending_question_id = None
    try:
        for item in run_manager.subscribe(
            cid, agent_run.first_seq,
            include_control=True, stop_on_waiting=True, ping=False,
        ):
            itype = item.get('type')
            if itype == 'error':
                error = item.get('content') or '计划任务执行失败。'
            elif itype in ('question', 'confirm') and not item.get('auto'):
                # 带 auto 的 confirm 是权限策略（完全放行 / 自动审批）已就地
                # 给出结论的只读卡片，本轮并未挂起。误判成挂起会让任务停在
                # waiting（next_run_at=None），而 waiting 既不能重触发也不能
                # 删除——周期任务会就此永久失效。
                pending_question_id = item.get('id')
    except Exception as exc:
        emit('schedule.subscription_failed', level='ERROR', exc=exc,
             conversation_id=cid, task_id=task_id, run_id=agent_run.id, root_run_id=agent_run.root_run_id)
        error = f'{type(exc).__name__}: {exc}'
    finally:
        with bind(run_id=agent_run.id, root_run_id=agent_run.root_run_id):
            manager.finish(
                cid,
                task_id,
                error=error,
                pending_question_id=pending_question_id,
            )


def create_app(
    registry: PromptRegistry | None = None,
    model_allowlist: list[str] | None = None,
    allow_cors: bool = False,
    max_rounds: int | None = None,
    conversation_store: ConversationStore | None = None,
    model_source_store: ModelSourceStore | None = None,
    skill_root: str | None = None,
    settings_store: SettingsStore | None = None,
    schedule_manager: ScheduleManager | None = None,
    *,
    runtime_v1_enabled: bool = False,
    start_runtime: bool = False,
    bind_process_defaults: bool = False,
    auth_config: AuthConfig | dict | None = None,
) -> Flask:
    """创建 Flask 应用（前端 web 蓝图 + 后端 api 蓝图）。

    ``runtime_v1_enabled`` 是 ADR-0001 的默认关闭功能开关；Phase 0 尚不改变
    Agent 路由。``start_runtime`` 统一控制后台资源启动，目前只包含旧版内存
    scheduler，后续阶段会纳入 Runtime worker。普通测试必须保持 False。

    ``bind_process_defaults`` 仅供单一生产 app 使用，用于兼容仍从进程级 getter
    读取模型源和权限设置的旧引擎。测试/多 app 场景保持 False，避免工厂调用
    互相改写全局依赖。
    """
    # Reject invalid security configuration before creating business resources.
    selected_auth_config = AuthConfig.normalize(auth_config)
    selected_store = conversation_store or _default_store or ConversationStore()
    selected_model_store = (
        model_source_store or _default_model_store or get_default_model_source_store()
    )
    selected_settings_store = (
        settings_store or _default_settings_store or SettingsStore()
    )
    selected_skill_catalog = SkillCatalog(skill_root)
    selected_schedule_manager = schedule_manager or ScheduleManager()

    if bind_process_defaults:
        # 旧 client/engine 尚通过进程级 getter 读取依赖。仅生产单 app 显式绑定；
        # Phase 3 抽离执行器时再彻底改为实例依赖。
        set_default_model_source_store(selected_model_store)
        set_default_settings_store(selected_settings_store)
        set_data_dir_name(selected_settings_store.get_personalization()['data_dir'])

    app = Flask(__name__, static_folder=None)
    app.config['BIND_PROCESS_DEFAULTS'] = bind_process_defaults
    app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0
    app.config['PROMPT_REGISTRY'] = registry if registry is not None else default_registry(selected_settings_store)
    app.config['MODEL_ALLOWLIST'] = model_allowlist
    app.config['MAX_ROUNDS'] = max_rounds
    # Deprecated compatibility argument: permissive CORS is never enabled.
    app.config['ALLOW_CORS'] = False
    app.config['CONVERSATION_STORE'] = selected_store
    app.config['MODEL_SOURCE_STORE'] = selected_model_store
    app.config['SETTINGS_STORE'] = selected_settings_store
    from .title_generation import TitleGenerator
    selected_store.title_generator = TitleGenerator(selected_store, selected_settings_store, selected_model_store)
    app.config['SKILL_CATALOG'] = selected_skill_catalog
    app.config['SCHEDULE_MANAGER'] = selected_schedule_manager
    app.config['RUNTIME_V1_ENABLED'] = bool(runtime_v1_enabled)
    app.config['RUNTIME_STARTED'] = bool(start_runtime)

    def runtime_context():
        """后台 Run 线程的依赖上下文（与计划任务 runner 完全一致）。"""
        stack = ExitStack()
        stack.enter_context(app.app_context())
        stack.enter_context(use_model_source_store(selected_model_store))
        stack.enter_context(use_settings_store(selected_settings_store))
        return stack

    # 构造 RunManager 不会启动线程（线程池惰性创建 worker），因此对
    # 测试 app 与 start_runtime=False 的场景没有副作用。
    selected_run_manager = RunManager(context_factory=runtime_context)
    app.config['RUN_MANAGER'] = selected_run_manager

    def run_scheduled(task: dict) -> None:
        # 调度线程只负责提交与等待；真正的 Agent 执行由 RunManager worker
        # 在自己的上下文中完成。这里仍推入 app 上下文，供提交前后的
        # ScheduleManager 状态更新与 schedule 工具解析实例。
        with app.app_context(), ExitStack() as stack:
            stack.enter_context(use_model_source_store(selected_model_store))
            stack.enter_context(use_settings_store(selected_settings_store))
            _run_scheduled_task(
                task,
                app.config['PROMPT_REGISTRY'],
                app.config['CONVERSATION_STORE'],
                app.config['MAX_ROUNDS'],
                app.config['SKILL_CATALOG'],
                selected_schedule_manager,
                selected_run_manager,
            )

    selected_schedule_manager.configure(run_scheduled)
    app.register_blueprint(web_bp)
    app.register_blueprint(api_bp, url_prefix='/api')
    # Install/validate security state before starting any background resources.
    install_auth(app, selected_auth_config)
    if start_runtime:
        selected_schedule_manager.start()
    from observability.web import install
    install(app)
    return app
