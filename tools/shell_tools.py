"""本地 Shell 执行工具集（Linux 原生 Bash 执行器）。

通过 subprocess 在本机执行 Linux/POSIX Shell 命令，提供：
- shell_exec          —— 执行命令（**所有命令均需用户确认**：Web 端弹出
                         「允许/拒绝」确认卡片，命中黑名单时卡片带危险提示；
                         CLI 端阻塞询问）
- shell_get_output    —— 轮询异步任务输出（只读，免确认）
- shell_kill          —— 终止异步任务（或全部，需用户确认）
- shell_send_input    —— 向异步进程 stdin 发送输入（需用户确认）

实现说明：
- 使用系统中的 ``bash``（找不到时回退 ``sh``）执行命令；
- execute 签名统一为项目风格（result_consumer 注入）；
- 命令执行统一走 confirm 挂起式确认（用户点选允许/拒绝），
  高危命令通过 confirm 段 `danger` 标记在前端特别提示；
- 输出统一按字节捕获并按 UTF-8 解码；
- POSIX 异步任务创建独立进程组，终止时连同其子进程一起回收。
"""

from __future__ import annotations

import os
import re
import secrets
import signal
import shutil
import subprocess
import threading
import time
from typing import Any

from observability import bind, emit, snapshot

from .base_tool import Tool, noop_consumer

# ── 模块级共享状态 ─────────────────────────────────────
_state_lock = threading.RLock()

# 异步任务：task_id → 任务信息
_async_tasks: dict[str, dict[str, Any]] = {}
_ASYNC_TASK_EXPIRE = 600       # 已完成结果保留 10 分钟


def _owner_context(kwargs: dict[str, Any], *, web: bool = False) -> dict[str, Any]:
    """没有上下文的 CLI 才允许旧任务；Web 恢复/显式空注入必须 fail closed。"""
    cid = kwargs.get('__conversation_id__')
    if cid is None and (web or '__conversation_id__' in kwargs):
        cid = ''  # 无效 owner 哨兵；不能降级认领 CLI / 升级前任务。
    return {'conversation_id': cid, 'subagent_id': kwargs.get('__subagent_id__')}


def _owns_task(task: dict[str, Any], conversation_id=None, subagent_id=None) -> bool:
    """工具操作按 (会话, 子代理) 精确隔离；CLI 只接管无会话的旧任务。

    owner 只来自引擎隐藏注入，绝不从模型公开参数读取。Web 不能认领旧的
    unknown-owner 任务；主代理/兄弟子代理也不能操作彼此的任务。
    """
    if conversation_id is not None and (not isinstance(conversation_id, str) or not conversation_id.strip()):
        return False
    if subagent_id is not None and (not isinstance(subagent_id, str) or not subagent_id.strip()):
        return False
    return task.get('conversation_id') == conversation_id and task.get('subagent_id') == subagent_id


def list_async_tasks(conversation_id: str) -> list[dict[str, Any]]:
    """会话工作台只读快照：同会话全部子代理任务，不泄露 proc/buf/output。"""
    if not isinstance(conversation_id, str) or not conversation_id.strip():
        return []
    _clean_expired_async()
    with _state_lock:
        return [
            {
                'id': task_id, 'cmd': task['cmd'], 'cwd': task.get('cwd'),
                'status': 'done' if task.get('done') else 'running',
                'started_at': task.get('started_at'), 'finished_at': task.get('finished_at'),
                'exit_code': task.get('exit_code'), 'subagent_id': task.get('subagent_id'),
            }
            for task_id, task in _async_tasks.items()
            if task.get('conversation_id') == conversation_id
        ]


# ============================================================
#  输出处理
# ============================================================

MAX_OUTPUT_BYTES = 8192
TRUNC_KEEP_HEAD = 4096   # 截断时保留头部字节数
TRUNC_KEEP_TAIL = 4096   # 截断时保留尾部字节数


def _windows_fallback_encoding() -> str | None:
    """Windows 控制台/管道常为 GBK 等本地代码页：返回非 UTF-8 的本地编码，否则 None。"""
    if os.name != "nt":
        return None
    try:
        import locale
        enc = locale.getpreferredencoding(False)
    except Exception:
        return None
    if not enc or enc.lower().replace("-", "").replace("_", "") == "utf8":
        return None
    return enc


_FALLBACK_ENCODING = _windows_fallback_encoding()


def _decode(data: bytes) -> str:
    """解码命令输出：优先 UTF-8；失败时 Windows 回退本地代码页（如 GBK）；
    仍失败则用占位符替换异常字节。"""
    if not data:
        return ""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    if _FALLBACK_ENCODING:
        try:
            return data.decode(_FALLBACK_ENCODING)
        except UnicodeDecodeError:
            pass
    return data.decode("utf-8", errors="replace")


def _truncate_output(text: str) -> str:
    """保留头部和尾部，中间裁剪；未超限则原样返回。"""
    if len(text) <= MAX_OUTPUT_BYTES:
        return text
    head = text[:TRUNC_KEEP_HEAD]
    tail = text[-TRUNC_KEEP_TAIL:]
    return f"{head}\n\n... [中间 {len(text) - TRUNC_KEEP_HEAD - TRUNC_KEEP_TAIL} 字节已省略] ...\n\n{tail}"


# ── 异步任务输出缓冲（有界，stdout/stderr 按到达顺序合并）──────
BUF_HEAD_CAP = 16 * 1024      # 缓冲保留的最早输出
BUF_TAIL_CAP = 256 * 1024     # 缓冲保留的最近输出（环形丢弃更早的中间部分）
MAX_WAIT_SECONDS = 30         # shell_get_output 的 wait 上限


def _incomplete_utf8_tail(data: bytes) -> int:
    """返回 data 末尾不完整 UTF-8 多字节序列的字节数（0 表示末尾完整）。"""
    n = len(data)
    for i in range(1, min(4, n) + 1):
        b = data[-i]
        if b & 0xC0 == 0x80:          # 续字节，继续向前找起始字节
            continue
        if b >= 0xC0:                 # 起始字节
            need = 2 if b < 0xE0 else 3 if b < 0xF0 else 4
            return i if i < need else 0
        return 0                      # ASCII
    return 0


