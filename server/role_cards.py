"""角色目录快照和 .nyrole v1。目录操作由调用方持有 asset_lock。"""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import tempfile
from uuid import uuid4
import zipfile
import zlib

SECTIONS = ('self_identity', 'capability', 'behavior', 'chat_rules', 'boundaries', 'output_format')
META = ('display_name', 'description', 'tools', 'flags')
_LIMITS = {'role.json': 64 * 1024, **{f'{s}.md': 96000 for s in SECTIONS}}
MAX_CARD_BYTES = 1024 * 1024


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('角色 JSON 字段重复')
        result[key] = value
    return result


def _encode(fields, **meta):
    manifest = {'version': 1, **meta, **{k: fields[k] for k in META if k in fields}}
    files = {'role.json': json.dumps(manifest, ensure_ascii=False, indent=2).encode()}
    files.update({f'{s}.md': fields.get(s, '').encode() for s in SECTIONS})
    if any(len(data) > _LIMITS[name] for name, data in files.items()):
        raise ValueError('角色文件过大')
    return files


def _decode(files, key=None):
    try:
        fields = json.loads(files['role.json'].decode(), object_pairs_hook=_unique)
    except (ValueError, RecursionError) as exc:
        raise ValueError('角色 JSON 损坏') from exc
    if not isinstance(fields, dict) or type(fields.get('version')) is not int or fields.pop('version') != 1:
        raise ValueError('角色版本无效')
    sections = SECTIONS
    if key is None:
        if fields.keys() != set(META):
            raise ValueError('角色卡元数据字段不完整或包含非法字段')
    else:
        if fields.pop('key', None) != key:
            raise ValueError('角色 ID 与目录不符')
        sections = fields.pop('sections', None)
        if (not isinstance(sections, list) or not all(s in SECTIONS for s in sections)
                or len(set(sections)) != len(sections) or fields.keys() - {*META, 'archived'}
                or type(fields.get('archived')) is not bool):
            raise ValueError('角色覆盖元数据错误')
    for s in SECTIONS:
        text = files[f'{s}.md'].decode()
        if s in sections or text:
            fields[s] = text
    return fields


def pack_card(fields: dict) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in _encode(fields).items():
            archive.writestr(name, data)
    return stream.getvalue()


def unpack_card(data: bytes) -> dict:
    if not isinstance(data, bytes) or len(data) > MAX_CARD_BYTES or not data.startswith(b'PK\x03\x04'):
        raise ValueError('角色卡必须为不超过 1 MiB 的 ZIP')
    # v1 不支持 ZIP64、分卷或归档注释；在 ZipFile 分配条目对象前限制中央目录。
    if len(data) < 22:
        raise ValueError('角色卡截断')
    magic, disk, start, count, total, size, offset, comment = struct.unpack('<4s4H2IH', data[-22:])
    if (magic != b'PK\x05\x06' or disk or start or comment or count != total
            or total != len(_LIMITS) or size > 8192 or offset + size != len(data) - 22):
        raise ValueError('角色卡 ZIP 目录无效')
    files = {}
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) != len(_LIMITS):
                raise ValueError('角色卡文件数量错误')
            for entry in entries:
                name = entry.orig_filename
                if (name not in _LIMITS or name in files or name != entry.filename
                        or entry.file_size > _LIMITS[name] or entry.compress_size > len(data)
                        or entry.flag_bits & ~0x806 or entry.external_attr & 0x10
                        or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG)
                        or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
                    raise ValueError('角色卡存在非法条目')
                with archive.open(entry) as fp:
                    content = fp.read(_LIMITS[name] + 1)
                if len(content) != entry.file_size:
                    raise ValueError('角色卡文件长度错误')
                files[name] = content
    except (zipfile.BadZipFile, RuntimeError, EOFError, OSError, zlib.error, UnicodeError,
            struct.error, OverflowError) as exc:
        raise ValueError('角色卡 ZIP 损坏或格式不支持') from exc
    return _decode(files)


def _check_key(key):
    if (not re.fullmatch('[a-z0-9_-]{1,100}', key)
            or re.fullmatch('con|prn|aux|nul|com[0-9]|lpt[0-9]', key)):
        raise ValueError('非法角色目录名')


def _check_path(path: Path, *, directory=True):
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if (not expected(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or (not directory and info.st_nlink != 1)):
        raise ValueError('不安全的角色文件类型')


def _read_folder(folder, key):
    _check_path(folder)
    if {p.name for p in folder.iterdir()} != _LIMITS.keys():
        raise ValueError('角色目录不完整或包含额外文件')
    files = {}
    for name, limit in _LIMITS.items():
        path = folder / name
        _check_path(path, directory=False)
        with path.open('rb') as fp:
            files[name] = fp.read(limit + 1)
        if len(files[name]) > limit:
            raise ValueError('角色文件过大')
    return _decode(files, key)


def _discard(folder: Path) -> None:
    # 清理中断也不能让半删的目录被当作可恢复的旧版本。
    trash = folder.with_name(f'.trash-{uuid4().hex}')
    folder.rename(trash)
    shutil.rmtree(trash, ignore_errors=True)


def read_roles(root: Path) -> dict:
    base = root / 'roles'
    base.mkdir(exist_ok=True)
    _check_path(base)
    # 两次 rename 之间进程退出时，旧快照仍是已提交版本。
    for backup in base.glob('.old-*'):
        key = backup.name[5:]
        _check_key(key)
        _read_folder(backup, key)
        target = base / key
        if not os.path.lexists(target):
            backup.rename(target)
        else:
            _read_folder(target, key)
            _discard(backup)
    roles = {}
    for folder in base.iterdir():
        if folder.name.startswith('.'):
            continue
        _check_key(folder.name)
        roles[folder.name] = _read_folder(folder, folder.name)
    return roles


def write_role(root: Path, key: str, patch: dict) -> None:
    """先写完整快照，再在锁内切换目录；reset 只需一次重命名。"""
    _check_key(key)
    base = root / 'roles'
    target = base / key
    if not patch:
        _discard(target)
        return
    files = _encode(patch, key=key, archived=patch.get('archived', False),
                    sections=[s for s in SECTIONS if s in patch])
    backup = base / f'.old-{key}'
    stage = Path(tempfile.mkdtemp(prefix='.new-', dir=base))
    try:
        for name, data in files.items():
            with (stage / name).open('xb') as fp:
                fp.write(data)
                fp.flush()
                os.fsync(fp.fileno())
        if target.exists():
            target.rename(backup)
        try:
            stage.rename(target)
        except OSError:
            if backup.exists():
                backup.rename(target)
            raise
        if backup.exists():
            _discard(backup)
    finally:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)
