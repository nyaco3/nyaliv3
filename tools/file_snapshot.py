"""文本工具的文件快照与原子写入；不依赖服务、数据库或会话状态。

revision 是完整原始字节的 SHA-256（包括 BOM 和换行），不是 mtime。
条带锁协调本进程的 edit_file 调用；外部编辑器不受此锁约束，因此写前还要
复核内容和文件身份。它不是面向任意外部写入者的文件系统 CAS。
"""
from __future__ import annotations

import codecs
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import io
import os
import stat
import tempfile
import threading

CHUNK = 65536
_LOCKS = tuple(threading.RLock() for _ in range(64))


class SnapshotChanged(ValueError):
    pass


def canonical_path(path: str) -> str:
    # 真实 I/O 路径不能折叠大小写；也不能在解析链接前词法折叠 ..。
    return os.path.realpath(path, strict=True)


def file_lock(target: str):
    # target 已解析；只在锁键上折叠大小写，碰撞至多导致串行等待。
    return _LOCKS[hash(os.path.normcase(target)) % len(_LOCKS)]


def revision_for(data: bytes) -> str:
    return 'sha256:' + hashlib.sha256(data).hexdigest()


def _signature(value):
    # Windows 实测：fstat 的 ctime 可为变更时间，而路径 stat 的 ctime 为创建时间，
    # 二者不能横向比较。内容版本仍以 SHA-256 为准，不用时间戳替代哈希。
    common = (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_mode)
    return common if os.name == 'nt' else common + (value.st_ctime_ns,)


class _DigestReader(io.RawIOBase):
    def __init__(self, raw):
        super().__init__()
        self.raw = raw
        self.digest = hashlib.sha256()

    def readable(self):
        return True

    def readinto(self, buffer):
        size = self.raw.readinto(buffer)
        if size:
            self.digest.update(memoryview(buffer)[:size])
        return size

    def fileno(self):
        return self.raw.fileno()

    def close(self):
        try:
            if not self.closed:
                self.raw.close()
        finally:
            super().close()


class NumberedSource:
    def __init__(self, path, raw, encoding):
        self.path = path
        self.raw = raw
        self.before = os.fstat(raw.fileno())
        prefix = raw.read(4)
        raw.seek(0)
        codec, bom = _encoding_layout(prefix, encoding)
        self.reader = _DigestReader(raw)
        if bom:
            # BOM 参与原始字节哈希，但不作为第一行正文显示，和编辑快照保持一致。
            self.reader.read(len(bom))
        self.text = io.TextIOWrapper(io.BufferedReader(self.reader), encoding=codec, newline=None)

    def revision(self):
        # 正常分页读取已经扫描到了 EOF；即使调用者没扫描完，也不能把部分哈希当版本。
        while self.text.read(CHUNK):
            pass
        after = os.fstat(self.raw.fileno())
        current = os.stat(self.path)
        if (_signature(self.before) != _signature(after)
                or _signature(after) != _signature(current)):
            raise SnapshotChanged('读取期间文件发生变化，请重新读取。')
        return 'sha256:' + self.reader.digest.hexdigest()


@contextmanager
def numbered_source(path: str, encoding: str):
    target = canonical_path(path)
    with file_lock(target):
        if not stat.S_ISREG(os.stat(target).st_mode):
            raise ValueError('目标不是普通文件。')
        with open(target, 'rb', buffering=0) as raw:
            source = NumberedSource(target, raw, encoding)
            try:
                yield source
            finally:
                source.text.close()


def _encoding_layout(raw: bytes, encoding: str):
    codec = codecs.lookup(encoding).name
    # 长 BOM 必须先判断，UTF-32 LE 的开头同时也是 UTF-16 LE BOM。
    for bom, family, endian in (
        (codecs.BOM_UTF32_LE, 'utf-32', 'utf-32-le'),
        (codecs.BOM_UTF32_BE, 'utf-32', 'utf-32-be'),
        (codecs.BOM_UTF16_LE, 'utf-16', 'utf-16-le'),
        (codecs.BOM_UTF16_BE, 'utf-16', 'utf-16-be'),
    ):
        if raw.startswith(bom) and codec in (family, family + '-le', family + '-be'):
            if codec not in (family, endian):
                raise ValueError('文件 BOM 与指定 encoding 不一致。')
            return endian, bom
    if codec in ('utf-8', 'utf-8-sig'):
        bom = codecs.BOM_UTF8 if raw.startswith(codecs.BOM_UTF8) else b''
        return 'utf-8', bom
    return codec, b''


