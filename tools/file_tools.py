from .base_tool import Tool, noop_consumer
from typing import Any
import os
import shutil
import time


class CopyFileTool(Tool):
    _display_name = '复制文件'

    @property
    def name(self) -> str:
        return 'copy_file'

    @property
    def description(self) -> str:
        return '复制文件或目录到目标路径。支持递归复制目录。'

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            'src': {
                'type': 'string',
                'description': '源文件/目录的**绝对路径**。（必填）'
            },
            'dst': {
                'type': 'string',
                'description': '目标文件/目录的**绝对路径**。（必填）'
            }
        }

    def execute(self, src, dst, result_consumer=None, **kwargs) -> dict:
        result_consumer = result_consumer or noop_consumer
        if not os.path.exists(src):
            result_consumer('试图复制不存在的文件', False)
            return {'ok': False, 'msg': f'源路径不存在：{src}'}

        try:
            if os.path.isdir(src):
                shutil.copytree(src, dst, dirs_exist_ok=True)
            else:
                parent = os.path.dirname(dst)
                if parent and not os.path.exists(parent):
                    os.makedirs(parent, exist_ok=True)
                shutil.copy2(src, dst)
            result_consumer(f'已将 {src} 复制到 {dst}')
            return {'ok': True, 'msg': f'已复制：{src} -> {dst}'}
        except Exception as e:
            result_consumer('文件复制失败', False)
            return {'ok': False, 'msg': f'复制失败：{e}'}


class MoveFileTool(Tool):
    _display_name = '移动文件'

    @property
    def name(self) -> str:
        return 'move_file'

    @property
    def description(self) -> str:
        return '移动或重命名文件/目录。'

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            'src': {
                'type': 'string',
                'description': '源文件/目录的**绝对路径**。（必填）'
            },
            'dst': {
                'type': 'string',
                'description': '目标文件/目录的**绝对路径**。（必填）'
            }
        }

    def execute(self, src, dst, result_consumer=None, **kwargs) -> dict:
        result_consumer = result_consumer or noop_consumer
        if not os.path.exists(src):
            result_consumer(f'源路径不存在：{src}', False)
            return {'ok': False, 'msg': f'源路径不存在：{src}'}

        try:
            parent = os.path.dirname(dst)
            if parent and not os.path.exists(parent):
                os.makedirs(parent, exist_ok=True)
            shutil.move(src, dst)
            result_consumer(f'已将 {src} 移动到 {dst}')
            return {'ok': True, 'msg': f'已移动：{src} -> {dst}'}
        except Exception as e:
            result_consumer(f'移动失败：{e}', False)
            return {'ok': False, 'msg': f'移动失败：{e}'}


