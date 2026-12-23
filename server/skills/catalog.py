"""用户级文档 Skill 的扫描、索引与 ZIP 安装。"""
from __future__ import annotations

import os
import re
import shutil
import stat
import threading
import uuid
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

from data_dir import data_dir_name
from observability import emit

from .frontmatter import SkillFrontmatterError, split_frontmatter

SKILL_FILE_NAME = 'SKILL.md'
MAX_SKILLS = 200
MAX_SKILL_FILE_BYTES = 512 * 1024
MAX_ARCHIVE_BYTES = 16 * 1024 * 1024
MAX_ARCHIVE_FILES = 500
MAX_ARCHIVE_UNPACKED_BYTES = 64 * 1024 * 1024
_NAME_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,63}$')


class SkillError(ValueError):
    """Skill 管理的可预期错误。"""


class SkillNotFoundError(SkillError):
    """Skill 不存在。"""


class SkillExistsError(SkillError):
    """同名 Skill 已存在。"""


@contextmanager
def _catalog_change(operation: str):
    """只记录安装和卸载，不为每次工具 schema 扫描写日志。"""
    try:
        yield
    except Exception as exc:
        rejected = isinstance(exc, SkillError)
        emit('skill.change.failed', level='WARNING' if rejected else 'ERROR',
             operation=operation, reason='validation' if rejected else 'internal', exc=exc)
        raise
    else:
        emit('skill.change.completed', operation=operation)


@dataclass(frozen=True)
class SkillInfo:
    name: str
    description: str
    frontmatter: dict[str, Any]
    directory: Path
    skill_file: Path

    def public(self) -> dict[str, Any]:
        return {
            'name': self.name,
            'description': self.description,
            'frontmatter': self.frontmatter,
            'path': str(self.directory),
            'skill_file': str(self.skill_file),
        }


