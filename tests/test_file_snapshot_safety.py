"""文件快照边界与 Windows 权限回归；仅修改 pytest 临时文件。"""
import ctypes
import hashlib
import os
import re
import stat
from concurrent.futures import ThreadPoolExecutor

import pytest

from tools import file_snapshot
from tools.read_tools import ReadFileTool
from tools.write_tools import EditFileTool


def revision(path):
    return 'sha256:' + hashlib.sha256(path.read_bytes()).hexdigest()


def apply(path, rev, value='B\n'):
    return EditFileTool().execute(str(path), expected_revision=rev,
        edits=[{'start_line': 1, 'end_line': 1, 'new_content': value}])


@pytest.mark.parametrize('codec,bom', [
    ('utf-8', b'\xef\xbb\xbf'), ('utf-16-le', b'\xff\xfe'),
    ('utf-16-be', b'\xfe\xff'), ('utf-32-le', b'\xff\xfe\x00\x00'),
    ('utf-32-be', b'\x00\x00\xfe\xff'),
])
def test_bom_is_not_displayed_as_source_or_duplicated_by_edit(tmp_path, codec, bom):
    path = tmp_path / 'source'
    path.write_bytes(bom + 'abc\n'.encode(codec))
    shown = ReadFileTool().execute(str(path), encoding=codec)
    assert '1 abc\n' in shown and '\ufeff' not in shown
    result = EditFileTool().execute(str(path), old_content='abc', new_content='changed', encoding=codec)
    assert result['ok'], result
    assert path.read_bytes() == bom + 'changed\n'.encode(codec)
    shown = ReadFileTool().execute(str(path), start_col=1, encoding=codec)
    assert '1 hanged\n' in shown


def test_range_replacement_preserves_line_boundary_when_newline_omitted(tmp_path):
    path = tmp_path / 'source'
    path.write_bytes(b'a\r\ntail')
    assert apply(path, revision(path), 'B')['ok']
    assert path.read_bytes() == b'B\r\ntail'


def test_repeated_numbered_read_and_edit_on_windows(tmp_path):
    path = tmp_path / 'source'
    for n in range(12):
        path.write_bytes(f'{n}\n'.encode())
        shown = ReadFileTool().execute(str(path))
        assert 'revision: ' + revision(path) in shown, shown
        result = apply(path, revision(path), f'{n + 1}\n')
        assert result['ok'], result


def test_content_hash_rejects_same_size_change_even_if_mtime_restored(tmp_path):
    path = tmp_path / 'source'
    path.write_bytes(b'a\n')
    rev = revision(path)
    before = path.stat()
    path.write_bytes(b'z\n')
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    result = apply(path, rev)
    assert not result['ok'] and path.read_bytes() == b'z\n'


def test_read_does_not_publish_revision_for_changed_file(tmp_path, monkeypatch):
    path = tmp_path / 'source'
    path.write_bytes(b'a\n')
    old = ReadFileTool._read_page
    def changed(self, *args, **kwargs):
        result = old(self, *args, **kwargs)
        path.write_bytes(b'external change\n')
        return result
    monkeypatch.setattr(ReadFileTool, '_read_page', changed)
    shown = ReadFileTool().execute(str(path))
    assert shown.startswith('读取失败：') and 'revision:' not in shown


def test_write_time_recheck_detects_external_change_and_cleans_temp(tmp_path, monkeypatch):
    path = tmp_path / 'source'
    path.write_bytes(b'a\n')
    rev = revision(path)
    verify = file_snapshot._verify_unchanged
    def changed(snapshot):
        path.write_bytes(b'external\n')
        return verify(snapshot)
    monkeypatch.setattr(file_snapshot, '_verify_unchanged', changed)
    result = apply(path, rev)
    assert not result['ok'] and path.read_bytes() == b'external\n'
    assert list(tmp_path.iterdir()) == [path]


def test_same_revision_concurrent_edits_only_one_commits(tmp_path):
    path = tmp_path / 'source'
    path.write_bytes(b'a\n')
    rev = revision(path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(apply, path, rev, value) for value in ('B\n', 'C\n')]
        results = [f.result() for f in futures]
    assert sum(bool(item['ok']) for item in results) == 1
    assert path.read_bytes() in (b'B\n', b'C\n')


def test_readonly_file_rejected_without_temp_leak(tmp_path):
    path = tmp_path / 'source'
    path.write_bytes(b'a\n')
    rev = revision(path)
    path.chmod(stat.S_IRUSR)
    try:
        result = apply(path, rev)
        assert not result['ok'] and path.read_bytes() == b'a\n'
        assert list(tmp_path.iterdir()) == [path]
    finally:
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)


def test_zero_width_regex_crlf_boundary_remains_compatible(tmp_path):
    path = tmp_path / 'source'
    path.write_bytes(b'a\r\nb\r\n')
    result = EditFileTool().execute(str(path), old_content=r'(?<=a)(?=\n)',
                                   new_content='X', use_regex=True)
    assert result['ok'], result
    assert path.read_bytes() == b'aX\r\nb\r\n'


