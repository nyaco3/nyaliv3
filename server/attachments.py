"""会话附件授权索引。路径选择仅在此处授权，聊天接口只接受会话内 ID。"""
from __future__ import annotations
import hashlib
import mimetypes
import ntpath
import os
import re
import stat
import uuid
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path

from artifacts import _load_artifact, _sniff_mime, store_image_artifact
from data_dir import data_dir_name
from observability import emit

MAX_FILE = 20 * 1024 * 1024
MAX_BATCH = 50 * 1024 * 1024
MAX_FILES = 10
INLINE_LIMIT = 32 * 1024
NAMESPACE = 'attachments'

# 无转码器：只登记可直接传递的容器格式，不把无采样参数的裸 PCM 当作音频。
_MEDIA_EXTENSIONS = {
    '.wav': ('audio', 'audio/wav'), '.wave': ('audio', 'audio/wav'),
    '.mp3': ('audio', 'audio/mpeg'), '.m4a': ('audio', 'audio/mp4'),
    '.mp4a': ('audio', 'audio/mp4'),
    '.weba': ('audio', 'audio/webm'), '.ogg': ('audio', 'audio/ogg'),
    '.oga': ('audio', 'audio/ogg'), '.opus': ('audio', 'audio/ogg'),
    '.mp4': ('video', 'video/mp4'), '.m4v': ('video', 'video/mp4'),
    '.mov': ('video', 'video/quicktime'), '.webm': ('video', 'video/webm'),
    '.ogv': ('video', 'video/ogg'), '.mpeg': ('video', 'video/mpeg'),
    '.mpg': ('video', 'video/mpeg'), '.avi': ('video', 'video/x-msvideo'),
    '.mkv': ('video', 'video/x-matroska'),
}


class AttachmentError(ValueError):
    pass


@contextmanager
def _attachment_errors(operation):
    """只诊断失败，保留调用方原有的异常和 HTTP 错误处理。"""
    try:
        yield
    except Exception as exc:
        if isinstance(exc, AttachmentError):
            reason = 'validation'
        elif isinstance(exc, OSError):
            reason = 'io'
        else:
            reason = 'internal'
        emit('attachment.failed', level='ERROR' if reason == 'internal' else 'WARNING',
             operation=operation, reason=reason, exc=exc)
        raise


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
    if item.get('media_kind'):
        result['media_kind'] = item['media_kind']
    if item['is_image']:
        result['preview_url'] = f'/api/conversations/{cid}/attachments/{item["id"]}/preview'
    return result


def _matches_container(mime, head):
    """仅校验容器签名，避免将伪装扩展名的任意文件作为媒体上传。"""
    if mime == 'audio/wav' or mime == 'video/x-msvideo':
        tag = b'WAVE' if mime == 'audio/wav' else b'AVI '
        return head[:4] in (b'RIFF', b'RF64') and head[8:12] == tag
    if mime == 'audio/mpeg':
        return head.startswith(b'ID3') or (len(head) > 1 and head[0] == 255 and head[1] & 224 == 224)
    if mime in ('audio/mp4', 'video/mp4', 'video/quicktime'):
        return head[4:8] in (b'ftyp', b'moov', b'mdat', b'wide', b'free')
    if mime in ('audio/ogg', 'video/ogg'):
        return head.startswith(b'OggS')
    if mime == 'video/mpeg':
        return head.startswith((b'\x00\x00\x01\xba', b'\x00\x00\x01\xb3'))
    return mime in ('audio/webm', 'video/webm', 'video/x-matroska') and head.startswith(b'\x1aE\xdf\xa3')


def _describe(path, name, cwd, aid):
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise AttachmentError('附件必须是普通文件')
    with path.open('rb') as source:
        head = source.read(INLINE_LIMIT + 1)
    mime = _sniff_mime(head) or mimetypes.guess_type(name)[0] or 'application/octet-stream'
    item = {'id': aid, 'name': name, 'path': str(path), 'size': info.st_size,
            'mime': mime, 'is_image': False, 'inline': False}
    media = _MEDIA_EXTENSIONS.get(Path(name).suffix.lower())
    # WebM 的 .webm 也可能是纯音频；优先识别头部中的音频轨道声明。
    if (Path(name).suffix.lower() == '.webm' and head.startswith(b'\x1aE\xdf\xa3')
            and b'A_' in head and b'V_' not in head):
        media = ('audio', 'audio/webm')
    if media and not _sniff_mime(head):
        if not _matches_container(media[1], head):
            raise AttachmentError('媒体附件为空或容器格式与扩展名不匹配')
        if info.st_size > MAX_BATCH:
            raise AttachmentError('媒体附件超过 50 MiB')
        with path.open('rb') as source:
            data = source.read(MAX_BATCH + 1)
        if len(data) != info.st_size or len(data) > MAX_BATCH:
            raise AttachmentError('媒体附件在读取期间发生变化')
        item.update(media_kind=media[0], mime=media[1], sha256=hashlib.sha256(data).hexdigest())
    elif mime.startswith('image/'):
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


@_attachment_errors('register')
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
        items.append(_describe(path.resolve(), name, cwd, aid))
    if sum(item['size'] for item in items) > MAX_BATCH:
        raise AttachmentError('附件在读取期间变化，批次超过 50 MiB')
    for item in items:
        store.set_state(cid, NAMESPACE, item['id'], item)
    result = [public_attachment(item, cid) for item in items]
    emit('attachment.registered', kind='upload' if uploads is not None else 'local',
         count=len(items), size_bytes=sum(item['size'] for item in items))
    return result


@_attachment_errors('resolve')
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


@_attachment_errors('read_media')
def read_media(store, cid, aid, kind):
    """只从当前会话授权索引读取与注册时快照一致的媒体字节。"""
    if (store is None or not isinstance(cid, str) or not cid
            or not isinstance(aid, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', aid)
            or kind not in ('audio', 'video')):
        raise AttachmentError('媒体附件授权参数无效')
    item = store.get_state(cid, NAMESPACE, aid)
    if not isinstance(item, dict) or item.get('id') != aid:
        raise AttachmentError('媒体附件未在本会话授权')
    if item.get('media_kind') != kind or not str(item.get('mime', '')).startswith(kind + '/'):
        raise AttachmentError('媒体附件类型不匹配或未标记')
    size, digest = item.get('size'), item.get('sha256')
    if (type(size) is not int or not 0 <= size <= MAX_BATCH
            or not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)):
        raise AttachmentError('媒体附件快照无效')
    try:
        raw_path = item.get('path')
        path = local_path(raw_path)
        if os.path.normcase(str(path)) != os.path.normcase(raw_path):
            raise AttachmentError('媒体附件路径已改变')
        with path.open('rb') as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                raise AttachmentError('媒体附件大小或文件类型已改变')
            data = source.read(size + 1)
        if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
            raise AttachmentError('媒体附件内容已改变')
    except (OSError, ValueError, TypeError) as exc:
        if isinstance(exc, AttachmentError):
            raise
        raise AttachmentError('媒体附件不可读取或路径无效') from exc
    return deepcopy(item), data


@_attachment_errors('preview')
def preview_path(store, cid, aid):
    item = store.get_state(cid, NAMESPACE, aid)
    if not isinstance(item, dict) or not item.get('image'):
        raise AttachmentError('图片附件未授权或不存在')
    path, _data, mime = _load_artifact(item['image'])
    return path, mime
