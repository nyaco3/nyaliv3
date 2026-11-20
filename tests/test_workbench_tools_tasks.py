"""Shell/计划任务离线测试；权限用假进程，另有自然结束的有限子进程冒烟。

任务表均为测试私有副本，不操作现服务或生产任务，不访问数据库/网络。
"""
from __future__ import annotations

import io
import os
import sys
from types import SimpleNamespace

import pytest

from server.scheduler import ScheduleManager
from tools import shell_tools as sh
from tools import schedule_tools as schedules


class Process:
    def __init__(self, pid=999999):
        self.pid = pid
        self.stdin = io.BytesIO()
    def poll(self):
        return None


@pytest.fixture
def tasks(monkeypatch):
    # 不接触真实运行中的异步表；测试永远不会停止服务或真实子进程。
    monkeypatch.setattr(sh, '_async_tasks', {})
    killed = []
    monkeypatch.setattr(sh, '_terminate_process', lambda proc: killed.append(proc.pid))
    for index, (tid, cid, sid) in enumerate([
        ('root-a', 'a', None), ('child-a', 'a', 's1'), ('sibling-a', 'a', 's2'),
        ('root-b', 'b', None), ('legacy', None, None),
    ]):
        buf = sh._OutputBuffer()
        buf.write((tid + '\n').encode())
        sh._async_tasks[tid] = dict(cmd='command-' + tid, cwd='/tmp/testing',
            conversation_id=cid, subagent_id=sid, done=False, buf=buf,
            proc=Process(900000 + index), started_at=123, finished_at=None,
            output=None, exit_code=None, thread=None)
    return sh._async_tasks, killed


def test_list_contract_is_read_only_conversation_scoped(tasks):
    rows = sh.list_async_tasks('a')
    assert {r['id'] for r in rows} == {'root-a', 'child-a', 'sibling-a'}
    assert set(rows[0]) == {'id', 'cmd', 'cwd', 'status', 'started_at', 'finished_at', 'exit_code', 'subagent_id'}
    assert all(r['status'] == 'running' for r in rows)
    rows[0]['cmd'] = 'mutated'
    assert sh._async_tasks['root-a']['cmd'] == 'command-root-a'
    sh._async_tasks['root-a'].update(done=True, finished_at=9999999999, exit_code=7)
    row = next(r for r in sh.list_async_tasks('a') if r['id'] == 'root-a')
    assert row['status'] == 'done' and row['exit_code'] == 7
    assert sh.list_async_tasks(None) == [] and sh.list_async_tasks('') == []


@pytest.mark.parametrize('target,hidden,allowed', [
    ('root-a', {'__conversation_id__': 'a'}, True),
    ('root-b', {'__conversation_id__': 'a'}, False),
    ('legacy', {'__conversation_id__': 'a'}, False),
    ('child-a', {'__conversation_id__': 'a'}, False),
    ('child-a', {'__conversation_id__': 'a', '__subagent_id__': 's1'}, True),
    ('sibling-a', {'__conversation_id__': 'a', '__subagent_id__': 's1'}, False),
    ('root-a', {'__conversation_id__': 'a', '__subagent_id__': 's1'}, False),
    ('legacy', {}, True), ('root-a', {}, False),
    ('legacy', {'__conversation_id__': ''}, False),
])
def test_get_kill_send_same_owner_policy(tasks, target, hidden, allowed, monkeypatch):
    data, killed = tasks
    got = sh.ShellGetOutputTool().execute(target, **hidden)
    assert got['ok'] is allowed
    send = sh.ShellSendInputTool()
    kill = sh.ShellKillTool()
    monkeypatch.setattr(send, 'input', lambda: 'y')
    monkeypatch.setattr(kill, 'input', lambda: 'y')
    sent = (send.resume_execute('允许', target, 'hello', **hidden) if hidden
            else send.execute(target, 'hello'))
    assert sent['ok'] is allowed
    assert data[target]['proc'].stdin.getvalue() == (b'hello\n' if allowed else b'')
    result = kill.resume_execute('允许', target, **hidden) if hidden else kill.execute(target)
    assert result['ok'] is allowed
    assert bool(killed) is allowed
    assert (target not in data) is allowed
    if not allowed:
        # 同不存在任务完全同形，不能用输出/错误探测其他会话的任务。
        assert got == sh.ShellGetOutputTool().execute('nonexistent', **hidden) or got['msg'].replace(target, 'nonexistent') == sh.ShellGetOutputTool().execute('nonexistent', **hidden)['msg']


