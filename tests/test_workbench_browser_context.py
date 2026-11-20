"""Browser tools accept trusted root metadata without allowing child page access.

Pure parameter validation only: no browser, network, default stores or production data.
"""
from types import SimpleNamespace

import pytest

from tools.browser_tools import _BrowserTool


class ProbeBrowserTool(_BrowserTool):
    parameters = {}
    required_parameters = []


def test_root_subagent_metadata_is_hidden_not_public():
    public, hidden = ProbeBrowserTool()._prepare({
        '__conversation_id__': 'root-test', '__subagent_id__': None,
    })
    assert public == {}
    assert hidden['__subagent_id__'] is None


@pytest.mark.parametrize('hidden', [
    {'__subagent_id__': 'child-test'},
    {'__message_seq__': SimpleNamespace(_subagent_id='child-test')},
])
def test_child_browser_access_rejected_before_runtime(hidden):
    with pytest.raises(ValueError, match='仅主会话'):
        ProbeBrowserTool()._prepare({'__conversation_id__': 'root-test', **hidden})


def test_unrecognised_private_arguments_still_rejected():
    with pytest.raises(ValueError, match='不支持的参数'):
        ProbeBrowserTool()._prepare({'__conversation_id__': 'root-test', '__untrusted__': True})
