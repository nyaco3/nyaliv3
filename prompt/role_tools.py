"""Fixed tool catalog for role configuration; IDs never import user-supplied code."""

from tools import SCHEDULE_TOOL, TODO_TOOL
from tools.file_tools import CopyFileTool, CreateDirTool, DeleteFileTool, FileInfoTool, MoveFileTool
from tools.http_tools import HttpRequestTool
from tools.minecraft_tools import (
    MinecraftCircleTool,
    MinecraftCopyTool,
    MinecraftDeleteBlockTool,
    MinecraftDrawTool,
    MinecraftFillTool,
    MinecraftGetBlockTool,
    MinecraftMoveTool,
    MinecraftSetBlockTool,
)
from tools.question_tools import CliSimpleQuestionTool
from tools.read_tools import ListDirTool, ReadFileTool
from tools.search_tools import GlobTool, GrepTool
from tools.shell_tools import ShellExecTool, ShellGetOutputTool, ShellKillTool, ShellSendInputTool
from tools.test_tools import TestestTool
from tools.user_memory_tools import (
    AppendMemoryTool as user_memory_tools_AppendMemoryTool,
    CreateMemoryTool as user_memory_tools_CreateMemoryTool,
    ListMemoryTool as user_memory_tools_ListMemoryTool,
    ReadMemoryTool as user_memory_tools_ReadMemoryTool,
    SearchMemoryTool as user_memory_tools_SearchMemoryTool,
)
from tools.write_tools import EditFileTool, WriteFileTool


ROLE_TOOLS = {
    'copy_file': CopyFileTool(),
    'create_dir': CreateDirTool(),
    'delete_file': DeleteFileTool(),
    'edit_file': EditFileTool(),
    'file_info': FileInfoTool(),
    'glob': GlobTool(),
    'grep': GrepTool(),
    'http_request': HttpRequestTool(),
    'list_dir': ListDirTool(),
    'minecraft_circle': MinecraftCircleTool(),
    'minecraft_copy': MinecraftCopyTool(),
    'minecraft_delete_block': MinecraftDeleteBlockTool(),
    'minecraft_draw': MinecraftDrawTool(),
    'minecraft_fill': MinecraftFillTool(),
    'minecraft_get_block': MinecraftGetBlockTool(),
    'minecraft_move': MinecraftMoveTool(),
    'minecraft_set_block': MinecraftSetBlockTool(),
    'move_file': MoveFileTool(),
    'read_file': ReadFileTool(),
    'schedule': SCHEDULE_TOOL,
    'shell_exec': ShellExecTool(),
    'shell_get_output': ShellGetOutputTool(),
    'shell_kill': ShellKillTool(),
    'shell_send_input': ShellSendInputTool(),
    'simple_question': CliSimpleQuestionTool(),
    'testest': TestestTool(),
    'todo': TODO_TOOL,
    'user_memory_tools.append_memory': user_memory_tools_AppendMemoryTool(),
    'user_memory_tools.create_memory': user_memory_tools_CreateMemoryTool(),
    'user_memory_tools.list_memories': user_memory_tools_ListMemoryTool(),
    'user_memory_tools.read_memory': user_memory_tools_ReadMemoryTool(),
    'user_memory_tools.search_memories': user_memory_tools_SearchMemoryTool(),
    'write_file': WriteFileTool(),
}
