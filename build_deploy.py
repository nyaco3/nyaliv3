#!/usr/bin/env python3
"""构建部署 ZIP：dist/nyaliv3-deploy.zip。

在项目根目录执行：

    python build_deploy.py --dry-run --verbose   # 预览清单，不生成 ZIP
    python build_deploy.py                       # 输出 dist/nyaliv3-deploy.zip
    python build_deploy.py -o out.zip -x 'docs/*'

包内文件以项目根目录为基准，可直接解压到部署目录。包含后端、前端静态资源、
角色及工具资源；不包含本机 config.py、数据库及其旁文件、用户记忆、.nyaliv3/、
虚拟环境、测试和旧 ZIP。

文件来源优先取 ``git ls-files``（自动遵循 .gitignore，排除运行期私有数据）；
不在 Git 仓库中时回退为遍历目录并套用同一套排除规则。
"""
from __future__ import annotations

import argparse
import fnmatch
import os
import subprocess
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# 相对项目根目录的 glob；fnmatch 的 '*' 可跨越 '/'，故 'tests/*' 匹配整个子树。
DEFAULT_EXCLUDES = [
    # 开发 / 测试 / 文档
    'tests/*', 'docs/*', 'requirements-test.txt', 'server/static/fonts/*',
    # 运行期私有数据与本机配置
    '.nyaliv3/*', '.*v3/*', 'tools/user_memory/data/*',
    'config.py', 'server/config.py', '.env', '.env.*', 'start-local.bat', 'start-local.sh',
    'config/*', 'roles/*', '.assets.lock', '*/.assets.lock',
    'user-assets/*', '.user-assets-state/*',
    '*.db', '*.db-*', '*.sqlite', '*.sqlite-*', '*.sqlite3', '*.sqlite3-*',
    '*.log', 'artifacts/*',
    *(prefix + filename + '.jsonl*' for prefix in ('', '*/') for filename in ('app', 'model', 'error')),
    # 构建产物 / 旧 ZIP / 环境 / 缓存
    'dist/*', '*.zip', '.venv/*', 'venv/*', '__pycache__/*', '*.py[cod]',
    '.pytest_cache/*', '.mypy_cache/*', '.ruff_cache/*', '.coverage', 'htmlcov/*',
    '.git/*',
]


def gather_files() -> list[str]:
    """返回相对根目录、使用 '/' 分隔的候选文件列表。"""
    try:
        out = subprocess.check_output(['git', 'ls-files', '-z'], cwd=ROOT)
        files = [p.decode('utf-8') for p in out.split(b'\0') if p]
        if files:
            return files
    except (OSError, subprocess.CalledProcessError):
        pass
    # 回退：遍历目录（跳过隐藏目录与常见环境目录以加速）。
    files = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in {'.git', '.venv', 'venv', '__pycache__'}]
        for name in filenames:
            rel = os.path.relpath(os.path.join(dirpath, name), ROOT).replace(os.sep, '/')
            files.append(rel)
    return files


def is_excluded(rel: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(rel, pat) for pat in patterns)


def build(output: Path, excludes: list[str], dry_run: bool, verbose: bool) -> int:
    candidates = gather_files()
    included = sorted(f for f in candidates if not is_excluded(f, excludes))
    excluded_count = len(candidates) - len(included)

    if verbose:
        for rel in included:
            print(rel)
    print(f'候选 {len(candidates)} 个文件，纳入 {len(included)} 个，排除 {excluded_count} 个。')

    if dry_run:
        print(f'[dry-run] 未生成 ZIP；目标输出：{output}')
        return 0
    if not included:
        print('错误：没有可打包的文件。', file=sys.stderr)
        return 1

    output.parent.mkdir(parents=True, exist_ok=True)
    total_bytes = 0
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        for rel in included:
            src = ROOT / rel
            data = src.read_bytes()
            total_bytes += len(data)
            info = zipfile.ZipInfo(rel, date_time=time.localtime(src.stat().st_mtime)[:6])
            info.compress_type = zipfile.ZIP_DEFLATED
            mode = 0o755 if rel.endswith('.sh') else 0o644
            info.external_attr = (mode & 0xFFFF) << 16
            zf.writestr(info, data)

    print(f'已生成 {output}（{len(included)} 个文件，'
          f'原始 {total_bytes / 1024:.1f} KiB，压缩后 {output.stat().st_size / 1024:.1f} KiB）。')
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='构建 nyaliv3 部署 ZIP（详见 server/readme.md「部署 ZIP」）。')
    parser.add_argument('-o', '--output', default='dist/nyaliv3-deploy.zip', metavar='路径.zip',
                        help='输出 ZIP 路径（默认 dist/nyaliv3-deploy.zip）')
    parser.add_argument('-x', '--exclude', action='append', default=[], metavar='GLOB',
                        help='追加排除规则（相对根目录的 glob，可多次使用）')
    parser.add_argument('--dry-run', action='store_true', help='只预览清单，不生成 ZIP')
    parser.add_argument('-v', '--verbose', action='store_true', help='列出纳入的每个文件')
    args = parser.parse_args(argv)

    output = Path(args.output)
    if not output.is_absolute():
        output = ROOT / output
    excludes = DEFAULT_EXCLUDES + args.exclude
    return build(output, excludes, args.dry_run, args.verbose)


if __name__ == '__main__':
    raise SystemExit(main())