class DeleteFileTool(Tool):
    """删除文件或目录（**需人工确认后才真正执行**）。

    Web 环境（web_interactive=True + confirm_interactive=True）：不直接执行
    execute()，引擎会产出 `confirm` 流段，前端渲染专用「允许 / 拒绝」确认卡片；
    用户点击「允许」后由 resume_execute 执行删除，点击「拒绝」则返回拒绝。

    CLI 环境：execute() 会阻塞询问用户（y/N），确认后才执行删除。
    """

    web_interactive: bool = True
    confirm_interactive: bool = True

    _display_name = '删除文件'

    @property
    def name(self) -> str:
        return 'delete_file'

    @property
    def description(self) -> str:
        return (
            '删除文件或空目录（**不可逆，需用户在确认卡片点击「允许」后才会真正执行**）。'
            '若要删除非空目录，请使用 recursive=True。'
            '请务必把 `question` 参数写成确认卡片上的问题文本，'
            '说明要删除的路径与风险，供用户判断是否放行。'
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            'path': {
                'type': 'string',
                'description': '要删除的文件/目录的**绝对路径**。（必填）'
            },
            'recursive': {
                'type': 'boolean',
                'description': '是否递归删除（用于删除非空目录），默认为 False。'
            },
            'question': {
                'type': 'string',
                'description': '确认卡片上的问题文本（建议包含目标路径与风险说明，让用户判断是否允许）'
            }
        }

    def _do_delete(self, path, recursive, result_consumer) -> dict:
        """真正执行删除（execute / resume_execute 确认通过后共用）。"""
        result_consumer = result_consumer or noop_consumer
        if not os.path.exists(path):
            result_consumer(f'路径不存在：{path}', False)
            return {'ok': False, 'msg': f'路径不存在：{path}'}

        try:
            if os.path.isdir(path):
                if recursive:
                    shutil.rmtree(path)
                else:
                    os.rmdir(path)  # 只能删空目录
            else:
                os.remove(path)
            result_consumer(f'已删除 {path}')
            return {'ok': True, 'msg': f'已删除：{path}'}
        except OSError as e:
            result_consumer('删除失败（目录非空？试试 recursive=True）', False)
            return {'ok': False, 'msg': f'删除失败（目录非空？试试 recursive=True）：{e}'}
        except Exception as e:
            result_consumer(f'删除失败：{e}', False)
            return {'ok': False, 'msg': f'删除失败：{e}'}

    # ── CLI 直调：阻塞询问用户 ───────────────────────
    def execute(self, path, recursive=False, result_consumer=None, **kwargs) -> dict:
        result_consumer = result_consumer or noop_consumer
        print(f"\n[!] 删除确认：{path}")
        answer = self.input()  # 终端阻塞询问
        if answer.strip().lower() not in ('y', 'yes', '允许', '执行', '是'):
            result_consumer('🚫 用户拒绝删除', False)
            return {'ok': False, 'msg': '用户拒绝删除，未执行'}
        return self._do_delete(path, recursive, result_consumer)

    # ── Web 挂起恢复：answer 为「允许」才执行删除 ─────
    def resume_execute(self, answer, path, recursive=False, result_consumer=None, **kwargs) -> dict:
        """处理用户在确认卡片上的选择（约定 answer ∈ {'允许', '拒绝'}）。

        只有用户明确点击「允许」才放行；点击「拒绝」或收到无法识别的
        文本一律视为拒绝，避免误删。
        """
        result_consumer = result_consumer or noop_consumer
        ans = (answer or '').strip()
        if ans == '允许':
            return self._do_delete(path, recursive, result_consumer)
        result_consumer('🚫 用户拒绝了删除操作', False)
        return {'ok': False, 'msg': '用户拒绝了删除操作，未执行'}


class CreateDirTool(Tool):
    _display_name = '创建目录'

    @property
    def name(self) -> str:
        return 'create_dir'

    @property
    def description(self) -> str:
        return '创建一个或多个目录（类似 mkdir -p）。'

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            'path': {
                'type': 'string',
                'description': '要创建的目录的**绝对路径**。（必填）'
            },
            'exist_ok': {
                'type': 'boolean',
                'description': '如果目录已存在是否报错，默认为 True（不报错）。'
            }
        }

    def execute(self, path, exist_ok=True, result_consumer=None, **kwargs) -> dict:
        result_consumer = result_consumer or noop_consumer
        try:
            os.makedirs(path, exist_ok=exist_ok)
            pname = os.path.basename(path)
            result_consumer(f'创建了目录 {pname}')
            return {'ok': True, 'msg': f'已创建目录：{path}'}
        except Exception as e:
            result_consumer(f'创建目录失败：{e}', False)
            return {'ok': False, 'msg': f'创建目录失败：{e}'}


class FileInfoTool(Tool):
    _display_name = '查看文件信息'
    read_only = True
    parallel_safe = True

    @property
    def name(self) -> str:
        return 'file_info'

    @property
    def description(self) -> str:
        return '获取文件或目录的详细信息（大小、修改时间、类型等）。'

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            'path': {
                'type': 'string',
                'description': '目标文件/目录的**绝对路径**。（必填）'
            }
        }

    def execute(self, path, result_consumer=None, **kwargs) -> dict:
        result_consumer = result_consumer or noop_consumer
        if not os.path.exists(path):
            result_consumer(f'路径不存在：{path}', False)
            return {'ok': False, 'msg': f'路径不存在：{path}'}

        stat = os.stat(path)
        info = {
            'ok': True,
            'path': path,
            'name': os.path.basename(path),
            'type': 'directory' if os.path.isdir(path) else 'file',
            'size_bytes': stat.st_size,
            'size_readable': self._human_readable_size(stat.st_size),
            'created': time.ctime(stat.st_ctime),
            'modified': time.ctime(stat.st_mtime),
            'accessed': time.ctime(stat.st_atime)
        }

        if os.path.isdir(path):
            try:
                items = os.listdir(path)
                info['contents_count'] = len(items)
            except PermissionError:
                info['contents_count'] = -1

        result_consumer(f'获取了 {info["name"]} 的信息')
        return info

    @staticmethod
    def _human_readable_size(size: int) -> str:
        for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
            if size < 1024:
                return f'{size:.2f} {unit}'
            size //= 1024
        return f'{size:.2f} PB'
