"""四个无状态文件工具的一次性进程边界。只隔离阻塞，不是权限沙箱。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time

if __name__ == '__main__':
    # 作为独立脚本启动，跳过 server/__init__ 和 tools/__init__ 的全量注册。
    # 仅在这个短命解释器中为相对导入提供包路径，不把会话目录放进 sys.path。
    from importlib.util import module_from_spec, spec_from_file_location

    init = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'tools', '__init__.py')
    sys.modules['tools'] = module_from_spec(spec_from_file_location('tools', init))
else:
    from .model_retry import ensure_not_cancelled

from tools.file_tools import FileInfoTool
from tools.read_tools import ListDirTool, ReadFileTool
from tools.search_tools import GlobTool


_TOOLS = {
    'list_dir': ListDirTool,
    'glob': GlobTool,
    'read_file': ReadFileTool,
    'file_info': FileInfoTool,
}
_MAX_REPLY_BYTES = 32 * 1024 * 1024


def supports(tool) -> bool:
    # 不按 name、read_only 或 isinstance 接纳插件和子类。
    return any(type(tool) is cls for cls in _TOOLS.values())


def _timeout_seconds() -> float:
    try:
        value = float(os.environ.get('NYALIV3_TOOL_TIMEOUT', '30'))
    except ValueError:
        return 30.0
    return value if 0 < value <= 3600 else 30.0  # 同时排除 NaN / inf


def _worker() -> None:
    request = json.load(sys.stdin.buffer)
    events = []

    def consume(msg, ok=True):
        events.append((msg, ok))

    try:
        tool = _TOOLS[request['name']]()
        result = tool.execute(**request['args'], __cwd__=request['cwd'], result_consumer=consume)
        reply = {'result': result, 'events': events}
    except Exception as exc:
        # 不跨进程恢复异常对象；沿用引擎的工具异常分支。
        reply = {'error': f'{type(exc).__name__}: {exc}'}
    # ASCII 转义也能无损传递 POSIX 文件名中的 surrogateescape。
    sys.stdout.buffer.write(json.dumps(reply).encode('ascii'))


def _kill_and_reap(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    process.kill()  # 仅本次 Popen，不发送进程组信号
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        # 内核不可中断 I/O 时 SIGKILL 也要等系统调用返回；保留回收者，不拖住引擎。
        threading.Thread(target=process.wait, daemon=True, name='tool-reaper').start()


def _run(request, timeout, cancel_event):
    deadline = time.monotonic() + timeout
    # 直接继承匿名临时文件作为标准流：即使对端不读、大结果或只写了半包，
    # 父进程也只限时等待进程退出，不会卡在管道收发或依赖后台读写线程。
    with tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as target:
        source.write(json.dumps(request, allow_nan=False).encode('ascii'))
        source.seek(0)
        ensure_not_cancelled(cancel_event, '只读工具启动前')
        process = subprocess.Popen(
            [sys.executable, '-E', '-B', os.path.abspath(__file__)],
            stdin=source, stdout=target, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        try:
            while True:
                ensure_not_cancelled(cancel_event, '只读工具执行中')
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                try:
                    status = process.wait(timeout=min(remaining, 0.05))
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            _kill_and_reap(process)
        ensure_not_cancelled(cancel_event, '只读工具退出后')
        if status != 0:
            raise RuntimeError(f'只读工具进程异常退出（退出码 {status}）')
        if target.seek(0, os.SEEK_END) > _MAX_REPLY_BYTES:
            raise RuntimeError('只读工具结果过大，请缩小目录或匹配范围。')
        target.seek(0)
        return json.load(target)


def execute_isolated(tool, args, *, cwd, cancel_event, result_consumer) -> str | dict:
    """返回原始工具值并在调用线程回放提示；取消传播 RunCancelled，不回放提示。"""
    ensure_not_cancelled(cancel_event, '只读工具执行前')
    if not supports(tool):
        raise TypeError('不支持隔离执行该工具')
    if not isinstance(args, dict):
        raise TypeError('工具参数必须是对象')
    # 只传 schema 参数，尤其不信任模型提供的 __cwd__ / result_consumer。
    params = {key: args[key] for key in tool.parameters if key in args}
    if 'path' in params and not isinstance(params['path'], str):
        raise TypeError('path 必须是字符串，不能是文件描述符')
    request = {'name': tool.name, 'args': params, 'cwd': os.fspath(cwd) if cwd else None}
    timeout = _timeout_seconds()
    try:
        reply = _run(request, timeout, cancel_event)
    finally:
        ensure_not_cancelled(cancel_event, '只读工具执行后')
    if reply is None:
        msg = f'{tool.name} 执行超时（{timeout:g} 秒），已终止本次调用，请缩小范围或检查路径。'
        if result_consumer is not None:
            result_consumer(msg, False)
        return {'ok': False, 'error_code': 'timeout', 'msg': msg}
    if 'error' in reply:
        raise RuntimeError(reply['error'])
    if result_consumer is not None:
        for msg, ok in reply['events']:
            result_consumer(msg, ok)
    return reply['result']


if __name__ == '__main__':
    _worker()