@pytest.mark.skipif(os.name == 'nt', reason='POSIX mode regression')
def test_posix_permissions_preserved(tmp_path):
    path = tmp_path / 'source'
    path.write_bytes(b'a\n')
    path.chmod(0o640)
    assert apply(path, revision(path))['ok']
    assert stat.S_IMODE(path.stat().st_mode) == 0o640


@pytest.mark.skipif(os.name != 'nt', reason='Windows DACL regression')
def test_windows_explicit_protected_dacl_survives_replacement(tmp_path):
    from ctypes import wintypes
    advapi = ctypes.WinDLL('advapi32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    get_security = advapi.GetFileSecurityW
    get_security.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPVOID,
                             wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    get_security.restype = wintypes.BOOL
    to_string = advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW
    to_string.argtypes = [wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                         ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(wintypes.DWORD)]
    to_string.restype = wintypes.BOOL
    from_string = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
    from_string.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                           ctypes.POINTER(wintypes.LPVOID), ctypes.POINTER(wintypes.DWORD)]
    from_string.restype = wintypes.BOOL
    set_security = advapi.SetFileSecurityW
    set_security.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPVOID]
    set_security.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [wintypes.LPVOID]
    kernel.LocalFree.restype = wintypes.LPVOID
    path = tmp_path / 'source'
    path.write_bytes(b'a\n')

    def dacl():
        needed = wintypes.DWORD()
        get_security(str(path), 4, None, 0, ctypes.byref(needed))
        assert needed.value > 0
        buffer = ctypes.create_string_buffer(needed.value)
        assert get_security(str(path), 4, buffer, len(buffer), ctypes.byref(needed)), ctypes.get_last_error()
        output = wintypes.LPWSTR()
        assert to_string(buffer, 1, 4, ctypes.byref(output), None), ctypes.get_last_error()
        try:
            return output.value
        finally:
            kernel.LocalFree(output)

    # 保留现有全部 ACE，只把临时文件的 DACL 设置为显式保护，不改变谁能访问。
    protected = re.sub(r'^D:[^(]*', 'D:P', dacl())
    descriptor = wintypes.LPVOID()
    assert from_string(protected, 1, ctypes.byref(descriptor), None), ctypes.get_last_error()
    try:
        assert set_security(str(path), 4 | 0x80000000, descriptor), ctypes.get_last_error()
    finally:
        kernel.LocalFree(descriptor)
    before = dacl()
    result = apply(path, revision(path))
    assert result['ok'], result
    after = dacl()
    # ReplaceFileW 可合法增加 AUTO_INHERITED（AI）描述标志；它不是新授权。
    # 验证受保护状态（P）和所有 ACE 完全保持，不能把标志差异当作权限扩大。
    before_flags, before_aces = before.split('(', 1)
    after_flags, after_aces = after.split('(', 1)
    assert 'P' in before_flags and 'P' in after_flags
    assert after_aces == before_aces


def test_numbered_read_and_edit_keep_real_filename_case(tmp_path, monkeypatch):
    folder = tmp_path / 'MiXeD'
    folder.mkdir()
    path = folder / 'README.md'
    path.write_bytes(b'a\n')
    replace = file_snapshot._replace_file
    targets = []

    def record(source, target):
        targets.append(os.path.basename(target))
        replace(source, target)

    monkeypatch.setattr(file_snapshot, '_replace_file', record)
    assert '1 a\n' in ReadFileTool().execute(str(path))
    assert apply(path, revision(path))['ok']
    assert targets == ['README.md']
    assert os.listdir(folder) == ['README.md']
    assert path.read_bytes() == b'B\n'


def test_case_distinct_sibling_is_never_selected(tmp_path):
    path = tmp_path / 'README.md'
    sibling = tmp_path / 'readme.md'
    path.write_bytes(b'a\n')
    if sibling.exists():
        pytest.skip('本测试目录不区分大小写')
    sibling.write_bytes(b'a\n')  # 同内容时 revision 不能替代路径身份。
    assert apply(path, revision(path))['ok']
    assert '1 B\n' in ReadFileTool().execute(str(path))
    assert sibling.read_bytes() == b'a\n'


@pytest.mark.skipif(os.name == 'nt', reason='POSIX symlink/.. path semantics')
def test_resolve_parent_after_symlink(tmp_path):
    actual = tmp_path / 'folder'
    actual.mkdir()
    (actual / 'child').mkdir()
    (tmp_path / 'link').symlink_to(actual / 'child', target_is_directory=True)
    wanted = actual / 'README.md'
    other = tmp_path / 'README.md'
    for path in (wanted, other):
        path.write_bytes(b'a\n')
    assert apply(tmp_path / 'link' / '..' / 'README.md', revision(wanted))['ok']
    assert wanted.read_bytes() == b'B\n' and other.read_bytes() == b'a\n'
