from .base_tool import Tool
from typing import Any
from colorama import Fore as cf


def _question_description() -> str:
    return (
        '向用户提出一个问题。支持三种题型：不传 options 时为简单问答题；'
        '传 options 且 multiple=false 时为单选题；传 options 且 multiple=true 时为多选题。'
        '选择题会自动提供“自定义回答”，不要把它重复写入 options。'
        '每次调用只提出一个具体且容易回答的问题。'
    )


def _question_parameters() -> dict[str, Any]:
    return {
        'question': {
            'type': 'string',
            'description': '问题描述（必填）',
        },
        'options': {
            'type': 'array',
            'items': {'type': 'string'},
            'minItems': 2,
            'uniqueItems': True,
            'description': '可选答案列表。省略时为普通问答题；选择题会自动附带自定义回答入口。',
        },
        'multiple': {
            'type': 'boolean',
            'description': '是否允许多选，仅在提供 options 时生效；默认为 false（单选）。',
        },
    }


def _normalize_options(options: Any) -> list[str]:
    """清理模型给出的选项，过滤空值并保持顺序去重。"""
    if not isinstance(options, list):
        return []
    normalized: list[str] = []
    for item in options:
        if not isinstance(item, str):
            continue
        value = item.strip()
        if value and value not in normalized:
            normalized.append(value)
    return normalized


class CliSimpleQuestionTool(Tool):
    # CLI 专用：execute() 会通过 input() 阻塞等待终端输入，Web 服务应将其过滤。
    interactive: bool = True

    _display_name = '提问'

    @property
    def name(self) -> str:
        return 'simple_question'

    @property
    def description(self) -> str:
        return _question_description()

    @property
    def parameters(self) -> dict[str, Any]:
        return _question_parameters()

    def execute(self, question, result_consumer=None, **kwargs) -> dict:
        print(cf.LIGHTCYAN_EX + f'问题: {question}' + cf.RESET)
        options = _normalize_options(kwargs.get('options'))
        if not options:
            return {'answer': self.input()}

        multiple = kwargs.get('multiple') is True
        for index, option in enumerate(options, start=1):
            print(cf.LIGHTCYAN_EX + f'  {index}. {option}' + cf.RESET)
        print(cf.LIGHTCYAN_EX + '  0. 自定义回答' + cf.RESET)
        if multiple:
            print(cf.LIGHTCYAN_EX + '可输入多个编号并用逗号分隔。' + cf.RESET)

        while True:
            raw = self.input().strip()
            if not raw:
                continue

            # 非纯编号输入直接视为自定义回答，降低 CLI 作答成本。
            parts = [part.strip() for part in raw.replace('，', ',').split(',')]
            if not all(part.isdigit() for part in parts):
                return {'answer': raw}

            indexes = [int(part) for part in parts]
            if (not multiple and len(indexes) != 1) or any(index < 0 or index > len(options) for index in indexes):
                print(cf.LIGHTYELLOW_EX + '请输入有效的选项编号。' + cf.RESET)
                continue

            selected: list[str] = []
            for index in indexes:
                if index > 0 and options[index - 1] not in selected:
                    selected.append(options[index - 1])

            if 0 in indexes:
                print(cf.LIGHTCYAN_EX + '自定义回答:' + cf.RESET)
                custom = self.input().strip()
                if not custom:
                    print(cf.LIGHTYELLOW_EX + '自定义回答不能为空。' + cf.RESET)
                    continue
                selected.append(custom)

            if selected:
                return {'answer': '；'.join(selected)}
            print(cf.LIGHTYELLOW_EX + '请至少选择一项。' + cf.RESET)


class WebSimpleQuestionTool(Tool):
    """Web 专用：把问题通过 `question` 流段抛给前端，挂起对话等待用户回答。



    与 CliSimpleQuestionTool 同名（simple_question），只是执行端不同：

    - CLI 环境使用 CliSimpleQuestionTool（input() 阻塞）

    - Web 环境由 server/engine.py 检测到 web_interactive 后挂起对话，

      产出 `{'type': 'question', ...}` 流段，待用户回答后由 resume_agent 恢复。



    注意：本类的 execute() 不应被直接调用（挂起机制会拦截），

    若被误调用会抛出 NotImplementedError 以暴露问题。

    """
    # 非 CLI 交互工具：Web 服务不应过滤它；挂起式交互由 web_interactive 标记。
    interactive: bool = False
    web_interactive: bool = True

    _display_name = '提问'

    @property
    def name(self) -> str:
        return 'simple_question'

    @property
    def description(self) -> str:
        return _question_description()

    @property
    def parameters(self) -> dict[str, Any]:
        return _question_parameters()

    def execute(self, question, result_consumer=None, **kwargs) -> dict:
        raise NotImplementedError(
            'WebSimpleQuestionTool 不应被同步执行：'
            'Web 环境会挂起对话并通过 POST /api/answer 等待用户回答。'
        )


def to_web_tool(tool: Tool) -> Tool | None:
    """把 CLI 交互工具翻译为对应的 Web 挂起版；无法翻译时返回 None（应被过滤）。



    server/engine.prepare_prompt() 会用它替换角色里的 interactive 工具：

    - CliSimpleQuestionTool → WebSimpleQuestionTool（同名，Web 端挂起式提问）

    - 其他 interactive 工具 → None（仍按原有逻辑过滤，避免阻塞请求）

    """
    if isinstance(tool, CliSimpleQuestionTool):
        return WebSimpleQuestionTool()
    return None
