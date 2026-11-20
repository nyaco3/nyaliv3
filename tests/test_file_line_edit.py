"""编号读取与带版本批量编辑：仅临时文件，无数据库、网络或模型请求。"""
import hashlib
import re

import pytest

from tools.read_tools import ReadFileTool
from tools.write_tools import EditFileTool


def revision(path):
    return 'sha256:' + hashlib.sha256(path.read_bytes()).hexdigest()


def read_revision(path, **kwargs):
    result = ReadFileTool().execute(str(path), **kwargs)
    assert isinstance(result, str)
    found = re.search(r'^revision: (sha256:[0-9a-f]{64})$', result, re.M)
    assert found, result
    assert found.group(1) == revision(path)
    return found.group(1), result


def edit(path, edits, expected=None, **kwargs):
    return EditFileTool().execute(str(path), edits=edits,
        expected_revision=expected or revision(path), **kwargs)


def test_numbered_read_is_default_and_preserves_source_indentation(tmp_path):
    path = tmp_path / 'example.py'
    path.write_bytes(b'def f():\n    pass\n\nTAIL\n')
    _, result = read_revision(path, start_line=1, end_line=3)
    assert str(path) in result
    assert '1 def f():\n2     pass\n3\n' in result
    assert 'start_line=4' in result
    assert '文件共 4 行' in result


def test_raw_read_keeps_previous_body_and_pagination(tmp_path):
    path = tmp_path / 'data.json'
    path.write_text('{"ok":true}\nsecond\n', encoding='utf-8')
    result = ReadFileTool().execute(str(path), line_numbers=False)
    assert result == '{"ok":true}\nsecond\n'
    result = ReadFileTool().execute(str(path), start_line=1, end_line=1, line_numbers=False)
    assert result.startswith('{"ok":true}\n') and 'start_line=2' in result


def test_long_line_offset_counts_source_not_number_or_header(tmp_path):
    path = tmp_path / 'long.txt'
    path.write_text('x' * 450 + '\nnext\n', encoding='utf-8')
    rev, first = read_revision(path, end_line=1, max_chars=200)
    assert '1 ' + 'x' * 200 in first
    assert 'start_col=200' in first
    rev2, second = read_revision(path, start_line=1, end_line=1, start_col=200, max_chars=200)
    assert rev2 == rev
    assert 'start_col=200' in second and 'start_col=400' in second
    assert '1 ' + 'x' * 200 in second


def test_revision_depends_on_entire_raw_file_and_is_stable(tmp_path):
    path = tmp_path / 'source'
    path.write_bytes(b'one\r\ntwo\r\n')
    first, _ = read_revision(path, end_line=1)
    assert read_revision(path, end_line=1)[0] == first
    path.write_bytes(b'one\r\nchanged\r\n')
    assert read_revision(path, end_line=1)[0] != first


def test_batch_ranges_use_original_coordinates_regardless_of_input_order(tmp_path):
    path = tmp_path / 'source'
    path.write_bytes(b'a\nb\nc\nd\ne\n')
    rev, _ = read_revision(path)
    result = edit(path, [
        {'start_line': 4, 'end_line': 4, 'new_content': 'D\n'},
        {'start_line': 2, 'end_line': 2, 'new_content': 'B1\nB2\n'},
    ], expected=rev)
    assert result['ok'], result
    assert path.read_bytes() == b'a\nB1\nB2\nc\nD\ne\n'
    assert result['revision'] == revision(path)
    assert result['replaced'] == 2


def test_delete_inclusive_range_and_preserve_unterminated_tail(tmp_path):
    path = tmp_path / 'source'
    path.write_bytes(b'a\nb\nc\ntail')
    assert edit(path, [{'start_line': 2, 'end_line': 3, 'new_content': ''}])['ok']
    assert path.read_bytes() == b'a\ntail'
    assert edit(path, [{'start_line': 2, 'end_line': 2, 'new_content': 'last'}])['ok']
    assert path.read_bytes() == b'a\nlast'


