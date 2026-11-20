"""工具 / Skill 基类

遵循 OpenAI function-calling 格式定义工具。
每个 Tool 子类对应一个可供 LLM 调用的函数。
"""

from abc import ABC, abstractmethod
from typing import Any