def decode_preserving_bom(raw: bytes, encoding: str):
    codec, bom = _encoding_layout(raw, encoding)
    return raw[len(bom):].decode(codec), codec, bom


@dataclass(frozen=True)
class FileSnapshot:
    path: str
    raw: bytes
    text: str
    codec: str
    bom: bytes
    signature: tuple
    mode: int
    links: int

    @property
    def revision(self):
        return revision_for(self.raw)


def load_snapshot(target: str, encoding: str) -> FileSnapshot:
    with open(target, 'rb') as f:
        before = os.fstat(f.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError('目标不是普通文件。')
        raw = f.read()
        after = os.fstat(f.fileno())
    if _signature(before) != _signature(after) or _signature(after) != _signature(os.stat(target)):
        raise SnapshotChanged('读取期间文件发生变化，请重新读取。')
    text, codec, bom = decode_preserving_bom(raw, encoding)
    return FileSnapshot(target, raw, text, codec, bom, _signature(after),
                        stat.S_IMODE(after.st_mode), after.st_nlink)


def _verify_unchanged(snapshot: FileSnapshot):
    with open(snapshot.path, 'rb') as f:
        before = os.fstat(f.fileno())
        if _signature(before) != snapshot.signature:
            raise SnapshotChanged('文件版本已变化，未写入；请重新读取。')
        digest = hashlib.sha256()
        while True:
            chunk = f.read(CHUNK)
            if not chunk:
                break
            digest.update(chunk)
        after = os.fstat(f.fileno())
    if (_signature(after) != snapshot.signature
            or _signature(os.stat(snapshot.path)) != snapshot.signature
            or 'sha256:' + digest.hexdigest() != snapshot.revision):
        raise SnapshotChanged('文件版本已变化，未写入；请重新读取。')


def _replace_file(source: str, target: str):
    if os.name == 'nt':
        # ReplaceFileW 合并并保留目标的 DACL/创建时间/备用流等元数据。
        # 不设置 IGNORE_MERGE_ERRORS，也不失败后退回丢失 ACL 的 os.replace。
        import ctypes
        from ctypes import wintypes
        replace = ctypes.WinDLL('kernel32', use_last_error=True).ReplaceFileW
        replace.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
                            wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID]
        replace.restype = wintypes.BOOL
        if not replace(target, source, None, 0, None, None):
            raise ctypes.WinError(ctypes.get_last_error())
    else:
        os.replace(source, target)


def _preserve_posix_permissions(snapshot: FileSnapshot, temp: str):
    original = os.stat(snapshot.path)
    replacement = os.stat(temp)
    if (original.st_uid, original.st_gid) != (replacement.st_uid, replacement.st_gid):
        os.chown(temp, original.st_uid, original.st_gid)
    os.chmod(temp, snapshot.mode)
    # ACL 通常由扩展属性携带；不静默忽略复制失败。
    if hasattr(os, 'listxattr'):
        wanted = {key: os.getxattr(snapshot.path, key) for key in os.listxattr(snapshot.path)}
        for key in os.listxattr(temp):
            if key not in wanted:
                os.removexattr(temp, key)
        for key, value in wanted.items():
            os.setxattr(temp, key, value)
        if any(os.getxattr(temp, key) != value for key, value in wanted.items()):
            raise PermissionError('无法保留文件扩展权限，拒绝替换。')


def atomic_replace(snapshot: FileSnapshot, text: str) -> str:
    """校验后替换实际文件；失败清理本次临时文件，不触碰其他临时文件。"""
    data = snapshot.bom + text.encode(snapshot.codec)
    if data == snapshot.raw:
        _verify_unchanged(snapshot)
        return snapshot.revision
    # os.replace 会拆开硬链接关系；拒绝而不是静默改变其原有语义。
    if snapshot.links > 1:
        raise ValueError('文件有多个硬链接，拒绝原子替换；请先明确硬链接处理方式。')
    if not snapshot.mode & stat.S_IWUSR:
        raise PermissionError('文件为只读，未修改。')
    fd, temp = tempfile.mkstemp(prefix='.nyaliv3-edit-', suffix='.tmp',
                                dir=os.path.dirname(snapshot.path))
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if os.name != 'nt':
            _preserve_posix_permissions(snapshot, temp)
        _verify_unchanged(snapshot)
        _replace_file(temp, snapshot.path)
        return revision_for(data)
    finally:
        if os.path.exists(temp):
            # 只操作本次创建的临时文件；失败清理不能被只读位阻塞。
            os.chmod(temp, stat.S_IRUSR | stat.S_IWUSR)
            os.unlink(temp)
