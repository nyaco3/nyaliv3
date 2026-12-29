import pytest

from tools.file_snapshot import revision_for
from tools.write_tools import EditFileTool, WriteFileTool


@pytest.mark.parametrize('eol', ['\n', '\r\n', '\r'])
def test_write_preserves_newlines(tmp_path, eol):
    path = tmp_path / 'sample.txt'
    text = f'A{eol}B{eol}'
    assert WriteFileTool().execute(str(path), text)['ok']
    assert path.read_bytes() == text.encode()


@pytest.mark.parametrize('batch', [False, True])
def test_repair_doubled_cr(tmp_path, batch):
    path = tmp_path / 'sample.txt'
    raw = b'A\r\r\nB\r\r\n'
    path.write_bytes(raw)
    if batch:
        args = dict(expected_revision=revision_for(raw), edits=[
            dict(start_line=1, end_line=4, new_content='A\nB\n')])
    else:
        args = dict(old_content='\n\n', new_content='\n', multi_replace=True)
    result = EditFileTool().execute(str(path), **args)
    assert result['ok']
    assert path.read_bytes() == b'A\r\nB\r\n'


def test_explicit_crlf_and_noop(tmp_path):
    path = tmp_path / 'sample.txt'
    path.write_bytes(b'A\rB\r')
    tool = EditFileTool()
    result = tool.execute(str(path), '\n', '\r\n', multi_replace=True)
    assert result['replaced'] == 2
    assert path.read_bytes() == b'A\r\nB\r\n'
    messages = []
    again = tool.execute(str(path), '\n', '\r\n', multi_replace=True,
                         result_consumer=messages.append)
    assert again['ok'] and again['revision'] == result['revision']
    assert again['matches'] == 2 and again['replaced'] == 0
    assert '未修改' in again['msg'] and messages == [again['msg']]


def test_ordinary_edit_preserves_mixed_newlines(tmp_path):
    path = tmp_path / 'sample.txt'
    path.write_bytes(b'A\rB\rC\r\nD\n')
    assert EditFileTool().execute(str(path), 'A\nB', 'X\nY')['ok']
    assert path.read_bytes() == b'X\rY\rC\r\nD\n'
