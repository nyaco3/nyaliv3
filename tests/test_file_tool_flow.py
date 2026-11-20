"""真实工具链离线冒烟：临时源码 + 本机 rg，无服务、数据库或付费 API。"""
import json
import re
import shutil

import pytest

from tools.read_tools import ReadFileTool
from tools.search_tools import GrepTool
from tools.write_tools import EditFileTool
from tool_result_text import model_tool_messages


@pytest.mark.skipif(shutil.which('rg') is None, reason='real ripgrep not installed')
def test_real_search_read_batch_edit_and_legacy_edit(tmp_path):
    path = tmp_path / 'service.py'
    original = ('class Service:\n'
                '    timeout = 30\n'
                '\n'
                '    def run(self):\n'
                '        return self.timeout\n'
                '\n'
                'ENABLED = False\n')
    path.write_bytes(original.replace('\n', '\r\n').encode())
    found = GrepTool().execute('timeout|ENABLED', str(path), context_lines=1)
    assert found['ok'] and found['count'] == 3 and not found['truncated'], found
    messages = [
        {'role': 'assistant', 'content': '', 'tool_calls': [
            {'id': 'search', 'function': {'name': 'grep', 'arguments': '{}'}}]},
        {'role': 'tool', 'tool_call_id': 'search', 'content': json.dumps(found)},
    ]
    model = model_tool_messages(messages)
    rendered = model[1]['content']
    assert '2     timeout = 30' in rendered and '7 ENABLED = False' in rendered
    assert rendered.count(str(path)) == 1
    assert '"ok"' not in rendered and 'matches:' not in rendered
    assert json.loads(messages[1]['content']) == found
    read = ReadFileTool().execute(str(path))
    revision = re.search(r'^revision: (sha256:[0-9a-f]{64})$', read, re.M).group(1)
    result = EditFileTool().execute(str(path), expected_revision=revision, edits=[
        {'start_line': 2, 'end_line': 2, 'new_content': '    timeout = 60\n    retries = 2\n'},
        {'start_line': 7, 'end_line': 7, 'new_content': 'ENABLED = True\n'},
    ])
    assert result['ok'], result
    legacy = EditFileTool().execute(str(path), old_content='return self.timeout',
                                   new_content='return self.timeout + self.retries')
    assert legacy['ok'], legacy
    expected = original.replace('    timeout = 30\n', '    timeout = 60\n    retries = 2\n')
    expected = expected.replace('ENABLED = False', 'ENABLED = True')
    expected = expected.replace('return self.timeout', 'return self.timeout + self.retries')
    assert path.read_bytes() == expected.replace('\n', '\r\n').encode()
    assert list(tmp_path.iterdir()) == [path]


def test_schema_exposes_both_edit_modes_without_new_tool():
    reader = ReadFileTool().to_dict()['function']
    editor = EditFileTool().to_dict()['function']
    assert reader['name'] == 'read_file' and editor['name'] == 'edit_file'
    assert 'line_numbers' in reader['parameters']['properties']
    props = editor['parameters']['properties']
    assert {'old_content', 'new_content', 'use_regex', 'multi_replace',
            'expected_revision', 'edits'} <= props.keys()
    assert editor['parameters']['required'] == ['path']
    assert props['edits']['items']['required'] == ['start_line', 'end_line', 'new_content']