class SkillCatalog:
    """以 ``~/<数据目录>/skills``（默认 ``~/.nyaliv3/skills``）为源的线程安全 Skill Catalog。

    文件系统是唯一事实来源：每次读取会重新扫描，以兼容用户直接放入或更新
    ``SKILL.md`` 的情况；安装路径使用 staging + 同盘 os.replace 原子发布。
    含 SKILL.md 的目录即为一个 Skill 根，其内部不再发现嵌套 Skill。
    """

    def __init__(self, root: str | os.PathLike | None = None) -> None:
        self._explicit_root = Path(root).expanduser().resolve() if root else None
        self._lock = threading.RLock()

    @property
    def root(self) -> Path:
        """显式根目录；未指定时跟随设置中的数据目录名（修改后无需重启）。"""
        if self._explicit_root is not None:
            return self._explicit_root
        return (Path.home() / data_dir_name() / 'skills').expanduser().resolve()

    def _ensure_root(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _validate_name(name: object) -> str:
        if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
            raise SkillError('Skill name 必须是 1~64 位小写字母、数字或连字符，且不能以连字符开头')
        return name

    def _inside_root(self, path: Path) -> bool:
        try:
            path.resolve().relative_to(self.root)
            return True
        except ValueError:
            return False

    def _read_info(self, skill_file: Path) -> SkillInfo:
        resolved = skill_file.resolve()
        if not self._inside_root(resolved):
            raise SkillError(f'SKILL.md 路径越出 Skill 根目录：{skill_file}')
        if resolved.stat().st_size > MAX_SKILL_FILE_BYTES:
            raise SkillError(f'{resolved} 超过 {MAX_SKILL_FILE_BYTES // 1024} KB 限制')
        try:
            text = resolved.read_text(encoding='utf-8')
        except UnicodeDecodeError as exc:
            raise SkillError(f'{resolved} 必须是 UTF-8 编码') from exc
        try:
            frontmatter, _body = split_frontmatter(text)
        except SkillFrontmatterError as exc:
            raise SkillError(f'{resolved}：{exc}') from exc
        name = self._validate_name(frontmatter.get('name'))
        description = frontmatter.get('description', '')
        if not isinstance(description, str) or not description.strip():
            raise SkillError(f'{resolved} 的 Frontmatter 必须包含非空 description')
        return SkillInfo(
            name=name,
            description=description.strip(),
            frontmatter=frontmatter,
            directory=resolved.parent,
            skill_file=resolved,
        )

    def _skill_files(self):
        """遍历 Skill 根目录；某目录一旦含 SKILL.md 即视为 Skill 根，不再向下深入。

        Skill 自带的 references / scripts / 归档等附属文件可能多达数万个，
        全量递归会让每次扫描耗时数秒（扫描在每轮工具 schema 构建时都会发生）。
        文件名比较沿用平台语义（Windows 不区分大小写，与 Path.rglob 一致）。
        """
        target = os.path.normcase(SKILL_FILE_NAME)
        for directory, dirnames, filenames in os.walk(self.root):
            match = next((f for f in filenames if os.path.normcase(f) == target), None)
            if match is not None:
                dirnames.clear()
                yield Path(directory) / match
            else:
                # staging 是安装中间态，不能暴露给模型。
                dirnames[:] = [d for d in dirnames if d != '._staging']

    def scan(self) -> dict[str, SkillInfo]:
        """扫描所有 SKILL.md；任一损坏 Skill 都明确报错，避免静默漏能力。"""
        with self._lock:
            self._ensure_root()
            result: dict[str, SkillInfo] = {}
            count = 0
            for skill_file in self._skill_files():
                count += 1
                if count > MAX_SKILLS:
                    raise SkillError(f'Skill 数量超过上限 {MAX_SKILLS}')
                info = self._read_info(skill_file)
                if info.name in result:
                    raise SkillError(
                        f'Skill name 重复：{info.name}（{result[info.name].skill_file} 与 {skill_file}）'
                    )
                result[info.name] = info
            return dict(sorted(result.items()))

    def list_public(self) -> list[dict[str, Any]]:
        return [item.public() for item in self.scan().values()]

    def names(self) -> list[str]:
        return list(self.scan().keys())

    def get(self, name: str) -> SkillInfo:
        name = self._validate_name(name)
        info = self.scan().get(name)
        if info is None:
            raise SkillNotFoundError(f'未找到 Skill：{name}')
        return info

    def catalog_block(self) -> str:
        """生成 Skill 索引：name + description + 影响调用行为的少量标注。

        不再 dump 整个 frontmatter repr：name 会被重复一次，Python 字面量
        （花括号 / 引号 / True）对模型是噪声，license 等键与「是否加载」无关。
        完整 frontmatter 仍可通过 GET /api/skills（list_public）与 load_skill 取得。
        """
        skills = self.scan()
        if not skills:
            return ''
        lines = [
            '# 可按需加载的 Skills',
            '以下仅为已安装 Skill 的元数据索引，尚未加载具体正文。'
            '任务明确匹配时请调用 `load_skill(name)`，不要猜测未加载 Skill 的内容。',
        ]
        for info in skills.values():
            marks = []
            if info.frontmatter.get('disable-model-invocation'):
                marks.append('仅用户手动触发')
            hint = info.frontmatter.get('argument-hint')
            if isinstance(hint, str) and hint.strip():
                marks.append(f'参数提示：{hint.strip()}')
            suffix = f'（{"；".join(marks)}）' if marks else ''
            lines.append(f'- `{info.name}`：{info.description}{suffix}')
        return '\n'.join(lines)

    def loaded_prompt(self, name: str) -> str:
        """返回一次完整 Skill 载入内容，供 Tool 结果或手动临时 system 使用。"""
        info = self.get(name)
        try:
            text = info.skill_file.read_text(encoding='utf-8')
        except OSError as exc:
            raise SkillError(f'读取 Skill 失败：{exc}') from exc
        return (
            f'# 已加载 Skill：{info.name}\n'
            f'- Skill 根目录：`{info.directory}`\n'
            f'- 主文档：`{info.skill_file}`\n'
            '如 Skill 引用了其他 Markdown、脚本或资源，请以 Skill 根目录为基准，'
            '使用当前可用工具按需读取；不要臆测未读取文件的内容。\n\n'
            f'{text}'
        )

    @staticmethod
    def _safe_member_path(name: str) -> PurePosixPath:
        path = PurePosixPath(name)
        if path.is_absolute() or '..' in path.parts or not path.parts:
            raise SkillError(f'安装包包含非法路径：{name!r}')
        return path

    def install_zip(self, source: BinaryIO) -> SkillInfo:
        """安全解压 ZIP 并原子安装一个含唯一 SKILL.md 的目录。"""
        with _catalog_change('install'), self._lock:
            self._ensure_root()
            staging_root = self.root / '._staging'
            staging_root.mkdir(parents=True, exist_ok=True)
            stage = staging_root / uuid.uuid4().hex
            stage.mkdir()
            archive_path = stage / 'upload.zip'
            try:
                total = 0
                with archive_path.open('wb') as target:
                    while True:
                        chunk = source.read(64 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_ARCHIVE_BYTES:
                            raise SkillError(f'安装包超过 {MAX_ARCHIVE_BYTES // 1024 // 1024} MB 限制')
                        target.write(chunk)
                try:
                    archive = zipfile.ZipFile(archive_path)
                except zipfile.BadZipFile as exc:
                    raise SkillError('上传文件不是有效 ZIP 安装包') from exc
                with archive:
                    infos = archive.infolist()
                    if not infos or len(infos) > MAX_ARCHIVE_FILES:
                        raise SkillError(f'安装包文件数必须在 1~{MAX_ARCHIVE_FILES} 之间')
                    unpacked = 0
                    content_root = stage / 'content'
                    content_root.mkdir()
                    for member in infos:
                        rel = self._safe_member_path(member.filename)
                        mode = member.external_attr >> 16
                        if stat.S_ISLNK(mode):
                            raise SkillError(f'安装包不允许符号链接：{member.filename}')
                        if member.is_dir():
                            (content_root / Path(*rel.parts)).mkdir(parents=True, exist_ok=True)
                            continue
                        unpacked += member.file_size
                        if unpacked > MAX_ARCHIVE_UNPACKED_BYTES:
                            raise SkillError(f'解压后文件总量超过 {MAX_ARCHIVE_UNPACKED_BYTES // 1024 // 1024} MB 限制')
                        destination = content_root / Path(*rel.parts)
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        with archive.open(member) as inp, destination.open('wb') as out:
                            shutil.copyfileobj(inp, out, length=64 * 1024)

                matches = list((stage / 'content').rglob(SKILL_FILE_NAME))
                if len(matches) != 1:
                    raise SkillError('安装包必须且只能包含一个 SKILL.md')
                info = self._read_info(matches[0])
                target = self.root / info.name
                if target.exists():
                    raise SkillExistsError(f'同名 Skill 已安装：{info.name}')
                # Skill 根目录应整体移动，保留其 references / scripts 等附属文件。
                source_dir = info.directory
                os.replace(source_dir, target)
                return self._read_info(target / SKILL_FILE_NAME)
            finally:
                shutil.rmtree(stage, ignore_errors=True)

    def uninstall(self, name: str) -> None:
        """删除由安装器管理的一级目录；嵌套发现的外部 Skill 不擅自删除。"""
        with _catalog_change('uninstall'), self._lock:
            info = self.get(name)
            if info.directory.parent != self.root:
                raise SkillError('仅允许卸载 Skill 根目录下的一级安装包')
            shutil.rmtree(info.directory)