class _OutputBuffer:
    """线程安全的有界输出缓冲。

    - 只保留头部 BUF_HEAD_CAP + 尾部 BUF_TAIL_CAP 字节，中间超量部分丢弃；
    - ``total`` 为累计写入的绝对字节数，作为增量读取的 offset；
    - ``closed`` 表示输出流已结束（任务完成），可唤醒等待者。
    """

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._head = bytearray()
        self._tail = bytearray()
        self._total = 0
        self._closed = False

    @property
    def total(self) -> int:
        with self._cond:
            return self._total

    @property
    def closed(self) -> bool:
        with self._cond:
            return self._closed

    def write(self, chunk: bytes) -> None:
        if not chunk:
            return
        with self._cond:
            self._total += len(chunk)
            if len(self._head) < BUF_HEAD_CAP:
                room = BUF_HEAD_CAP - len(self._head)
                self._head += chunk[:room]
                chunk = chunk[room:]
            if chunk:
                self._tail += chunk
                excess = len(self._tail) - BUF_TAIL_CAP
                if excess > 0:
                    del self._tail[:excess]
            self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def wait_for_change(self, baseline: int, timeout: float) -> None:
        """阻塞直到出现 baseline 之后的新输出、流关闭或超时。"""
        with self._cond:
            self._cond.wait_for(
                lambda: self._total > baseline or self._closed, timeout=timeout,
            )

    def read_since(self, offset: int = 0, final: bool = False) -> tuple[str, int]:
        """读取 offset 之后的输出，返回 (文本, 新 offset)。

        - offset 之后的数据若已被环形丢弃，文本中插入省略标记；
        - 流未关闭（且 final=False）时，末尾不完整的 UTF-8 序列留到下次读取。
        """
        with self._cond:
            total = self._total
            closed = self._closed or final
            offset = max(0, min(offset, total))
            if offset >= total:
                return "", total
            parts: list[bytes] = []
            pos = offset
            if pos < len(self._head):
                parts.append(bytes(self._head[pos:]))
                pos = len(self._head)
            tail_start = total - len(self._tail)
            skipped = 0
            if pos < tail_start:
                skipped = tail_start - pos
                pos = tail_start
            tail_part = bytes(self._tail[pos - tail_start:])

        head_part = b"".join(parts)
        new_offset = total
        if not closed:
            probe = tail_part if tail_part else head_part
            cut = _incomplete_utf8_tail(probe)
            if cut:
                # 仅当去掉尾巴后确为合法 UTF-8 才截留；否则数据可能是 GBK 等
                # 本地代码页，截留会无谓地延迟输出
                try:
                    probe[:-cut].decode("utf-8")
                except UnicodeDecodeError:
                    cut = 0
            if cut:
                if tail_part:
                    tail_part = tail_part[:-cut]
                else:
                    head_part = head_part[:-cut]
                new_offset -= cut
        text = _decode(head_part)
        if skipped:
            text += f"\n... [缓冲已丢弃 {skipped} 字节] ...\n"
        text += _decode(tail_part)
        return text, new_offset


# ============================================================
#  安全校验 — 黑名单（Linux/POSIX 主路径，兼容 Windows 命令）
# ============================================================

