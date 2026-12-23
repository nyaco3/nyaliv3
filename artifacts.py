"""会话工作目录下的图片 Artifact 存储。"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import mimetypes
import os
import socket
import uuid
from functools import wraps
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urljoin, urlparse

import requests

from data_dir import data_dir_name, is_valid_data_dir
from observability import emit, network_call

MAX_IMAGE_BYTES = 20 * 1024 * 1024
_GENERATED_FORMATS = {
    'png': ('image/png', '.png'),
    'jpeg': ('image/jpeg', '.jpg'),
    'jpg': ('image/jpeg', '.jpg'),
    'webp': ('image/webp', '.webp'),
}
_REDIRECT_CODES = {301, 302, 303, 307, 308}
# 文件扩展名 / Content-Type 都可能与真实内容不符（如 JPEG 被命名为 .png），
# 而上游厂商会按声明的 media_type 校验 base64 载荷并直接拒绝请求。
# 因此一律以内容 magic bytes 为准，扩展名仅在嗅探失败时兜底。
_MAGIC_PREFIXES = (
    (b'\x89PNG\r\n\x1a\n', 'image/png'),
    (b'\xff\xd8\xff', 'image/jpeg'),
    (b'GIF87a', 'image/gif'),
    (b'GIF89a', 'image/gif'),
    (b'BM', 'image/bmp'),
)


def _check_size(data: bytes) -> None:
    if not data:
        raise ValueError('图片内容为空')
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError(f'图片超过 20 MB 限制：{len(data)} bytes')


def _sniff_mime(data: bytes) -> str | None:
    """按 magic bytes 识别真实图片类型；无法识别时返回 None。"""
    for magic, mime in _MAGIC_PREFIXES:
        if data.startswith(magic):
            return mime
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp'
    return None


def _normalize_mime(raw: str | None, label: str) -> str:
    mime = (raw or '').split(';', 1)[0].strip().lower()
    if not mime.startswith('image/'):
        guessed = (mimetypes.guess_type(label)[0] or '').lower()
        if guessed.startswith('image/'):
            mime = guessed
    if not mime.startswith('image/'):
        raise ValueError(f'无法识别为图片：{label}')
    return mime


def _validate_public_http_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        raise ValueError('图片 URL 必须是有效的 HTTP(S) 地址')
    if parsed.username or parsed.password:
        raise ValueError('图片 URL 不支持用户凭据')
    try:
        addresses = {
            item[4][0]
            for item in socket.getaddrinfo(parsed.hostname, parsed.port, type=socket.SOCK_STREAM)
        }
    except OSError as exc:
        raise ValueError(f'无法解析图片 URL 主机：{parsed.hostname}') from exc
    if not addresses or any(not ipaddress.ip_address(addr).is_global for addr in addresses):
        raise ValueError('图片 URL 不允许访问本机、内网或保留地址')


def _download_http_image(url: str) -> tuple[bytes, str, str]:
    current = url
    for _ in range(6):
        _validate_public_http_url(current)
        with network_call('media.image.download', requests.get,
            current,
            headers={'Accept': 'image/*', 'User-Agent': 'Nyaliv3/1.0'},
            stream=True,
            allow_redirects=False,
            timeout=(10, 60),
        ) as resp:
            if resp.status_code in _REDIRECT_CODES:
                location = resp.headers.get('Location')
                if not location:
                    raise RuntimeError('图片 URL 重定向缺少 Location')
                current = urljoin(current, location)
                continue
            if resp.status_code != 200:
                raise RuntimeError(f'下载图片失败：HTTP {resp.status_code}')
            length = resp.headers.get('Content-Length')
            if length:
                try:
                    if int(length) > MAX_IMAGE_BYTES:
                        raise ValueError(f'网络图片超过 20 MB 限制：{length} bytes')
                except ValueError as exc:
                    if '超过' in str(exc):
                        raise
            mime = _normalize_mime(resp.headers.get('Content-Type'), current)
            chunks: list[bytes] = []
            size = 0
            for chunk in resp.iter_content(64 * 1024):
                if not chunk:
                    continue
                size += len(chunk)
                if size > MAX_IMAGE_BYTES:
                    raise ValueError(f'网络图片超过 20 MB 限制：>{MAX_IMAGE_BYTES} bytes')
                chunks.append(chunk)
            return b''.join(chunks), mime, url
    raise RuntimeError('图片 URL 重定向次数过多')


def _read_source(raw_url: str, cwd: Path) -> tuple[bytes, str, str]:
    value = (raw_url or '').strip()
    if not value:
        raise ValueError('url 必须是非空字符串')
    parsed = urlparse(value)

    if parsed.scheme in ('http', 'https') and parsed.netloc:
        return _download_http_image(value)

    if value.lower().startswith('data:image/'):
        try:
            header, payload = value.split(',', 1)
            mime = _normalize_mime(header[5:].split(';', 1)[0], 'data URL')
            if 'base64' not in header.lower().split(';')[1:]:
                raise ValueError('图片 data URL 必须使用 Base64 编码')
            data = base64.b64decode(payload, validate=True)
        except (ValueError, TypeError) as exc:
            raise ValueError('图片 data URL 格式无效') from exc
        _check_size(data)
        return data, mime, 'data URL'

    if parsed.scheme and parsed.scheme != 'file' and not (
        len(parsed.scheme) == 1 and len(value) >= 3 and value[1:3] in (':\\', ':/')
    ):
        raise ValueError('url 只支持 HTTP(S)、data:image URL 或本地文件路径')

    if parsed.scheme == 'file':
        raw_path = unquote(parsed.path)
        if os.name == 'nt' and raw_path.startswith('/'):
            raw_path = raw_path[1:]
        path = Path(raw_path)
    else:
        path = Path(value).expanduser()
    if not path.is_absolute():
        path = cwd / path
    path = path.resolve()
    if not path.is_file():
        raise FileNotFoundError(f'图片不存在或不是文件：{path}')
    size = path.stat().st_size
    if size > MAX_IMAGE_BYTES:
        raise ValueError(f'本地图片超过 20 MB 限制：{size} bytes')
    data = path.read_bytes()
    # 内容优先：扩展名缺失或与内容不符时也能正确识别，仅在嗅探失败时回退扩展名。
    mime = _sniff_mime(data) or _normalize_mime(mimetypes.guess_type(path.name)[0], path.name)
    return data, mime, str(path)


def _observe_write(write):
    @wraps(write)
    def observed(*args, **kwargs):
        try:
            artifact = write(*args, **kwargs)
        except Exception as exc:
            emit('media.artifact.failed', level='WARNING', operation=write.__name__, exc=exc)
            raise
        emit('media.artifact.stored', operation=write.__name__)
        return artifact
    return observed


@_observe_write
def store_image_artifact(raw_url: str, cwd: str | None = None) -> dict[str, Any]:
    """把图片复制到 ``<cwd>/<数据目录>/pics`` 并返回可持久化引用。"""
    root = Path(cwd or Path.cwd()).expanduser().resolve()
    if not root.is_dir():
        raise NotADirectoryError(f'会话工作目录不存在或不是目录：{root}')

    data, mime, label = _read_source(raw_url, root)
    _check_size(data)
    # HTTP Content-Type / data URL 头同样可能撒谎，统一以真实内容为准。
    mime = _sniff_mime(data) or mime
    digest = hashlib.sha256(data).hexdigest()
    extension = mimetypes.guess_extension(mime) or '.img'
    if extension == '.jpe':
        extension = '.jpg'

    pics = root / data_dir_name() / 'pics'
    pics.mkdir(parents=True, exist_ok=True)
    target = (pics / f'{digest}{extension}').resolve()
    if not target.exists():
        temp = pics / f'.{uuid.uuid4().hex}.tmp'
        try:
            temp.write_bytes(data)
            os.replace(temp, target)
        finally:
            if temp.exists():
                temp.unlink()

    return {
        'id': digest,
        'path': str(target),
        'mime_type': mime,
        'size': len(data),
        'label': label,
    }


def _decode_generated_image(image: dict[str, Any]) -> tuple[bytes, str, str, str]:
    output_format = str(image.get('output_format') or 'png').strip().lower()
    if output_format not in _GENERATED_FORMATS:
        raise ValueError(f'不支持的图片生成格式：{output_format}')
    mime, extension = _GENERATED_FORMATS[output_format]
    payload = image.get('result')
    if not isinstance(payload, str) or not payload:
        raise ValueError('图片生成结果为空')
    if payload.startswith('data:'):
        try:
            payload = payload.split(',', 1)[1]
        except IndexError as exc:
            raise ValueError('图片生成结果 data URL 无效') from exc
    try:
        data = base64.b64decode(payload, validate=True)
    except (ValueError, TypeError) as exc:
        raise ValueError('图片生成结果不是有效的 Base64') from exc
    _check_size(data)
    return data, mime, extension, output_format


def _generated_image_metadata(
    image: dict[str, Any], data: bytes, target: Path, root: Path,
    mime: str, output_format: str,
) -> dict[str, Any]:
    return {
        'id': hashlib.sha256(data).hexdigest(),
        'path': str(target),
        'root': str(root),
        'filename': target.name,
        'label': target.name,
        'mime_type': mime,
        'output_format': output_format,
        'size': len(data),
        'dimensions': str(image.get('dimensions') or ''),
        'quality': image.get('quality'),
        'revised_prompt': str(image.get('revised_prompt') or ''),
        'call_id': str(image.get('call_id') or ''),
    }


@_observe_write
def store_generated_image(image: dict[str, Any], cwd: str | None = None) -> dict[str, Any]:
    """解码原生图片生成结果并保存到 ``<cwd>/<数据目录>/generated_images``。"""
    root = Path(cwd or Path.cwd()).expanduser().resolve()
    if not root.is_dir():
        raise NotADirectoryError(f'会话工作目录不存在或不是目录：{root}')
    data, mime, extension, output_format = _decode_generated_image(image)
    digest = hashlib.sha256(data).hexdigest()
    folder = root / data_dir_name() / 'generated_images'
    folder.mkdir(parents=True, exist_ok=True)
    target = (folder / f'generated_{digest[:16]}{extension}').resolve()
    if not target.exists():
        temp = folder / f'.{uuid.uuid4().hex}.tmp'
        try:
            temp.write_bytes(data)
            os.replace(temp, target)
        finally:
            if temp.exists():
                temp.unlink()
    return _generated_image_metadata(image, data, target, root, mime, output_format)


@_observe_write
def save_generated_image(
    image: dict[str, Any], path: str, cwd: str | None = None, *, overwrite: bool = False,
) -> dict[str, Any]:
    """把图片生成结果写入模型指定的 cwd 内路径，并返回可持久化引用。"""
    root = Path(cwd or Path.cwd()).expanduser().resolve()
    if not root.is_dir():
        raise NotADirectoryError(f'会话工作目录不存在或不是目录：{root}')
    target = Path(path).expanduser()
    if not target.is_absolute():
        target = root / target
    target = target.resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ValueError(f'图片输出路径必须位于当前工作目录内：{root}') from exc

    suffix_format = {
        '.png': 'png', '.jpg': 'jpeg', '.jpeg': 'jpeg', '.webp': 'webp',
    }.get(target.suffix.lower())
    if suffix_format is None:
        raise ValueError('图片输出路径扩展名只支持 .png、.jpg、.jpeg 或 .webp')
    data, mime, _extension, output_format = _decode_generated_image(image)
    normalized_format = 'jpeg' if output_format == 'jpg' else output_format
    if normalized_format != suffix_format:
        raise ValueError(
            f'生成结果格式 {output_format} 与目标扩展名 {target.suffix} 不一致'
        )
    if target.exists():
        if target.is_dir():
            raise IsADirectoryError(f'图片输出路径是目录：{target}')
        if not overwrite:
            raise FileExistsError(f'图片已存在且 overwrite=False：{target}')
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.parent / f'.{uuid.uuid4().hex}.tmp'
    try:
        temp.write_bytes(data)
        os.replace(temp, target)
    finally:
        if temp.exists():
            temp.unlink()
    return _generated_image_metadata(image, data, target, root, mime, output_format)


def generated_image_path(artifact: dict[str, Any], cwd: str | None = None) -> Path:
    """校验生成图片引用、cwd 边界与内容哈希，返回可安全发送的本地路径。"""
    root = Path(str(artifact.get('root') or cwd or Path.cwd())).expanduser().resolve()
    path = Path(str(artifact.get('path') or '')).expanduser().resolve()
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise FileNotFoundError('生成图片路径不在授权工作目录内') from exc
    if not path.is_file():
        raise FileNotFoundError('生成图片不存在或路径无效')
    data = path.read_bytes()
    _check_size(data)
    artifact_id = str(artifact.get('id') or '')
    if not artifact_id or hashlib.sha256(data).hexdigest() != artifact_id:
        raise ValueError('生成图片内容校验失败')
    return path


def _load_artifact(artifact: dict[str, Any]) -> tuple[Path, bytes, str]:
    """校验 Artifact 路径 / 哈希并返回 ``(path, data, mime)``。"""
    path = Path(str(artifact.get('path') or '')).expanduser().resolve()
    # 目录名可在设置中修改；历史引用可能位于旧目录名下，故只校验形态。
    if path.parent.name.lower() != 'pics' or not is_valid_data_dir(path.parent.parent.name):
        raise ValueError('图片 Artifact 路径不在 <数据目录>/pics 下')
    if not path.is_file():
        raise FileNotFoundError(f'图片 Artifact 不存在：{path}')
    data = path.read_bytes()
    _check_size(data)
    artifact_id = str(artifact.get('id') or '')
    if artifact_id and hashlib.sha256(data).hexdigest() != artifact_id:
        raise ValueError(f'图片 Artifact 内容校验失败：{path}')
    # 历史记录可能固化了按扩展名推断出的错误 mime_type，回放时按真实内容纠正，
    # 使早期错误落库的 Artifact 无需迁移数据即可正常发送。
    mime = _sniff_mime(data) or _normalize_mime(str(artifact.get('mime_type') or ''), path.name)
    return path, data, mime


def _to_data_url(data: bytes, mime: str) -> str:
    return f'data:{mime};base64,{base64.b64encode(data).decode("ascii")}'


def artifact_data_url(artifact: dict[str, Any]) -> str:
    """读取持久化图片 Artifact 并生成供应商无关的 data URL（原图，不缩放）。"""
    _path, data, mime = _load_artifact(artifact)
    return _to_data_url(data, mime)


def original_image(artifact: dict[str, Any]) -> tuple[bytes, str, str]:
    """校验后返回原图字节、MIME 和上传文件名，不使用回放副本。"""
    path, data, mime = _load_artifact(artifact)
    return data, mime, path.name

# ── 回放用缩放版本 ──────────────────────────────────────────────────
#
# 无状态请求每轮都会把会话内全部历史图片重新编码进请求体。原图最大 20 MB
# （Base64 后约 27 MB），读取图片多的会话请求体会膨胀到上游网关无法承受而 HTTP 500。
# Files API 可用时未折叠图片上传原图；内联回放按以下规则使用缩放副本：
#   full  长边 <= REPLAY_MAX_EDGE   无 Files API、未折叠
#   thumb 长边 <= REPLAY_THUMB_EDGE 折叠区内的图片
#
# 与 Prompt Cache 的关系（要求历史前缀逐字节稳定）：
#   - 小图（体积与尺寸均未超限）原样发送，字节与改造前完全一致；
#   - 缩放副本落盘到 pics/.replay/，只生成一次、之后只读，因此对同一张图
#     每轮、跨重启输出完全相同，不会逐轮破坏前缀；
#   - 档位由当前折叠线决定，本模块只负责按档产出字节。
# 参数改动必须同步递增 REPLAY_VERSION，使旧副本失效。
#
# v2：_has_real_alpha 改为按 alpha 通道**内容**判定。v1 只看图片模式，全不透明的
# RGBA（截图 / 设计导出 / AI 生图很常见）被当成透明图保留为无损 PNG，体积是 JPEG 的
# 约 10 倍；真透明图也没有体积上限。JPEG 输出参数未变，旧图字节不变。
# v3：长边超限时即使原图字节更小也必须缩放，不复用旧 .orig 标记。
REPLAY_VERSION = 3
REPLAY_MAX_EDGE = 1568
REPLAY_THUMB_EDGE = 768
REPLAY_PASSTHROUGH_BYTES = 300 * 1024
REPLAY_THUMB_PASSTHROUGH_BYTES = 48 * 1024
REPLAY_JPEG_QUALITY = 85
REPLAY_THUMB_JPEG_QUALITY = 75
# 真透明图只能保留 PNG；超过该上限时按 _ALPHA_EDGE_STEPS 逐级缩小边长直到达标。
REPLAY_ALPHA_MAX_BYTES = 800 * 1024
REPLAY_THUMB_ALPHA_MAX_BYTES = 200 * 1024
_ALPHA_EDGE_STEPS = (1.0, 0.8, 0.65, 0.5)
_REPLAY_DIR = '.replay'

REPLAY_TIER_FULL = 'full'
REPLAY_TIER_THUMB = 'thumb'


def _tier_spec(tier: str) -> dict[str, Any]:
    """按档返回回放参数（运行期读取模块常量，便于测试 monkeypatch）。"""
    if tier == REPLAY_TIER_FULL:
        return {
            'edge': REPLAY_MAX_EDGE, 'quality': REPLAY_JPEG_QUALITY,
            'passthrough': REPLAY_PASSTHROUGH_BYTES,
            'alpha_cap': REPLAY_ALPHA_MAX_BYTES, 'suffix': '',
        }
    if tier == REPLAY_TIER_THUMB:
        return {
            'edge': REPLAY_THUMB_EDGE, 'quality': REPLAY_THUMB_JPEG_QUALITY,
            'passthrough': REPLAY_THUMB_PASSTHROUGH_BYTES,
            'alpha_cap': REPLAY_THUMB_ALPHA_MAX_BYTES, 'suffix': '.thumb',
        }
    raise ValueError(f'未知图片回放档位：{tier}')


def _has_real_alpha(img) -> bool:
    """alpha 通道是否真的含有透明像素。

    全不透明的 RGBA 与 RGB 视觉等价，不应为它保留体积大得多的无损 PNG。
    """
    if img.mode in ('RGBA', 'LA', 'PA'):
        alpha = img.getchannel('A')
    elif img.mode == 'P' and 'transparency' in img.info:
        alpha = img.convert('RGBA').getchannel('A')
    else:
        return False
    return alpha.getextrema()[0] < 255


def _encode_image(
    img, edge: int, quality: int, real_alpha: bool, alpha_cap: int,
) -> tuple[bytes, str]:
    """缩放并编码；真透明图按阶梯缩小直到不超过 ``alpha_cap``。"""
    from io import BytesIO

    from PIL import Image

    width, height = img.size
    long_edge = max(width, height)
    steps = _ALPHA_EDGE_STEPS if real_alpha else (1.0,)
    result, mime = b'', 'image/jpeg'
    for index, step in enumerate(steps):
        scale = min(1.0, max(1, round(edge * step)) / long_edge)
        if scale >= 1.0 and index > 0:
            break  # 图片本身已小于该阶梯，继续缩小不会再改变输出
        cur = img if scale >= 1.0 else img.resize(
            (max(1, round(width * scale)), max(1, round(height * scale))),
            Image.LANCZOS,
        )
        out = BytesIO()
        if real_alpha:
            cur.convert('RGBA').save(out, format='PNG', optimize=True)
            mime = 'image/png'
        else:
            cur.convert('RGB').save(out, format='JPEG', quality=quality, optimize=True)
            mime = 'image/jpeg'
        result = out.getvalue()
        if not real_alpha or len(result) <= alpha_cap:
            break
    return result, mime


def _build_replay_bytes(data: bytes, tier: str = REPLAY_TIER_FULL) -> tuple[bytes, str] | None:
    """生成指定档位的缩放副本；无需 / 无法缩放（含收益为负）时返回 ``None``。"""
    from io import BytesIO

    from PIL import Image, ImageOps

    spec = _tier_spec(tier)
    with Image.open(BytesIO(data)) as src:
        src.load()
        img = ImageOps.exif_transpose(src)  # 与模型看到的朝向一致
        result, mime = _encode_image(
            img, spec['edge'], spec['quality'], _has_real_alpha(img), spec['alpha_cap'],
        )
    if len(result) >= len(data) and max(img.size) <= spec['edge']:
        return None
    return result, mime


def _image_exceeds_edge(data: bytes, edge: int) -> bool:
    from io import BytesIO

    from PIL import Image

    with Image.open(BytesIO(data)) as img:
        return max(img.size) > edge


def _variant_stem(digest: str, tier: str) -> str:
    return f'{digest}.v{REPLAY_VERSION}{_tier_spec(tier)["suffix"]}'


def replay_bytes(artifact: dict[str, Any], tier: str = REPLAY_TIER_FULL) -> tuple[bytes, str]:
    """返回指定档位的回放字节与 mime：大图使用落盘缓存的缩放副本。

    任何缩放环节失败（Pillow 缺失 / 图片损坏 / 磁盘只读）都降级，保证回放
    永不因为优化而失败：缩略档降级为 full 档，full 档降级为原图。
    """
    spec = _tier_spec(tier)
    path, data, mime = _load_artifact(artifact)
    try:
        if len(data) <= spec['passthrough'] and not _image_exceeds_edge(data, spec['edge']):
            return data, mime

        digest = hashlib.sha256(data).hexdigest()
        folder = path.parent / _REPLAY_DIR
        stem = _variant_stem(digest, tier)
        for ext, out_mime in (('.jpg', 'image/jpeg'), ('.png', 'image/png')):
            cached = folder / f'{stem}{ext}'
            if cached.is_file():
                return cached.read_bytes(), out_mime
        marker = folder / f'{stem}.orig'
        if marker.is_file():  # 此前判定「缩放无收益」，直接用原图
            return data, mime

        built = _build_replay_bytes(data, tier)
        folder.mkdir(parents=True, exist_ok=True)
        if built is None:
            marker.write_bytes(b'')
            return data, mime
        payload, out_mime = built
        target = folder / f'{stem}{".png" if out_mime == "image/png" else ".jpg"}'
        temp = folder / f'.{uuid.uuid4().hex}.tmp'
        try:
            temp.write_bytes(payload)
            os.replace(temp, target)
        finally:
            if temp.exists():
                temp.unlink()
        return payload, out_mime
    except Exception as exc:
        emit('media.replay.fallback', level='WARNING', exc=exc,
             status='original' if tier == REPLAY_TIER_FULL else 'full')
        if tier != REPLAY_TIER_FULL:
            return replay_bytes(artifact, REPLAY_TIER_FULL)
        return data, mime


def replay_data_url(artifact: dict[str, Any], tier: str = REPLAY_TIER_FULL) -> str:
    """生成用于历史回放的 data URL（默认 full 档，行为与 v1 兼容）。"""
    payload, mime = replay_bytes(artifact, tier)
    return _to_data_url(payload, mime)


def _b64_size(raw_size: int) -> int:
    return 4 * ((raw_size + 2) // 3)


def replay_size(artifact: dict[str, Any], tier: str = REPLAY_TIER_FULL) -> int:
    """估算指定档位回放载荷的 Base64 字节数，尽量不读取 / 不校验原图。

    供 image_policy 每轮做预算：优先 stat 已落盘的副本；小图按登记的原图
    体积（上界）；都没有才真正生成副本。仍失败则向上抛出，由调用方当作
    「图片不可用」处理。
    """
    spec = _tier_spec(tier)
    try:
        path = Path(str(artifact.get('path') or ''))
        digest = str(artifact.get('id') or '')
        raw_size = int(artifact.get('size') or 0)
        if digest and path.name:
            stem = _variant_stem(digest, tier)
            folder = path.parent / _REPLAY_DIR
            for ext in ('.jpg', '.png'):
                try:
                    return _b64_size((folder / f'{stem}{ext}').stat().st_size)
                except OSError:
                    continue
            if raw_size and (folder / f'{stem}.orig').is_file():
                return _b64_size(raw_size)
        if raw_size and raw_size <= spec['passthrough']:
            return _b64_size(raw_size)
    except (TypeError, ValueError):
        pass
    payload, _mime = replay_bytes(artifact, tier)
    return _b64_size(len(payload))