@pytest.mark.parametrize('hidden,expected', [
    ({'__conversation_id__': 'a'}, {'root-a'}),
    ({'__conversation_id__': 'a', '__subagent_id__': 's1'}, {'child-a'}),
    ({}, {'legacy'}),
])
def test_kill_all_cannot_cross_owner(tasks, hidden, expected, monkeypatch):
    data, killed = tasks
    before = set(data)
    kill = sh.ShellKillTool()
    monkeypatch.setattr(kill, 'input', lambda: 'y')
    result = kill.resume_execute('允许', **hidden) if hidden else kill.execute()
    assert result['ok'] is True
    assert before - set(data) == expected
    assert len(killed) == len(expected)


def test_spoof_public_owner_not_used_and_denials_no_side_effect(tasks):
    data, killed = tasks
    assert sh.ShellGetOutputTool().execute('root-a', conversation_id='a')['ok'] is False
    assert sh.ShellSendInputTool().resume_execute('允许', 'root-a', 'x', conversation_id='a')['ok'] is False
    assert sh.ShellKillTool().resume_execute('允许', 'root-a', conversation_id='a')['ok'] is False
    assert sh.ShellKillTool().resume_execute('拒绝', __conversation_id__='a')['ok'] is False
    assert sh.ShellSendInputTool().resume_execute('拒绝', 'root-a', 'x', __conversation_id__='a')['ok'] is False
    assert not killed and len(data) == 5


def test_web_missing_context_must_not_adopt_legacy(tasks, monkeypatch):
    data, killed = tasks
    # resume 是 Web 专用入口；没有可信 cid 也不能退化成 CLI。
    assert sh.ShellKillTool().resume_execute('允许', 'legacy')['ok'] is False
    assert sh.ShellSendInputTool().resume_execute('允许', 'legacy', 'x')['ok'] is False
    assert sh.ShellGetOutputTool().execute('legacy', __conversation_id__=None)['ok'] is False
    sh.ShellKillTool().resume_execute('允许')
    assert len(data) == 5 and not killed
    monkeypatch.setattr(sh.subprocess, 'Popen', lambda *a, **k: pytest.fail('缺 owner 不能启动 Web 异步进程'))
    assert sh.ShellExecTool().resume_execute('允许', 'echo x', mode='async')['ok'] is False


def test_cli_legacy_remains_usable(tasks, monkeypatch):
    kill = sh.ShellKillTool()
    monkeypatch.setattr(kill, 'input', lambda: 'y')
    assert kill.execute('legacy')['ok'] is True
    assert 'root-a' in sh._async_tasks
    send = sh.ShellSendInputTool()
    monkeypatch.setattr(send, 'input', lambda: 'y')
    assert send.execute('root-a', 'x')['ok'] is False


def test_launch_records_metadata_and_only_hidden_context_forwarded(tmp_path, monkeypatch):
    captured = []
    monkeypatch.setattr(sh, '_async_tasks', {})
    monkeypatch.setattr(sh, '_shell_argv', lambda cmd: ['offline-stub', cmd])
    monkeypatch.setattr(sh.subprocess, 'Popen', lambda *a, **kw: captured.append(kw) or Process())
    # 不启动后台线程和真实进程。
    monkeypatch.setattr(sh.threading, 'Thread', lambda **kw: SimpleNamespace(start=lambda: None))
    tool = sh.ShellExecTool()
    result = tool.resume_execute('允许', 'echo offline', mode='async',
        __cwd__=str(tmp_path), __conversation_id__='a', __subagent_id__='s1',
        conversation_id='forged', subagent_id='forged')
    assert result['ok'] is True
    task = sh._async_tasks[result['task_id']]
    assert task['conversation_id'] == 'a' and task['subagent_id'] == 's1'
    assert task['cwd'] == str(tmp_path) == captured[0]['cwd']
    monkeypatch.setattr(tool, 'input', lambda: 'yes')
    result = tool.execute('echo cli', mode='async', cwd=str(tmp_path))
    assert sh._async_tasks[result['task_id']]['conversation_id'] is None
    with pytest.raises(ValueError):
        sh._launch_async('not launched', conversation_id='')
    assert len(captured) == 2


def test_terminate_refuses_current_agent_without_os_kill(monkeypatch):
    # 不使用 tasks fixture，验证真实保护函数；目标是 fake proc，不是实际 Popen。
    monkeypatch.setattr(sh.subprocess, 'run', lambda *a, **k: pytest.fail('禁止调用 taskkill'))
    for pid in (os.getpid(), os.getppid()):
        with pytest.raises(PermissionError, match='Agent'):
            sh._terminate_process(Process(pid))


def test_protected_process_not_popped_or_reported_killed(tasks, monkeypatch):
    monkeypatch.setattr(sh, '_terminate_process', lambda p: (_ for _ in ()).throw(PermissionError('保护Agent')))
    result = sh.ShellKillTool().resume_execute('允许', 'root-a', __conversation_id__='a')
    assert result['ok'] is False and '保护Agent' in result['msg']
    assert 'root-a' in sh._async_tasks
    assert sh._kill_all_async('a') == 0


