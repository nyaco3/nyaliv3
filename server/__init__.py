"""nyaliv3 Agent HTTP 服务包。

导入 ``server`` 只暴露工厂和领域入口，不构造生产 Flask app、数据库或后台线程。
使用 ``python -m server`` 显式启动生产服务。
"""

from .app import create_app
from .registry import PromptRegistry, default_registry
from .engine import run_agent, prepare_prompt

__all__ = [
    'create_app',
    'PromptRegistry',
    'default_registry',
    'run_agent',
    'prepare_prompt',
]