def test_stale_revision_rejects_entire_batch(tmp_path):
    path = tmp_path / 'source'
    path.write_bytes(b'a\nb\n')
    stale, _ = read_revision(path)
    path.write_bytes(b'external\na\nb\n')
    before = path.read_bytes()
    result = edit(path, [{'start_line': 2, 'end_line': 2, 'new_content': 'B\n'}], expected=stale)
    assert result['ok'] is False and '版本' in result['msg']
    assert path.read_bytes() == before


@pytest.mark.parametrize('edits', [
    [],
    [{'start_line': 0, 'end_line': 1, 'new_content': 'x'}],
    [{'start_line': 3, 'end_line': 2, 'new_content': 'x'}],
    [{'start_line': 1, 'end_line': 99, 'new_content': 'x'}],
    [{'start_line': True, 'end_line': 1, 'new_content': 'x'}],
    [{'start_line': 1.0, 'end_line': 1, 'new_content': 'x'}],
    [{'start_line': 1, 'end_line': 1, 'new_content': None}],
    [{'start_line': 1, 'end_line': 2, 'new_content': 'x'},
     {'start_line': 2, 'end_line': 3, 'new_content': 'y'}],
    [{'start_line': 1, 'end_line': 1, 'new_content': 'x'},
     {'start_line': 99, 'end_line': 99, 'new_content': 'y'}],
    [{'start_line': 1, 'end_line': 1, 'new_content': 'x', 'unexpected': 1}],
])
def test_invalid_batch_never_partially_writes(tmp_path, edits):
    path = tmp_path / 'source'
    path.write_bytes(b'a\nb\nc\n')
    before = path.read_bytes()
    result = edit(path, edits)
    assert result['ok'] is False, result
    assert path.read_bytes() == before


@pytest.mark.parametrize('extra', [
    {'old_content': 'a'}, {'new_content': 'x'},
    {'use_regex': True}, {'multi_replace': True},
])
def test_batch_and_legacy_arguments_cannot_be_mixed(tmp_path, extra):
    path = tmp_path / 'source'
    path.write_bytes(b'a\n')
    result = edit(path, [{'start_line': 1, 'end_line': 1, 'new_content': 'b\n'}], **extra)
    assert result['ok'] is False and path.read_bytes() == b'a\n'


def test_batch_requires_well_formed_revision(tmp_path):
    path = tmp_path / 'source'
    path.write_bytes(b'a\n')
    for rev in (None, '', 'guess', 'sha256:' + 'z' * 64):
        result = EditFileTool().execute(str(path), expected_revision=rev,
            edits=[{'start_line': 1, 'end_line': 1, 'new_content': 'b\n'}])
        assert result['ok'] is False and path.read_bytes() == b'a\n'


@pytest.mark.parametrize('ending', ['\n', '\r\n', '\r'])
def test_range_edit_preserves_existing_newline_style(tmp_path, ending):
    path = tmp_path / 'source'
    path.write_bytes(('a' + ending + 'b' + ending + 'tail').encode())
    result = edit(path, [{'start_line': 2, 'end_line': 2, 'new_content': 'B\nC\n'}])
    assert result['ok'], result
    assert path.read_bytes() == ('a' + ending + 'B' + ending + 'C' + ending + 'tail').encode()


def test_mixed_newlines_and_unicode_separators_are_not_extra_source_lines(tmp_path):
    path = tmp_path / 'source'
    original = 'a\r\nb\nc\rd\u2028e\nlast'
    path.write_bytes(original.encode())
    _, result = read_revision(path)
    assert '4 d\u2028e\n5 last' in result
    assert edit(path, [{'start_line': 2, 'end_line': 2, 'new_content': 'B\n'}])['ok']
    assert path.read_bytes() == original.replace('b\n', 'B\n').encode()