def test_posix_current_process_group_is_protected(monkeypatch):
    # 仅替换 shell 模块的 os 引用，不改全局 os.name，不发送任何真实信号。
    fake_os = SimpleNamespace(name='posix', getpid=lambda: 10, getppid=lambda: 9,
        getpgid=lambda pid: 5, getpgrp=lambda: 5,
        killpg=lambda *a: pytest.fail('不得杀当前服务进程组'))
    monkeypatch.setattr(sh, 'os', fake_os)
    with pytest.raises(PermissionError, match='进程组'):
        sh._terminate_process(Process())


def test_real_async_completion_smoke(tmp_path, monkeypatch):
    # 唯一真实进程冒烟：临时 cwd 中运行有限 Python print，自然结束；不 kill。
    # 命令构造直接换成本解释器，避免依赖平台 Shell/PowerShell 编码和 quoting。
    monkeypatch.setattr(sh, '_async_tasks', {})
    code = "import sys; sys.stdout.buffer.write('离线完成\\n'.encode('utf-8')); sys.stdout.flush()"
    monkeypatch.setattr(sh, '_shell_argv', lambda cmd: [sys.executable, '-c', code])
    start = sh.ShellExecTool().resume_execute('允许', 'offline finite print', mode='async',
        __cwd__=str(tmp_path), __conversation_id__='smoke', __subagent_id__='s1')
    assert start['ok'] is True
    task = sh._async_tasks[start['task_id']]
    task['proc'].wait(timeout=10)
    task['thread'].join(timeout=10)
    assert not task['thread'].is_alive()
    got = sh.ShellGetOutputTool().execute(start['task_id'],
        __conversation_id__='smoke', __subagent_id__='s1')
    assert got['status'] == 'done' and got['exit_code'] == 0
    assert got['output'] == '离线完成\n' and got['offset'] == len('离线完成\n'.encode('utf-8'))
    listing = sh.list_async_tasks('smoke')
    assert listing[0]['cwd'] == str(tmp_path) and listing[0]['subagent_id'] == 's1'
    assert listing[0]['status'] == 'done' and listing[0]['finished_at'] >= listing[0]['started_at']
    assert sh.ShellGetOutputTool().execute(start['task_id'], __conversation_id__='other')['ok'] is False
    assert sh.ShellGetOutputTool().execute(start['task_id'], since=got['offset'],
        __conversation_id__='smoke', __subagent_id__='s1')['output'] == ''
    if task['proc'].stdin:
        task['proc'].stdin.close()


def test_schedule_title_legacy_full_prompt_and_wait_semantics():
    manager = ScheduleManager()  # 不启动线程，不接触全局调度器/DB。
    prompt = '完整 prompt\n' + '很长的任务内容' * 100
    old = manager.create('a', prompt, '17 9 * * *', False)
    new = manager.create('a', prompt, '17 9 * * *', True, title='  简短\n标题  ')
    long = manager.create('a', prompt, '17 9 * * *', False, title='题' * 200)
    assert old['title'] == ' '.join(prompt.split())[:120]
    assert new['title'] == '简短 标题' and len(long['title']) == 120
    assert all(row['value']['prompt'] == prompt for row in manager.get_namespace('a'))
    assert manager.mark_running('a', new['id']) is True
    manager.finish('a', new['id'], pending_question_id='q1')
    row = next(r['value'] for r in manager.get_namespace('a') if r['key'] == new['id'])
    assert row['status'] == 'waiting' and row['pending_question_id'] == 'q1'
    assert row['next_run_at'] is None and row['prompt'] == prompt
    assert not manager.is_running


def test_schedule_tool_legacy_and_title(tmp_path, monkeypatch):
    manager = ScheduleManager()
    monkeypatch.setattr(schedules, '_schedule_manager', lambda: manager)
    tool = schedules.ScheduleTool()
    assert tool.parameters['title']['maxLength'] == 120
    assert '参数错误' not in tool.execute('create', 'full prompt', '* * * * *', __conversation_id__='a')
    assert '参数错误' not in tool.execute('create', 'other full prompt', '* * * * *', title='短标题', __conversation_id__='a')
    values = [r['value'] for r in manager.get_namespace('a')]
    assert [v['title'] for v in values] == ['full prompt', '短标题']
    assert values[1]['prompt'] == 'other full prompt'
    assert 'prompt: other full prompt' in tool.execute('list', __conversation_id__='a')
    assert '参数错误' in tool.execute('create', 'p', '* * * * *', title=42, __conversation_id__='a')
    assert len(manager.get_namespace('a')) == 2
