
from .base_tool import Tool
from .test_tools import TestestTool
from .read_tools import ReadFileTool, ListDirTool
from .image_tools import (
    GENERATE_IMAGE_TOOL, READ_IMAGE_TOOL, GenerateImageTool, ReadImageTool,
)
from .markitdown_tools import ConvertToMarkdownTool, CONVERT_TO_MARKDOWN_TOOL
from .visualize_tools import (
    VISUALIZATION_SYSTEM_GUIDE,
    VISUALIZE_TOOL,
    VisualizeTool,
)
from .context_tools import (
    CONTEXT_FOLD_SYSTEM_GUIDE,
    FOLD_CONTEXT_TOOL,
    FoldContextTool,
)
from .search_tools import GlobTool, GrepTool
from .write_tools import WriteFileTool, EditFileTool
from .file_tools import CopyFileTool, MoveFileTool, DeleteFileTool, CreateDirTool, FileInfoTool
from .question_tools import CliSimpleQuestionTool, WebSimpleQuestionTool, to_web_tool
from .skill_tools import SkillTool
from .subagent_tool import SubagentTool
from .todo_tools import TODO_TOOL, TodoTool
from .schedule_tools import SCHEDULE_TOOL, ScheduleTool
from .shell_tools import (
    ShellExecTool,
    ShellGetOutputTool,
    ShellKillTool,
    ShellSendInputTool,
)
from .http_tools import HttpRequestTool
from .browser_tools import BROWSER_TOOLS, BROWSER_SYSTEM_GUIDE
from .minecraft_tools import (
    MinecraftGetBlockTool,
    MinecraftSetBlockTool,
    MinecraftDeleteBlockTool,
    MinecraftFillTool,
    MinecraftCopyTool,
    MinecraftMoveTool,
    MinecraftCircleTool,
    MinecraftDrawTool,
)

from typing import Any

def tools_to_dict(tools: list[Tool]) -> list[dict[str, Any]]:
    return [t.to_dict() for t in tools]