@pytest.mark.parametrize('encoding,bom', [
    ('utf-8', b'\xef\xbb\xbf'), ('utf-8-sig', b''),
    ('utf-16', b'\xff\xfe'), ('utf-16', b'\xfe\xff'),
    ('utf-32', b'\xff\xfe\x00\x00'), ('utf-32', b'\x00\x00\xfe\xff'),
    ('gb18030', b''),
])
def test_bom_and_encoding_preserved(tmp_path, encoding, bom):
    actual = {'utf-8': 'utf-8', 'utf-8-sig': 'utf-8',
              'utf-16': 'utf-16-le' if bom == b'\xff\xfe' else 'utf-16-be',
              'utf-32': 'utf-32-le' if bom == b'\xff\xfe\x00\x00' else 'utf-32-be',
              'gb18030': 'gb18030'}[encoding]
    path = tmp_path / 'source'
    path.write_bytes(bom + '原文\r\n尾部'.encode(actual))
    rev, _ = read_revision(path, encoding=encoding)
    result = edit(path, [{'start_line': 1, 'end_line': 1, 'new_content': '新文\n'}], expected=rev, encoding=encoding)
    assert result['ok'], result
    assert path.read_bytes() == bom + '新文\r\n尾部'.encode(actual)


def test_legacy_literal_and_regex_modes_remain_available(tmp_path):
    path = tmp_path / 'source'
    path.write_bytes(b'name=1\r\nvalue=2\r\nend')
    tool = EditFileTool()
    result = tool.execute(str(path), old_content='name=1', new_content='name=3')
    assert result['ok'], result
    result = tool.execute(str(path), old_content=r'value=(\d+)', new_content=r'value=\g<1>0', use_regex=True)
    assert result['ok'], result
    assert path.read_bytes() == b'name=3\r\nvalue=20\r\nend'


def test_legacy_multiline_match_preserves_unmodified_newlines(tmp_path):
    path = tmp_path / 'source'
    path.write_bytes(b'a\r\nb\r\nc\nlast')
    result = EditFileTool().execute(str(path), old_content='a\nb', new_content='A\nB')
    assert result['ok'], result
    assert path.read_bytes() == b'A\r\nB\r\nc\nlast'


def test_legacy_literal_does_not_expand_backreferences(tmp_path):
    path = tmp_path / 'source'
    path.write_bytes(b'needle\n')
    replacement = r'\1\g<name>\n'
    result = EditFileTool().execute(str(path), old_content='needle', new_content=replacement)
    assert result['ok'] and path.read_text() == replacement + '\n'


def test_legacy_ambiguity_is_bounded_and_does_not_write(tmp_path):
    path = tmp_path / 'source'
    path.write_bytes(b'x\nx\nx\n')
    result = EditFileTool().execute(str(path), old_content='x', new_content='y')
    assert result['ok'] is False and '3' in result['msg']
    assert '1' in result['msg'] and '2' in result['msg']
    assert path.read_bytes() == b'x\nx\nx\n'
    assert EditFileTool().execute(str(path), old_content='x', new_content='y', multi_replace=True)['ok']
    assert path.read_bytes() == b'y\ny\ny\n'


def test_legacy_miss_does_not_echo_old_content(tmp_path):
    path = tmp_path / 'source'
    path.write_bytes(b'content\n')
    old = 'DO_NOT_ECHO' * 1000
    events = []
    result = EditFileTool().execute(str(path), old_content=old, new_content='x',
        result_consumer=lambda msg, ok=True: events.append((msg, ok)))
    assert result['ok'] is False and old not in result['msg']
    assert len(result['msg']) < 300 and all(len(msg) < 300 for msg, _ in events)


def test_replace_failure_preserves_original_and_cleans_own_temp(tmp_path, monkeypatch):
    from tools import file_snapshot
    path = tmp_path / 'source'
    path.write_bytes(b'a\nb\n')
    before = set(tmp_path.iterdir())
    def fail(*args):
        raise OSError('simulated replace failure')
    monkeypatch.setattr(file_snapshot, '_replace_file', fail)
    result = edit(path, [{'start_line': 1, 'end_line': 1, 'new_content': 'A\n'}])
    assert result['ok'] is False and path.read_bytes() == b'a\nb\n'
    assert set(tmp_path.iterdir()) == before


def test_read_errors_are_text_and_report_failure(tmp_path):
    events = []
    got = ReadFileTool().execute(str(tmp_path / 'missing'),
        result_consumer=lambda msg, ok=True: events.append((msg, ok)))
    assert isinstance(got, str) and '失败' in got
    assert events and events[-1][1] is False
