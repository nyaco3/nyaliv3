"""会话附件授权索引。路径选择仅在此处授权，聊天接口只接受会话内 ID。"""
from __future__ import annotations
import mimetypes
import ntpath
import os
import re
import stat
import uuid
from copy import deepcopy
from pathlib import Path

from artifacts import _load_artifact, _sniff_mime, store_image_artifact
from data_dir import data_dir_name

MAX_FILE = 20 * 1024 * 1024
MAX_BATCH = 50 * 1024 * 1024
MAX_FILES = 10
INLINE_LIMIT = 32 * 1024
NAMESPACE = 'attachments'


class AttachmentError(ValueError):
    pass


def local_path(value):
    if (not isinstance(value, str) or not value or len(value) > 4096
            or not os.path.isabs(value) or value.startswith(('\\\\', '//'))
            or '://' in value or '\x00' in value):
        raise AttachmentError('必须选择本机绝对文件路径；不支持网络路径或 URL')
    path = Path(value).resolve()
    if str(path).startswith(('\\\\', '//')):
        raise AttachmentError('不支持网络路径')
    return path


def public_attachment(item, cid):
    result = {key: item[key] for key in ('id', 'name', 'path', 'size', 'mime', 'is_image', 'inline')}
    if item['is_image']:
        result['preview_url'] = f'/api/conversations/{cid}/attachments/{item["id"]}/preview'
    return result


def _describe(path, name, cwd, aid):
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise AttachmentError('附件必须是普通文件')
    with path.open('rb') as source:
        head = source.read(INLINE_LIMIT + 1)
    mime = _sniff_mime(head) or mimetypes.guess_type(name)[0] or 'application/octet-stream'
    item = {'id': aid, 'name': name, 'path': str(path), 'size': info.st_size,
            'mime': mime, 'is_image': False, 'inline': False}
    if mime.startswith('image/'):
        if info.st_size > MAX_FILE:
            raise AttachmentError('图片附件超过 20 MiB')
        from PIL import Image
        try:
            with Image.open(path) as image:
                image.verify()
        except Exception as exc:
            raise AttachmentError('图片格式无效或不受支持') from exc
        item['image'] = store_image_artifact(str(path), cwd=cwd)
        item['mime'] = item['image']['mime_type']
        item['is_image'] = True
    elif info.st_size <= INLINE_LIMIT and len(head) <= INLINE_LIMIT:
        try:
            text = head.decode('utf-8-sig')
        except UnicodeDecodeError:
            text = None
        if text is not None and not any(ord(c) < 32 and c not in '\n\r\t' for c in text):
            item['inline'] = True
            item['content'] = text
    return item


def register_attachments(store, conv, *, uploads=None, paths=None):
    cid = conv['id']
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', cid):
        raise AttachmentError('会话 ID 无效')
    source = uploads if uploads is not None else paths
    if not isinstance(source, list) or not 1 <= len(source) <= MAX_FILES:
        raise AttachmentError('一次必须选择 1～10 个附件')
    cwd = str(Path(conv.get('cwd') or Path.cwd()).resolve())
    total, prepared = 0, []
    # 先检查全部输入大小；索引在完整验证后才发布。失败也不删除任何已引用文件。
    for entry in source:
        aid = uuid.uuid4().hex
        if uploads is not None:
            name = ntpath.basename(str(entry.filename or '')).strip()
            if not name or name in ('.', '..'):
                raise AttachmentError('附件文件名无效')
            data = entry.stream.read(MAX_FILE + 1)
            if len(data) > MAX_FILE:
                raise AttachmentError('单个上传附件不能超过 20 MiB')
            total += len(data)
            if total > MAX_BATCH:
                raise AttachmentError('附件批次不能超过 50 MiB')
            prepared.append((aid, name, data, None))
        else:
            path = local_path(entry)
            if not path.is_file() or not stat.S_ISREG(path.stat().st_mode):
                raise AttachmentError(f'文件不存在或不是普通文件：{path}')
            total += path.stat().st_size
            if total > MAX_BATCH:
                raise AttachmentError('附件批次不能超过 50 MiB')
            prepared.append((aid, path.name, None, path))
    items = []
    for aid, name, data, path in prepared:
        if path is None:
            folder = Path(cwd) / data_dir_name() / 'attachments' / 'tmp' / cid
            folder.mkdir(parents=True, exist_ok=True)
            # 原文件名只用于显示，磁盘名称由服务端产生，避免穿越/设备名/覆盖。
            suffix = Path(name).suffix[:16]
            suffix = suffix if re.fullmatch(r'\.[A-Za-z0-9]+', suffix) else ''
            path = folder / (aid + suffix)
            with path.open('xb') as target:
                target.write(data)
        items.append(_describe(path, name, cwd, aid))
    if sum(item['size'] for item in items) > MAX_BATCH:
        raise AttachmentError('附件在读取期间变化，批次超过 50 MiB')
    for item in items:
        store.set_state(cid, NAMESPACE, item['id'], item)
    return [public_attachment(item, cid) for item in items]


def resolve_attachments(store, cid, ids):
    if not isinstance(ids, list) or len(ids) > MAX_FILES or any(not isinstance(aid, str) for aid in ids):
        raise AttachmentError('attachment_ids 必须是最多 10 个 ID 的数组')
    files, images = [], []
    for aid in dict.fromkeys(ids):
        item = store.get_state(cid, NAMESPACE, aid) if store is not None and cid else None
        if not isinstance(item, dict) or item.get('id') != aid:
            raise AttachmentError(f'附件未在本会话授权：{aid}')
        file = deepcopy(item)
        image = file.pop('image', None)
        if image:
            _load_artifact(image)  # 失效图片在接受回合之前明确报错，不静默吞图。
            images.append(image)
        files.append(file)
    return files, images


def preview_path(store, cid, aid):
    item = store.get_state(cid, NAMESPACE, aid)
    if not isinstance(item, dict) or not item.get('image'):
        raise AttachmentError('图片附件未授权或不存在')
    path, _data, mime = _load_artifact(item['image'])
    return path, mime