_COMMAND_BLOCKLIST: list[tuple[re.Pattern[str], str]] = [
    # ── 删除类：Unix ────────────────────────────────
    (re.compile(r"\brm\b", re.IGNORECASE), "删除命令 rm"),
    (re.compile(r"\brmdir\b", re.IGNORECASE), "删除目录 rmdir"),
    (re.compile(r"\bunlink\b", re.IGNORECASE), "删除文件 unlink"),
    (re.compile(r"\bshred\b", re.IGNORECASE), "安全擦除 shred"),
    # ── 删除类：Windows（含别名，任何形式都不可逆）──
    (re.compile(r"\bdel\b", re.IGNORECASE), "删除命令 del"),
    (re.compile(r"\berase\b", re.IGNORECASE), "删除命令 erase（del 别名）"),
    (re.compile(r"\brd\s+[/-]\s*[sq]", re.IGNORECASE), "递归删除目录 rd /s"),
    (re.compile(r"\bRemove-Item\b", re.IGNORECASE), "PowerShell 删除 Remove-Item"),
    (re.compile(r"\bClear-Content\b", re.IGNORECASE), "PowerShell 清空文件 Clear-Content"),
    (re.compile(r"\bsdelete\b", re.IGNORECASE), "安全删除工具 sdelete"),
    # ── 文件系统破坏 / 格式化 / 分区 ────────────────
    (re.compile(r"\bmkfs\b", re.IGNORECASE), "格式化文件系统 mkfs"),
    (re.compile(r"\bmkswap\b", re.IGNORECASE), "创建交换分区 mkswap"),
    (re.compile(r"\bwipefs\b", re.IGNORECASE), "擦除文件系统 wipefs"),
    (re.compile(r"\bfdisk\b", re.IGNORECASE), "磁盘分区 fdisk"),
    (re.compile(r"\bparted\b", re.IGNORECASE), "磁盘分区 parted"),
    (re.compile(r"\bdiskpart\b", re.IGNORECASE), "磁盘分区 diskpart"),
    (re.compile(r"\bformat\b(?:\s+[/-][\w:]+)*\s+[a-zA-Z]:", re.IGNORECASE), "格式化磁盘 format"),
    (re.compile(r"\bdd\b[^;&|\n]*\bof=", re.IGNORECASE), "dd 写入目标（可能覆盖设备/文件）"),
    (re.compile(r"\bblockdev\s+--rereadpt", re.IGNORECASE), "重新读取分区表 blockdev"),
    # ── 反弹 shell & 远程控制 ──────────────────────
    (re.compile(r"bash\s+-i\s*[<>].*?/dev/tcp/", re.IGNORECASE), "反弹 shell"),
    (re.compile(r"exec\s+\d+[<>].*?/dev/tcp/", re.IGNORECASE), "反弹 shell"),
    (re.compile(r"/dev/tcp/\d+\.\d+\.\d+\.\d+", re.IGNORECASE), "远程 TCP 反向连接"),
    (re.compile(r"\bnc\s+-[e]", re.IGNORECASE), "nc -e 反弹 shell"),
    (re.compile(r"\bncat\s+--exec", re.IGNORECASE), "ncat --exec 远程执行"),
    (re.compile(r"\bsocat\s+exec:", re.IGNORECASE), "socat exec: 远程执行"),
    # ── 下载并执行外部脚本 ─────────────────────────
    (re.compile(r"(curl|wget)\s.*?[\|]\s*(bash|sh|zsh)", re.IGNORECASE), "下载并执行外部脚本"),
    # ── 提权 & 权限滥用 ────────────────────────────
    (re.compile(r"chmod\s+-R\s+777\s+/", re.IGNORECASE), "递归提权 chmod"),
    (re.compile(r"chown\s+-R.*?/", re.IGNORECASE), "递归更改所有者 chown"),
    (re.compile(r"passwd\s+(root|\S+)\s*$", re.MULTILINE | re.IGNORECASE), "修改用户密码 passwd"),
    (re.compile(r"usermod\s+.*?-[aA].*?root", re.IGNORECASE), "usermod 提权至 root"),
    # ── 关停系统 ───────────────────────────────────
    (re.compile(r"\bshutdown\b", re.IGNORECASE), "关机 shutdown"),
    (re.compile(r"\breboot\b", re.IGNORECASE), "重启 reboot"),
    (re.compile(r"\bhalt\b", re.IGNORECASE), "停机 halt"),
    (re.compile(r"\bpoweroff\b", re.IGNORECASE), "断电 poweroff"),
    (re.compile(r"\bStop-Computer\b", re.IGNORECASE), "PowerShell 关机 Stop-Computer"),
    (re.compile(r"\bRestart-Computer\b", re.IGNORECASE), "PowerShell 重启 Restart-Computer"),
    (re.compile(r"init\s+0\b", re.IGNORECASE), "切换运行级别 init 0"),
    (re.compile(r"init\s+6\b", re.IGNORECASE), "切换运行级别 init 6"),
    # ── 结束进程 / 服务 ────────────────────────────
    (re.compile(r"\btaskkill\b", re.IGNORECASE), "结束进程 taskkill"),
    (re.compile(r"\bStop-Process\b", re.IGNORECASE), "PowerShell 结束进程 Stop-Process"),
    (re.compile(r"\b(pkill|killall)\b", re.IGNORECASE), "结束进程 pkill/killall"),
    (re.compile(r"\bkill\b", re.IGNORECASE), "结束进程 kill（Stop-Process 别名）"),
    (re.compile(r"\b(systemctl|service)\b[^;&|\n]*\b(stop|restart|disable|mask)\b", re.IGNORECASE), "停止或禁用系统服务"),
    # ── Git 破坏性操作 ─────────────────────────────
    (re.compile(r"\bgit\s+clean\b", re.IGNORECASE), "git clean 删除未跟踪文件"),
    (re.compile(r"\bgit\s+reset\s+--hard\b", re.IGNORECASE), "git reset --hard 丢弃更改"),
    (re.compile(r"\bgit\s+branch\s+-D\b", re.IGNORECASE), "git branch -D 强制删除分支"),
    (re.compile(r"\bgit\s+push\b[^;&|\n]*(--force\b|-f\b)", re.IGNORECASE), "git push --force 强制推送"),
    (re.compile(r"\bgit\s+checkout\s+--(?=\s|\.|$)", re.IGNORECASE), "git checkout -- 丢弃工作区更改"),
    (re.compile(r"\bgit\s+restore\b(?!\s+--staged)", re.IGNORECASE), "git restore 丢弃更改"),
    # ── 数据库 / 缓存删除 ──────────────────────────
    (re.compile(r"\b(DROP\s+(TABLE|DATABASE|SCHEMA|VIEW|INDEX)|TRUNCATE\s+TABLE)\b", re.IGNORECASE), "数据库 DROP/TRUNCATE"),
    (re.compile(r"\bredis-cli\b[^;&|\n]*(FLUSHALL|FLUSHDB)", re.IGNORECASE), "Redis FLUSHALL/FLUSHDB 清空数据"),
    # ── 容器 / 编排删除 ────────────────────────────
    (re.compile(r"\bdocker\s+(rm|rmi|system\s+prune|volume\s+rm|image\s+prune)\b", re.IGNORECASE), "docker 删除操作"),
    (re.compile(r"\bkubectl\s+delete\b", re.IGNORECASE), "kubectl delete 删除资源"),
    # ── 系统配置删除 ───────────────────────────────
    (re.compile(r"\breg\s+delete\b", re.IGNORECASE), "reg delete 删除注册表项"),
    (re.compile(r"\bsc\s+delete\b", re.IGNORECASE), "sc delete 删除服务"),
    (re.compile(r"\bconda\s+(env\s+)?remove\b", re.IGNORECASE), "conda remove 删除环境/包"),
    # ── 其他不可逆操作 ─────────────────────────────
    (re.compile(r"\btar\b[^;&|\n]*--remove-files", re.IGNORECASE), "tar --remove-files 删除源文件"),
    (re.compile(r"\bcipher\s+/w", re.IGNORECASE), "cipher /w 擦除磁盘剩余空间"),
    # ── 挖矿 & 后门 ────────────────────────────────
    (re.compile(r"cryptonight\b", re.IGNORECASE), "挖矿程序 cryptonight"),
    (re.compile(r"xmrig\b", re.IGNORECASE), "挖矿程序 xmrig"),
    (re.compile(r"minergate\b", re.IGNORECASE), "挖矿程序 minergate"),
]


def _normalize_cmd(cmd: str) -> str:
    """规范化命令文本，降低引号拆分绕过风险（d"e"l → del）。

    注：仅移除引号字符，不影响命令语义（引号在 shell 中主要包裹参数/路径）。
    环境变量、命令替换等动态绕过无法静态防御，依赖人工确认兜底。
    """
    return cmd.replace('"', "").replace("'", "")


