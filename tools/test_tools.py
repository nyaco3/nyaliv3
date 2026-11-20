from .base_tool import Tool, noop_consumer
from typing import Any
from colorama import Fore as cf


class TestestTool(Tool):
    _display_name = '测试工具'

    @property
    def name(self) -> str:
        return 'testest'

    @property
    def description(self) -> str:
        return '测试工具，用于测试工具调用的正确性，仅执行`print(PREFIX + msg)`操作。'

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            'msg': {
                'type': 'string',
                'description': '将会通过工具输出的文本'
            }
        }

    def execute(self, msg='空', result_consumer=None, **kwargs) -> dict:
        result_consumer = result_consumer or noop_consumer
        print(cf.GREEN + '调用了测试工具：' + msg)
        result_consumer(f'测试工具输出了：{msg}', True)
        return {'ok': True, 'msg': msg}