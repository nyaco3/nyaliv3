"""技能工具抽象基类。

SkillTool：一种「技能」类工具——每个技能对应一个相对路径下的 Markdown 说明文件。
调用时无需任何参数，execute() 只会读取并返回该 md 文件的内容。
子类需实现 name / description，并指定技能文档的相对路径 md_path。
"""

from abc import ABC
from typing import Any
import os

from tools.base_tool import Tool, noop_consumer


class SkillTool(Tool, ABC):
    """技能工具抽象基类。

    继承自 Tool，抽象属性 name / description 仍由子类实现；
    parameters 固定为空（无参数），execute 固定为「读取并返回 md 文件」。
    子类示例：

        class GreetingSkill(SkillTool):
            name = 'greeting_skill'
            description = '返回一段暖心的开场技能说明。'
            md_path = 'skills/greeting.md'

    调用该工具时无需传参，返回 md_path 指向的 Markdown 文件内容。

    提示文案均为类级全局变量，子类可覆写为个性化说法，例如：

        class SecretSkill(SkillTool):
            msg_loaded = '瞄了一眼小纸条'
            msg_not_found = '小纸条不见了：{path}'
    """

    # 技能文档必须完整送达模型，豁免通用落盘
    spill_exempt = True

    # ── 技能文档路径 ─────────────────────────────────
    # 相对路径（基于 base_dir 解析），子类必须覆写。
    md_path: str = ''

    # 相对路径的基准目录，默认当前工作目录；子类可按需覆写
    # （例如基于技能文件所在目录：os.path.dirname(os.path.abspath(__file__))）。
    base_dir: str = os.getcwd()

    # ── 提示文案（类级全局变量，子类可覆写个性化）──────
    msg_not_found: str = '未找到技能文档'
    msg_read_failed: str = '读取技能文档失败'
    msg_loaded: str = '已载入技能：{name}'

    @property
    def parameters(self) -> dict[str, Any]:
        """技能工具无需参数。"""
        return {}

    def _resolve_path(self) -> str:
        """将 md_path 解析为绝对路径。"""
        return os.path.join(self.base_dir, self.md_path)

    def execute(self, result_consumer=None, **kwargs) -> str | dict:
        """读取并返回技能说明 md 文件内容（无参数）。"""
        result_consumer = result_consumer or noop_consumer
        path = self._resolve_path()
        try:
            with open(path, 'r', encoding='utf-8') as f:
                content = f.read()
        except FileNotFoundError:
            msg = self.msg_not_found.format(path=path)
            result_consumer(msg, False)
            return {'ok': False, 'msg': msg}
        except Exception as e:
            msg = self.msg_read_failed.format(e=e)
            result_consumer(msg, False)
            return {'ok': False, 'msg': msg}

        result_consumer(self.msg_loaded.format(name=self.name))
        return content