def _check_command_safe(cmd: str) -> tuple[str, str] | None:
    """检查命令是否安全。

    返回 None 表示安全；否则返回 (危险类别, 命中的正则模式)。
    """
    normalized = _normalize_cmd(cmd)
    for pattern, label in _COMMAND_BLOCKLIST:
        if pattern.search(normalized):
            return label, pattern.pattern
    return None


# ============================================================
#  同步 / 异步执行
# ============================================================

def _shell_argv(cmd: str) -> list[str]:
    """构造命令行：Linux/POSIX 使用 bash，Windows 保留 PowerShell 回退。"""
    if os.name == "nt":
        shell = shutil.which("pwsh") or shutil.which("powershell")
        if shell:
            return [
                shell,
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                cmd,
            ]

    shell = shutil.which("bash")
    if shell:
        return [shell, "--noprofile", "--norc", "-c", cmd]

    shell = shutil.which("sh")
    if shell:
        return [shell, "-c", cmd]

    raise FileNotFoundError("系统中未找到可用的 Shell（Linux 需要 bash/sh，Windows 需要 PowerShell）")


def _process_group_kwargs() -> dict[str, Any]:
    """为 POSIX 子进程创建独立进程组；Windows 保留兼容路径。"""
    if os.name == "posix":
        return {"start_new_session": True}
    return {}


def _terminate_process(proc: subprocess.Popen) -> None:
    """终止进程；POSIX 下连同当前任务创建的子进程组一起终止。"""
    if proc.pid in {os.getpid(), os.getppid()}:
        raise PermissionError('禁止终止当前 Agent 服务或其宿主进程')
    if proc.poll() is not None:
        return

    if os.name == "posix":
        try:
            if os.getpgid(proc.pid) == os.getpgrp():
                raise PermissionError('禁止终止当前 Agent 服务所在的进程组')
        except ProcessLookupError:
            return
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError):
            pass
    elif os.name == "nt":
        # Windows：taskkill /T 连同子进程树一并结束，避免孙进程继续持有管道
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            pass
        if proc.poll() is not None:
            return

    try:
        proc.kill()
    except (ProcessLookupError, OSError):
        pass


