from abc import ABC, abstractmethod
from typing import Any
from colorama import Fore as cf


def noop_consumer(msg: str, ok: bool = True) -> None:
    """默认 result_consumer：什么都不做（静默）。

    CLI（cli_test.py）与 Web（server/engine.py）各自注入消费者：
    - CLI：按 ok 用 GREEN / RED 打印
    - Web：收集成 `tool_result` 流段交给前端展示
    """


class Tool(ABC):
    """工具基类。

    子类必须实现 name / description / parameters，
    可选实现 execute() 作为本地执行入口。
    """

    # 是否为交互式工具（需要在终端等外部环境等待用户输入）。
    # Web 服务（如 server 包）会自动过滤掉这类工具，避免请求阻塞。
    interactive: bool = False

    # 是否为 Web 挂起式交互工具（需要向前端提问并等待用户回答）。
    # Web 服务遇到这类工具时不会同步执行 execute()，而是产出 `question` 流段
    # 并挂起对话，待用户通过 POST /api/answer 回答后恢复。
    # 普通工具保持 False。
    web_interactive: bool = False

    # 是否为「允许 / 拒绝」确认类工具（如命令执行确认 shell_exec 的 Web 版）。
    # 需同时设置 web_interactive=True；引擎会为其产出 `confirm` 流段，
    # 前端渲染专用的「允许 / 拒绝」确认卡片（无 options 参数）。
    # 工具应覆写 resume_execute(answer, ...)：answer == '允许' 时放行，否则拒绝。
    # 以后其他需要人工确认的工具（删除、破坏性 git/docker 操作等）也可标记本属性复用。
    confirm_interactive: bool = False

    # 会话级状态 namespace（可选）。声明后，Web 引擎在工具执行成功后，
    # 会自动读取该会话对应 namespace 的全部状态行，并产出通用流段：
    #     {'type': 'state', 'namespace': <ns>, 'data': [{'key', 'value', 'updated_at'}, ...]}
    # 供前端按 namespace 分发渲染（如 todo 工具 → 状态卡）。
    # 工具负责通过注入的 `__state_store__` / `__conversation_id__` 读写状态；
    # 引擎不感知具体语义，只做「声明 namespace → 推快照」。默认 None（不推送）。
    state_namespace: str | None = None

    # 是否豁免「超大结果自动落盘」（server/tool_output.py）。
    # 引擎默认会把超过阈值的工具结果存成文件，只把路径 + 预览写回历史。
    # 以下工具应设为 True：结果本身就是分页读取（read_file）、自带分页
    # （convert_to_markdown）或必须完整送达模型（load_skill）。
    spill_exempt: bool = False

    # 本工具专属的落盘阈值（字符数）。None 表示使用全局默认
    # （环境变量 NYALIV3_SPILL_THRESHOLD，缺省 24000）。小于 1000 的值视为无效。
    # 适用于自带体积控制、需要放宽阈值的工具（如 http_request）。
    spill_threshold: int | None = None

    # 参数对象级 JSON Schema 约束。旧工具不声明时保持原有宽松行为；
    # 需要严格契约的工具可覆写 required_parameters / additional_properties。
    required_parameters: tuple[str, ...] = ()
    additional_properties: bool | None = None

    # 是否为只读工具：不修改文件、系统或他人可见的状态。``type="read"`` 的
    # 子代理只携带声明了 read_only=True 的工具——白名单语义，新工具默认 False，
    # 不会被意外放进只读子代理。只写入调用者**自身作用域**内规划状态的工具
    # （如 todo：子代理拥有独立清单，见 server/subagent.py）同样视为只读。
    read_only: bool = False

    # 是否可与同轮其他调用**并发执行**（server/engine.py 的并行组）。白名单语义，
    # 新工具默认 False。与 read_only 是两回事：read_only 管「能不能给只读子代理」，
    # parallel_safe 管「能不能和别的调用同时跑」。声明为 True 需同时满足：
    #   1. 不写文件、系统或任何会话状态（todo 虽是 read_only，但会读改写会话状态，
    #      create 与 start/complete 并发会互相踩，因此不并发）；
    #   2. execute() 线程安全，不依赖调用顺序；
    #   3. 不是挂起式 / 交互式工具（引擎也会强制排除）。
    # 通过 ``__message_seq__`` 回写的工具（read_image）由引擎为每个并发调用提供
    # 私有暂存 seq，结束后按调用顺序并入主 seq，因此同样可以并发。
    parallel_safe: bool = False

    # 是否仅主代理可用。read / work 子代理的工具集会移除它；fork 子代理为了
    # 前缀缓存保留其 schema，但调用时由引擎直接拒绝（见 server/subagent.py）。
    main_scope_only: bool = False

    # 前端展示名称（与注册名 name 相区分）。
    # name 是供 LLM 调用使用的函数名（注册名）；display_name 用于在前端界面
    # 展示给用户。子类可覆写 `_display_name`（或直接覆写 `display_name` 属性）
    # 自定义；未设置时回退为注册名 name。
    _display_name: str = ""

    @property
    def display_name(self) -> str:
        """前端展示名称（与注册名 name 相区分）；未设置时回退为注册名。"""
        return self._display_name or self.name

    @property
    @abstractmethod
    def name(self) -> str:
        """工具名称（注册名 / 函数名，供 LLM 调用）。"""
        ...

    @property
    @abstractmethod
    def description(self) -> str:
        """工具描述。"""
        ...

    @property
    @abstractmethod
    def parameters(self) -> dict[str, Any]:
        """参数对象的 properties 映射。"""
        ...

    def to_dict(self) -> dict[str, Any]:
        schema: dict[str, Any] = {
            'type': 'object',
            'properties': self.parameters,
        }
        if self.required_parameters:
            schema['required'] = list(self.required_parameters)
        if self.additional_properties is not None:
            schema['additionalProperties'] = self.additional_properties
        return {
            'type': 'function',
            'function': {
                'name': self.name,
                'description': self.description,
                'parameters': schema,
            }
        }

    def execute(self, result_consumer=None, **kwargs) -> str | dict:
        """本地执行入口（可选覆写）。

        Args:
            result_consumer: 形如 `(msg: str, ok: bool = True) -> None` 的回调，
                用于友好地报告工具执行结果，例如
                `result_consumer('阅读了 xxx')` / `result_consumer('读取失败', False)`。
                默认为 noop_consumer（静默），由 CLI / Web 各自注入。
            **kwargs: 工具自身的参数。

        Returns:
            执行结果（字符串或可 JSON 化的字典），会被写回对话历史。
        """
        raise NotImplementedError

    def resume_execute(self, answer: str, result_consumer=None, **kwargs) -> str | dict:
        """Web 挂起恢复入口（可选覆写）。

        当 web_interactive 工具挂起对话、用户通过 POST /api/answer 回答后，
        server/engine.resume_agent 会调用本方法处理用户回答。

        默认行为：把用户回答原样作为工具结果写回历史（模型自行解读）。
        需要"确认后执行真实逻辑"的工具（如高危命令确认）应覆写本方法：
        根据 answer 判断放行或拒绝，并返回真实执行结果。

        Args:
            answer: 用户在 question 卡片中提交的回答；
                确认类工具（confirm_interactive=True）的 answer 约定为
                「允许」（放行）或「拒绝」（拒绝）。
            result_consumer: 同 execute，用于产出 tool_result 友好提示。
            **kwargs: 工具自身的参数（挂起时的 arguments）。

        Returns:
            执行结果（字符串或可 JSON 化的字典），会被写回对话历史。
        """
        return answer

    def confirm_payload(self, t_args: dict[str, Any]) -> dict[str, Any]:
        """confirm 段附加信息（可选覆写）。

        当 confirm_interactive=True 且引擎即将产出 `confirm` 流段时调用，
        返回值会被合并进 confirm 段（供前端渲染附加信息）。

        典型用途：ShellExecTool 对命令做黑名单检测，命中时返回
        `{'danger': True, 'danger_reason': '...'}`，前端据此渲染危险特别提示。

        Args:
            t_args: 本次工具调用的参数（挂起时的 arguments 已解析为 dict）。

        Returns:
            可 JSON 化的 dict（默认空），会被浅合并进 confirm 段顶层。
        """
        return {}

    def input(self) -> str:
        return input(cf.CYAN + f'nyaliv3@{self.name}> ' + cf.RESET)