def _run_sync(cmd: str, timeout: int, cwd: str | None) -> tuple[str, int]:
    """同步执行 Linux Shell 命令，返回 (输出, 退出码)。

    使用非交互 Bash 配置，避免加载用户 profile 改变执行环境；
    timeout 到期时会终止整个子进程组，避免后台子进程残留。
    """
    proc = subprocess.Popen(
        _shell_argv(cmd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        **_process_group_kwargs(),
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        _terminate_process(proc)
        stdout, stderr = proc.communicate()
        raise subprocess.TimeoutExpired(
            exc.cmd,
            exc.timeout,
            output=stdout,
            stderr=stderr,
        ) from exc

    output = _decode(stdout) + _decode(stderr)
    return output, proc.returncode


def _launch_async(
    cmd: str, cwd: str | None = None,
    conversation_id: str | None = None, subagent_id: str | None = None,
) -> str:
    """后台启动 Linux Shell 命令并立即返回 task_id。

    保留 stdin 交互能力（shell_send_input 可向等待输入的命令写入内容），
    同时创建独立进程组，便于 shell_kill 可靠回收整棵子进程树。
    """
    for key, value in (('conversation_id', conversation_id), ('subagent_id', subagent_id)):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f'{key} 必须是非空字符串或 None')
    cwd = os.path.abspath(cwd or os.getcwd())
    task_id = secrets.token_hex(8)
    context = snapshot()
    started = time.monotonic()
    proc = subprocess.Popen(
        _shell_argv(cmd),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        **_process_group_kwargs(),
    )
    buf = _OutputBuffer()
    task = {
        "cmd": cmd,
        "cwd": cwd,
        "conversation_id": conversation_id,
        "subagent_id": subagent_id,
        "done": False,
        "output": None,
        "exit_code": None,
        "proc": proc,
        "thread": None,
        "buf": buf,
        "started_at": time.time(),
        "finished_at": None,
    }
    with _state_lock:
        _async_tasks[task_id] = task

    def collect() -> None:
        # 工作线程只继承观测关联字段，不带入请求对象或命令参数。
        with bind(**context):
            emit('shell.task.started', operation='async', task_id=task_id)
            _collect_async_output(task_id, proc, buf)
            emit('shell.task.finished', operation='async', task_id=task_id,
                 exit_code=proc.returncode, size_bytes=buf.total,
                 elapsed_ms=int((time.monotonic() - started) * 1000))

    t = threading.Thread(target=collect, daemon=True)
    task["thread"] = t
    t.start()
    _clean_expired_async()
    return task_id


_PUMP_JOIN_GRACE = 2.0   # 进程退出后，等待输出管道排空的最长秒数


def _collect_async_output(
    task_id: str, proc: subprocess.Popen, buf: _OutputBuffer,
) -> None:
    """后台线程：实时把 stdout/stderr 写入共享缓冲，进程退出后写入最终结果。

    - stdout/stderr 两路按到达顺序写入同一个有界缓冲，轮询方可随时增量读取；
    - 不主动关闭 stdin —— 交互式命令可随时通过 shell_send_input 写入；
    - 进程退出后最多再等 _PUMP_JOIN_GRACE 秒排空管道，避免后台孙进程
      持有管道导致任务永远处于 running。
    """

    def _pump(stream) -> None:
        reader = getattr(stream, "read1", None) or (lambda n: stream.read(n))
        try:
            while True:
                chunk = reader(4096)
                if not chunk:
                    break
                buf.write(chunk)
        except (OSError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    t_out = threading.Thread(target=_pump, args=(proc.stdout,), daemon=True)
    t_err = threading.Thread(target=_pump, args=(proc.stderr,), daemon=True)
    t_out.start()
    t_err.start()
    proc.wait()
    t_out.join(timeout=_PUMP_JOIN_GRACE)
    t_err.join(timeout=_PUMP_JOIN_GRACE)

    text, _ = buf.read_since(0, final=True)
    with _state_lock:
        task = _async_tasks.get(task_id)
        if task is not None:
            task["output"] = _truncate_output(text)
            task["exit_code"] = proc.returncode
            task["finished_at"] = time.time()
            task["done"] = True
    buf.close()  # 先置 done 再关闭缓冲，保证被唤醒的等待者能看到 done=True


def _clean_expired_async() -> None:
    """清理已完成且超过保留期的异步任务（按完成时间计；运行中的保留）。"""
    now = time.time()
    with _state_lock:
        expired = [
            tid for tid, t in _async_tasks.items()
            if t.get("done")
            and now - (t.get("finished_at") or t.get("started_at") or now)
            > _ASYNC_TASK_EXPIRE
        ]
        for tid in expired:
            _async_tasks.pop(tid, None)


def _kill_async_task(task_id: str, conversation_id=None, subagent_id=None) -> dict[str, Any]:
    """只终止 owner 匹配的异步任务，等待收集线程后返回。"""
    with _state_lock:
        task = _async_tasks.get(task_id)
        if task is None or not _owns_task(task, conversation_id, subagent_id):
            return {"found": False}

    proc: subprocess.Popen | None = task.get("proc")
    try:
        running = proc is not None and proc.poll() is None
        if running:
            _terminate_process(proc)
    except PermissionError as exc:
        emit('shell.task.cancel_failed', level='WARNING', task_id=task_id, reason='protected', exc=exc)
        return {"found": True, "protected": True, "msg": str(exc)}
    except Exception as exc:
        emit('shell.task.cancel_failed', level='ERROR', task_id=task_id, reason='terminate', exc=exc)
        return {"found": True, "protected": True, "msg": f'终止失败：{exc}'}
    thread = task.get("thread")
    if thread is not None:
        thread.join(timeout=5)

    with _state_lock:
        task = _async_tasks.pop(task_id, None)
    if task is None:
        return {"found": False}
    output = task.get("output")
    if output is None:
        # 收集线程未能及时写回最终结果：直接从缓冲取已有输出，避免丢失
        buf: _OutputBuffer | None = task.get("buf")
        if buf is not None:
            text, _ = buf.read_since(0, final=True)
            output = _truncate_output(text)
    output = output or "(无输出)"
    exit_code = task.get("exit_code")
    if running:
        # 超过 join 宽限期时没有最终退出码；不把协议占位值 -1 当作实际结果。
        if exit_code is None:
            emit('shell.task.cancel_requested', level='WARNING', task_id=task_id)
        else:
            emit('shell.task.cancelled', task_id=task_id, exit_code=exit_code)
    if exit_code is None:
        exit_code = -1
    return {
        "found": True,
        "cmd": task.get("cmd", ""),
        "output": output,
        "exit_code": exit_code,
    }


def _kill_all_async(conversation_id=None, subagent_id=None) -> int:
    """终止当前 owner 仍在运行的任务；CLI 也不会触碰 Web 任务。"""
    with _state_lock:
        running = [
            tid for tid, t in _async_tasks.items()
            if not t.get("done") and _owns_task(t, conversation_id, subagent_id)
        ]
    count = 0
    for tid in running:
        try:
            result = _kill_async_task(tid, conversation_id, subagent_id)
            if result.get("found") and not result.get("protected"):
                count += 1
        except Exception:
            pass
    return count


# ============================================================
#  ShellExecTool — 执行 Shell 命令
# ============================================================

class ShellExecTool(Tool):
    """在本机执行 Shell 命令（**所有命令均需用户确认后才执行**）。

    Web 环境（web_interactive=True + confirm_interactive=True）：不直接执行
    execute()，引擎会产出 `confirm` 流段，前端渲染专用「允许 / 拒绝」确认卡片；
    命中黑名单的命令会在卡片上特别提示危险（danger 标记），
    用户点击「允许」后由 resume_execute 执行，点击「拒绝」则返回拒绝。

    CLI 环境：execute() 会阻塞询问用户（y/N），确认后才执行。
    """

    web_interactive: bool = True
    confirm_interactive: bool = True

    _display_name = '执行命令'

    @property
    def name(self) -> str:
        return "shell_exec"

    @property
    def description(self) -> str:
        return (
            "在本机执行一条 Linux/POSIX Shell 命令（优先使用 Bash）并返回输出。"
            "**所有命令均需用户确认后才真正执行**：Web 端会弹出「允许 / 拒绝」"
            "确认卡片，命中危险模式（rm / mkfs / dd / shutdown / git clean 等"
            "不可逆或破坏性操作）时卡片会特别提示风险；CLI 端会阻塞询问。"
            "支持 sync（同步等待结果，默认）和 async（后台执行，返回 task_id，"
            "稍后用 shell_get_output 轮询）两种模式。"
            "可指定 timeout（同步超时秒数，默认 30）与 cwd（工作目录，"
            "默认使用本会话的工作目录）。"
            "请务必把 `question` 参数写成确认卡片上的问题文本，"
            "说明要执行的命令与风险，供用户判断是否放行。"
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "cmd": {
                "type": "string",
                "description": "要执行的 Linux/POSIX Shell 命令（优先使用 Bash 语法）",
            },
            "mode": {
                "type": "string",
                "enum": ["sync", "async"],
                "description": "执行模式：sync（默认）- 等待命令完成返回结果；async - 后台执行，立即返回 task_id",
            },
            "timeout": {
                "type": "number",
                "description": "同步模式的超时秒数，默认 30；async 模式忽略",
            },
            "cwd": {
                "type": "string",
                "description": "执行命令的工作目录，默认使用本会话的工作目录",
            },
            "question": {
                "type": "string",
                "description": "确认卡片上的问题文本（建议包含命令内容与风险说明，供用户判断是否允许）",
            },
        }

    def _do_exec(
        self,
        cmd: str,
        mode: str,
        timeout: int,
        cwd: str | None,
        result_consumer,
        conversation_id: str | None = None,
        subagent_id: str | None = None,
    ) -> dict:
        """用户确认后执行命令（跳过黑名单——已获人工授权）。"""
        if mode == "async":
            try:
                task_id = _launch_async(cmd, cwd, conversation_id, subagent_id)
                result_consumer(f"🔄 用户已确认，已在后台执行命令（task_id={task_id}）：{cmd}")
                return {"ok": True, "msg": "异步任务已启动", "task_id": task_id}
            except Exception as exc:
                emit('shell.task.failed', level='ERROR', operation='async', reason='launch', exc=exc)
                result_consumer("❌ 启动异步任务失败", False)
                return {"ok": False, "msg": str(exc), "output": ""}

        started = time.monotonic()
        try:
            output, exit_code = _run_sync(cmd, timeout, cwd)
            emit('shell.task.finished', operation='sync', exit_code=exit_code,
                 elapsed_ms=int((time.monotonic() - started) * 1000))
            output = _truncate_output(output)
            emoji = "✔" if exit_code == 0 else "⚠️"
            result_consumer(f"{emoji} 执行命令（用户已确认，exit_code={exit_code}）：{cmd}\n{output}")
            return {"ok": True, "msg": "命令执行完成", "output": output, "exit_code": exit_code}
        except subprocess.TimeoutExpired as exc:
            emit('shell.task.failed', level='WARNING', operation='sync', reason='timeout', exc=exc,
                 elapsed_ms=int((time.monotonic() - started) * 1000))
            result_consumer(f"⏱ 命令执行超时（{timeout}s）：{cmd}", False)
            return {"ok": False, "msg": f"命令执行超时（{timeout}s）", "output": ""}
        except Exception as exc:
            emit('shell.task.failed', level='ERROR', operation='sync', reason='execute', exc=exc,
                 elapsed_ms=int((time.monotonic() - started) * 1000))
            result_consumer("❌ 执行命令失败", False)
            return {"ok": False, "msg": str(exc), "output": ""}

    # ── confirm 段附加信息：命中黑名单 → danger 特别提示 ──
    def confirm_payload(self, t_args: dict[str, Any]) -> dict[str, Any]:
        """供引擎合并进 confirm 流段：危险命令带 `danger` 标记与原因。"""
        cmd = (t_args.get('cmd') or '').strip()
        if not cmd:
            return {'danger': False}
        blocked = _check_command_safe(cmd)
        if blocked is not None:
            label, matched = blocked
            return {
                'danger': True,
                'danger_reason': f'命中危险模式（{label}）：{matched}',
            }
        return {'danger': False}

    # ── CLI 直调：阻塞询问用户 ───────────────────────
    def execute(
        self,
        cmd: str,
        mode: str = "sync",
        timeout: int = 30,
        cwd: str | None = None,
        result_consumer=None,
        **kwargs,
    ) -> dict:
        result_consumer = result_consumer or noop_consumer
        if cwd is None:
            # 会话工作目录缺省（引擎以隐藏参数 __cwd__ 注入）
            cwd = kwargs.get('__cwd__')
        if not cmd or not cmd.strip():
            result_consumer("命令为空", False)
            return {"ok": False, "msg": "命令不能为空"}

        blocked = _check_command_safe(cmd)
        warn = "（[高危] 命中黑名单）" if blocked is not None else ""
        print(f"\n[!] 命令执行确认{warn}：{cmd}")
        answer = self.input()  # 终端阻塞询问
        if answer.strip().lower() not in ("y", "yes", "允许", "执行", "是"):
            result_consumer("🚫 用户拒绝执行命令", False)
            return {"ok": False, "msg": "用户拒绝执行该命令", "output": ""}
        return self._do_exec(
            cmd, mode, timeout, cwd, result_consumer,
            **_owner_context(kwargs),
        )

    # ── Web 挂起恢复：answer 为「允许」才执行 ─────────
    def resume_execute(
        self,
        answer: str,
        cmd: str,
        mode: str = "sync",
        timeout: int = 30,
        cwd: str | None = None,
        result_consumer=None,
        **kwargs,
    ) -> dict:
        """处理用户在确认卡片上的选择（约定 answer ∈ {'允许', '拒绝'}）。

        只有用户明确点击「允许」才放行；点击「拒绝」或收到无法识别的
        文本一律视为拒绝，避免误执行。
        """
        result_consumer = result_consumer or noop_consumer
        if cwd is None:
            # 会话工作目录缺省（引擎以隐藏参数 __cwd__ 注入）
            cwd = kwargs.get('__cwd__')
        ans = (answer or "").strip()
        if ans == "允许":
            return self._do_exec(
                cmd, mode, timeout, cwd, result_consumer,
                **_owner_context(kwargs, web=True),
            )
        result_consumer("🚫 用户拒绝执行命令", False)
        return {"ok": False, "msg": "用户拒绝了该命令，未执行", "output": ""}


# ============================================================
#  ShellGetOutputTool — 获取异步命令输出
# ============================================================

class ShellGetOutputTool(Tool):
    """获取之前用 async 模式执行的命令的结果。"""

    _display_name = '获取命令输出'
    # 只读取已存在异步任务的输出，不启动、不终止、不输入
    read_only = True
    # 任务表由 _state_lock 保护；wait 阻塞期间与同轮其他只读调用并发最有收益
    parallel_safe = True

    @property
    def name(self) -> str:
        return "shell_get_output"

    @property
    def description(self) -> str:
        return (
            "获取之前用 async 模式执行的 Shell 命令的输出。"
            "命令运行中也会返回已产生的输出（status=running）；"
            "完成后返回 status=done、输出与退出码，完成结果保留 10 分钟。"
            "返回值含 offset：下次传入 since=offset 只获取新增输出（增量读取）。"
            "可传 wait（秒，最大 30）阻塞等待直到出现新输出或命令结束，"
            "避免频繁空轮询。不传 since 时返回当前全部输出。"
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "task_id": {
                "type": "string",
                "description": "异步执行返回的 task_id",
            },
            "since": {
                "type": "integer",
                "description": "（可选）上次返回的 offset；只返回该偏移之后的新增输出",
            },
            "wait": {
                "type": "number",
                "description": "（可选）最长等待秒数（0~30）：直到有新输出或命令结束才返回",
            },
        }

    def execute(
        self,
        task_id: str,
        since: int | None = None,
        wait: float = 0,
        result_consumer=None,
        **kwargs,
    ) -> dict:
        result_consumer = result_consumer or noop_consumer
        _clean_expired_async()
        with _state_lock:
            task = _async_tasks.get(task_id)
            if task is not None and not _owns_task(
                task, **_owner_context(kwargs),
            ):
                task = None
        if task is None:
            result_consumer(f"❌ task_id {task_id} 无效或已过期", False)
            return {"ok": False, "msg": f"task_id {task_id} 无效或已过期"}

        # 参数规整
        try:
            since_val = None if since is None else max(0, int(since))
        except (TypeError, ValueError):
            since_val = None
        try:
            wait_s = max(0.0, min(float(wait or 0), float(MAX_WAIT_SECONDS)))
        except (TypeError, ValueError):
            wait_s = 0.0

        cmd = task["cmd"]
        buf: _OutputBuffer = task["buf"]

        # 可选阻塞等待：直到出现基线之后的新输出或任务结束
        if wait_s > 0 and not task.get("done"):
            baseline = since_val if since_val is not None else buf.total
            buf.wait_for_change(baseline, wait_s)  # done 先于 buf.close() 置位

        with _state_lock:
            done = bool(task.get("done"))
            exit_code = task.get("exit_code")
            final_output = task.get("output")

        if done and since_val is None and final_output is not None:
            # 无增量游标：返回完整最终输出（与旧行为一致）
            output = final_output
            offset = buf.total
        else:
            text, offset = buf.read_since(since_val or 0, final=done)
            output = _truncate_output(text)

        if not done:
            tip = output if output else "（暂无输出）"
            result_consumer(f"👀 命令仍在运行：{cmd}\n{tip}")
            return {
                "ok": True,
                "msg": "命令仍在运行",
                "status": "running",
                "output": output,
                "offset": offset,
            }

        if exit_code is None:
            exit_code = -1
        emoji = "✔" if exit_code == 0 else "⚠️"
        result_consumer(f"{emoji} 异步命令完成（exit_code={exit_code}）：{cmd}\n{output}")
        return {
            "ok": True,
            "msg": "命令已完成",
            "status": "done",
            "output": output,
            "offset": offset,
            "exit_code": exit_code,
        }


# ============================================================
#  ShellKillTool — 终止异步任务
# ============================================================

class ShellKillTool(Tool):
    """终止异步任务；不提供 task_id 时终止全部运行中的异步任务（**需用户确认**）。

    Web 环境（web_interactive=True + confirm_interactive=True）：不直接执行
    execute()，引擎会产出 `confirm` 流段，前端渲染「允许 / 拒绝」确认卡片，
    用户点击「允许」后由 resume_execute 真正终止。

    CLI 环境：execute() 会阻塞询问用户（y/N），确认后才终止。
    """

    web_interactive: bool = True
    confirm_interactive: bool = True

    _display_name = '终止任务'

    @property
    def name(self) -> str:
        return "shell_kill"

    @property
    def description(self) -> str:
        return (
            "终止正在运行的异步 Shell 任务（**需用户确认后才真正终止**："
            "Web 端弹出「允许 / 拒绝」确认卡片，CLI 端阻塞询问）。"
            "提供 task_id 时强制结束该任务并返回其最终输出；"
            "不提供 task_id 时终止所有仍在运行的异步任务。"
            "请务必把 `question` 参数写成确认卡片上的问题文本，"
            "说明要终止的任务与影响，供用户判断是否放行。"
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "task_id": {
                "type": "string",
                "description": "（可选）要终止的异步任务 task_id，留空则终止所有异步任务",
            },
            "question": {
                "type": "string",
                "description": "确认卡片上的问题文本（说明要终止的任务与影响，供用户判断是否允许）",
            },
        }

    def _do_kill(
        self, task_id: str | None, result_consumer,
        conversation_id=None, subagent_id=None,
    ) -> dict:
        """用户确认后真正终止当前 owner 的异步任务。"""
        if task_id:
            result = _kill_async_task(task_id, conversation_id, subagent_id)
            if not result["found"]:
                result_consumer(f"❌ task_id {task_id} 无效或已过期", False)
                return {"ok": False, "msg": f"task_id {task_id} 无效或已过期"}
            if result.get('protected'):
                result_consumer(result['msg'], False)
                return {'ok': False, 'msg': result['msg']}
            cmd = result["cmd"]
            output = result["output"]
            exit_code = result["exit_code"]
            emoji = "✔" if exit_code == 0 else "⚠️"
            result_consumer(
                f"🛑 已终止异步任务\n命令：{cmd}\nexit_code={exit_code}\n\n{output}"
            )
            return {
                "ok": True,
                "msg": "异步任务已终止",
                "cmd": cmd,
                "output": output,
                "exit_code": exit_code,
            }

        count = _kill_all_async(conversation_id, subagent_id)
        if count:
            result_consumer(f"🛑 已终止 {count} 个异步任务")
        else:
            result_consumer("没有正在运行的异步任务")
        return {"ok": True, "msg": f"已终止 {count} 个异步任务"}

    # ── CLI 直调：阻塞询问用户 ───────────────────────
    def execute(self, task_id: str | None = None, result_consumer=None, **kwargs) -> dict:
        result_consumer = result_consumer or noop_consumer
        target = task_id or "全部运行中的异步任务"
        print(f"\n[!] 终止任务确认：{target}")
        answer = self.input()  # 终端阻塞询问
        if answer.strip().lower() not in ("y", "yes", "允许", "执行", "是"):
            result_consumer("🚫 用户拒绝终止任务", False)
            return {"ok": False, "msg": "用户拒绝终止任务，未执行"}
        return self._do_kill(
            task_id, result_consumer,
            **_owner_context(kwargs),
        )

    # ── Web 挂起恢复：answer 为「允许」才执行 ─────────
    def resume_execute(self, answer, task_id: str | None = None, result_consumer=None, **kwargs) -> dict:
        """处理用户在确认卡片上的选择（约定 answer ∈ {'允许', '拒绝'}）。"""
        result_consumer = result_consumer or noop_consumer
        ans = (answer or "").strip()
        if ans == "允许":
            return self._do_kill(
                task_id, result_consumer,
                **_owner_context(kwargs, web=True),
            )
        result_consumer("🚫 用户拒绝终止任务", False)
        return {"ok": False, "msg": "用户拒绝终止任务，未执行"}


# ============================================================
#  ShellSendInputTool — 向异步进程发送 stdin
# ============================================================

class ShellSendInputTool(Tool):
    """向正在运行的异步命令的 stdin 发送输入（如 y/n、密码、文本等，**需用户确认**）。

    Web 环境（web_interactive=True + confirm_interactive=True）：不直接执行
    execute()，引擎会产出 `confirm` 流段，前端渲染「允许 / 拒绝」确认卡片，
    用户点击「允许」后由 resume_execute 真正发送。

    CLI 环境：execute() 会阻塞询问用户（y/N），确认后才发送。
    """

    web_interactive: bool = True
    confirm_interactive: bool = True

    _display_name = '发送输入'

    @property
    def name(self) -> str:
        return "shell_send_input"

    @property
    def description(self) -> str:
        return (
            "向正在运行的异步 Shell 命令的 stdin 发送输入文本（**需用户确认后"
            "才真正发送**：Web 端弹出「允许 / 拒绝」确认卡片，CLI 端阻塞询问）。"
            "用于交互式命令（如需要输入 y/n 确认、回答提示等）。"
            "发送后输入文本会自动追加换行；可指定 close_stdin=True 关闭输入流（EOF）。"
            "请务必把 `question` 参数写成确认卡片上的问题文本，"
            "说明要发送的输入内容与目标任务，供用户判断是否放行。"
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "task_id": {
                "type": "string",
                "description": "异步任务执行时返回的 task_id",
            },
            "input_text": {
                "type": "string",
                "description": "要发送到进程 stdin 的文本（自动在末尾添加换行）",
            },
            "close_stdin": {
                "type": "boolean",
                "description": "发送后是否关闭 stdin 流（用于标记输入结束，如 EOF）",
            },
            "question": {
                "type": "string",
                "description": "确认卡片上的问题文本（说明要发送的输入与目标任务，供用户判断是否允许）",
            },
        }

    def _do_send_input(
        self,
        task_id: str,
        input_text: str,
        close_stdin: bool,
        result_consumer,
        conversation_id=None,
        subagent_id=None,
    ) -> dict:
        """用户确认后真正向当前 owner 的异步进程发送 stdin。"""
        with _state_lock:
            task = _async_tasks.get(task_id)
            if task is not None and not _owns_task(task, conversation_id, subagent_id):
                task = None
        if task is None:
            result_consumer("❌ task_id 无效或已过期", False)
            return {"ok": False, "msg": f"task_id {task_id} 无效或已过期"}

        if task.get("done"):
            result_consumer("❌ 命令已结束，无法再发送输入", False)
            return {"ok": False, "msg": "命令已结束，无法发送输入"}

        proc: subprocess.Popen | None = task.get("proc")
        if proc is None or proc.poll() is not None:
            result_consumer("❌ 进程已退出，无法发送输入", False)
            return {"ok": False, "msg": "进程已退出，无法发送输入"}

        stdin = proc.stdin
        if stdin is None:
            result_consumer("❌ stdin 流不可用", False)
            return {"ok": False, "msg": "stdin 流不可用"}

        try:
            stdin.write((input_text + "\n").encode("utf-8"))
            stdin.flush()
            if close_stdin:
                stdin.close()
            result_consumer(f"⌨️ 键入文本：{input_text}")
            return {"ok": True, "msg": "输入已发送"}
        except (BrokenPipeError, OSError) as exc:
            emit('shell.stdin.failed', level='WARNING', task_id=task_id, reason='io', exc=exc)
            result_consumer("❌ 发送输入失败：进程可能已关闭 stdin", False)
            return {"ok": False, "msg": f"发送输入失败: {exc}"}
        except Exception as exc:
            emit('shell.stdin.failed', level='ERROR', task_id=task_id, reason='write', exc=exc)
            result_consumer(f"❌ 发送输入异常：{exc}", False)
            return {"ok": False, "msg": str(exc)}

    # ── CLI 直调：阻塞询问用户 ───────────────────────
    def execute(
        self,
        task_id: str,
        input_text: str,
        close_stdin: bool = False,
        result_consumer=None,
        **kwargs,
    ) -> dict:
        result_consumer = result_consumer or noop_consumer
        print(f"\n[!] 发送输入确认：向任务 {task_id} 发送「{input_text}」")
        answer = self.input()  # 终端阻塞询问
        if answer.strip().lower() not in ("y", "yes", "允许", "执行", "是"):
            result_consumer("🚫 用户拒绝发送输入", False)
            return {"ok": False, "msg": "用户拒绝发送输入，未执行"}
        return self._do_send_input(
            task_id, input_text, close_stdin, result_consumer,
            **_owner_context(kwargs),
        )

    # ── Web 挂起恢复：answer 为「允许」才执行 ─────────
    def resume_execute(
        self,
        answer,
        task_id: str,
        input_text: str,
        close_stdin: bool = False,
        result_consumer=None,
        **kwargs,
    ) -> dict:
        """处理用户在确认卡片上的选择（约定 answer ∈ {'允许', '拒绝'}）。"""
        result_consumer = result_consumer or noop_consumer
        ans = (answer or "").strip()
        if ans == "允许":
            return self._do_send_input(
                task_id, input_text, close_stdin, result_consumer,
                **_owner_context(kwargs, web=True),
            )
        result_consumer("🚫 用户拒绝发送输入", False)
        return {"ok": False, "msg": "用户拒绝发送输入，未执行"}
