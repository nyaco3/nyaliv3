"""工具诊断边界：仅离线 mock、内存管道与临时文件，不运行命令或浏览器。"""
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from observability import bind, network_call, snapshot
from server import attachments, subagent, tool_output
from server.skills import catalog
from tools import browser_runtime, http_tools, minecraft_tools, shell_tools, user_memory_tools


PRIVATE = 'private-marker'
URL = 'https://example.invalid/' + PRIVATE


class ToolLoggingTests(unittest.TestCase):
    def setUp(self):
        self.events = []

        def record(event, *, exc=None, **fields):
            # 异常对象由统一观测层提取安全元数据；业务侧不应传 str(exc)。
            self.events.append((event, fields, snapshot().get('invocation_id'), type(exc)))

        for module in (shell_tools, browser_runtime, http_tools, tool_output, subagent,
                       user_memory_tools, attachments, catalog):
            self.enterContext(patch.object(module, 'emit', record))
            self.enterContext(self.assertNoLogs(module.__name__, level='DEBUG'))

    def tearDown(self):
        self.assertNotIn(PRIVATE, repr(self.events))
        for _, fields, _, _ in self.events:
            self.assertLessEqual(set(fields), {'level', 'operation', 'reason', 'kind', 'task_id',
                                               'elapsed_ms', 'exit_code', 'size_bytes', 'count', 'status'})

    def one(self, event):
        rows = [fields for name, fields, _, _ in self.events if name == event]
        self.assertEqual(len(rows), 1, event)
        return rows[0]

    def test_sync_nonzero_and_timeout_preserve_results(self):
        tool = shell_tools.ShellExecTool()
        with patch.object(shell_tools, '_run_sync', return_value=(PRIVATE, 7)) as run:
            result = tool.resume_execute('允许', PRIVATE, cwd=PRIVATE)
            self.assertTrue(result['ok'])
            self.assertEqual((result['exit_code'], result['output']), (7, PRIVATE))
            self.assertEqual(self.one('shell.task.finished')['exit_code'], 7)
            run.side_effect = subprocess.TimeoutExpired(PRIVATE, 1, output=PRIVATE)
            self.assertFalse(tool.resume_execute('允许', PRIVATE, timeout=1)['ok'])
        self.assertEqual(self.one('shell.task.failed')['reason'], 'timeout')

    def test_async_finish_inherits_launch_context(self):
        proc = Mock(stdout=io.BytesIO(PRIVATE.encode()), stderr=io.BytesIO(), returncode=3)
        before = snapshot()
        with patch.object(shell_tools, '_async_tasks', {}) as tasks, \
                patch.object(shell_tools, '_shell_argv', return_value=[PRIVATE]), \
                patch.object(shell_tools.subprocess, 'Popen', return_value=proc):
            with bind(invocation_id='a' * 32):
                task_id = shell_tools._launch_async(PRIVATE, cwd=PRIVATE)
            tasks[task_id]['thread'].join(5)
            self.assertFalse(tasks[task_id]['thread'].is_alive())
            self.assertEqual(tasks[task_id]['output'], PRIVATE)
        self.assertEqual(snapshot(), before)
        self.assertEqual(self.one('shell.task.started')['task_id'], task_id)
        finished = self.one('shell.task.finished')
        self.assertEqual((finished['task_id'], finished['exit_code'], finished['size_bytes']),
                         (task_id, 3, len(PRIVATE.encode())))
        self.assertEqual([ctx for _, _, ctx, _ in self.events], ['a' * 32, 'a' * 32])

    def test_stdin_and_cancel_owner_boundary(self):
        task_id = 'b' * 16
        proc = Mock()
        proc.poll.return_value = None
        task = dict(proc=proc, conversation_id='owner', cmd=PRIVATE, output=PRIVATE)
        with patch.object(shell_tools, '_async_tasks', {task_id: task}), \
                patch.object(shell_tools, '_terminate_process', side_effect=lambda p: task.update(exit_code=-9)) as stop:
            self.assertFalse(shell_tools._kill_async_task(task_id, 'other')['found'])
            stop.assert_not_called()
            send = shell_tools.ShellSendInputTool().resume_execute
            self.assertTrue(send('允许', task_id, PRIVATE, __conversation_id__='owner')['ok'])
            proc.stdin.write.assert_called_once_with((PRIVATE + '\n').encode())
            proc.stdin.flush.side_effect = BrokenPipeError(PRIVATE)
            self.assertFalse(send('允许', task_id, PRIVATE, __conversation_id__='owner')['ok'])
            self.assertEqual(shell_tools._kill_async_task(task_id, 'owner')['output'], PRIVATE)
            stop.assert_called_once_with(proc)
        self.assertEqual(self.one('shell.stdin.failed')['reason'], 'io')
        self.assertEqual(self.one('shell.task.cancelled')['exit_code'], -9)

    def test_network_wrappers_forward_original_arguments(self):
        headers = {'Authorization': PRIVATE}
        body = {'data': PRIVATE}
        with patch.object(requests, 'request', side_effect=requests.Timeout(URL)) as send, \
                patch.object(http_tools, 'network_call', wraps=network_call) as logged:
            result = http_tools.HttpRequestTool().resume_execute(
                '允许', URL, method='POST', headers=headers, json_body=body, timeout=7, verify_ssl=False)
            self.assertFalse(result['ok'])
            self.assertEqual(result['url'], URL)
            self.assertEqual(logged.call_args.args[:2], ('tool.http', send))
            send.assert_called_once_with('POST', URL, params=None, headers=headers,
                                         timeout=7, verify=False, json=body)
        reply = requests.Response()
        reply.status_code = 200
        reply._content = b'{"ok":true}'
        with patch.object(requests, 'request', return_value=reply) as send, \
                patch.object(minecraft_tools, 'network_call', wraps=network_call) as logged:
            result = minecraft_tools.MinecraftGetBlockTool(URL, timeout=2).execute(1, 2, 3)
            self.assertEqual(result, {'ok': True})
            self.assertEqual(logged.call_args.args[:2], ('tool.minecraft', send))
            send.assert_called_once_with('GET', URL + '/block', params={'x': 1, 'y': 2, 'z': 3},
                                         json=None, timeout=2)

    def test_http_save_failure_keeps_protocol_and_omits_path(self):
        reply = requests.Response()
        reply.status_code = 200
        reply._content = PRIVATE.encode()
        with patch.object(requests, 'request', return_value=reply), \
                patch.object(http_tools, '_write_response_to_file', side_effect=OSError(PRIVATE)):
            result = http_tools.HttpRequestTool().resume_execute('允许', URL, save_path=PRIVATE)
        self.assertFalse(result['ok'])
        self.assertIn(PRIVATE, result['msg'])
        self.assertEqual(self.one('tool.http.save_failed')['kind'], 'explicit')

    def test_browser_error_and_untrusted_operation(self):
        runtime = browser_runtime.BrowserRuntime()
        with patch.object(runtime, '_ensure_worker', side_effect=RuntimeError(URL)):
            result = runtime.invoke(PRIVATE, 'open', {'url': URL})
        self.assertEqual(result, {'ok': False, 'error': 'browser_error', 'message': URL})
        self.assertEqual(self.one('browser.operation.failed')['operation'], 'open')
        self.assertEqual(runtime.invoke(PRIVATE, PRIVATE, {})['error'], 'invalid_operation')
        self.assertEqual(self.events[-1][1]['operation'], 'unknown')

    def test_spill_and_state_cleanup_degrade_without_sensitive_fields(self):
        text = PRIVATE * 500
        with patch.object(tool_output, 'temp_dir', side_effect=OSError(PRIVATE)):
            result = tool_output.spill_if_oversized(text, tool_name=PRIVATE, threshold=1000)
        self.assertIn('落盘失败', result)
        self.assertTrue(result.endswith(text[-1000:]))
        self.assertEqual(self.one('tool.output.fallback')['level'], 'WARNING')
        store = Mock()
        store.clear_namespace.side_effect = OSError(PRIVATE)
        subagent.clear_subagent_state(store, PRIVATE, PRIVATE, {PRIVATE})
        self.assertEqual(self.one('subagent.state.cleanup_failed')['level'], 'WARNING')

    def test_attachment_registration_and_authorization_failure(self):
        store = Mock()
        with tempfile.TemporaryDirectory() as root:
            path = Path(root).resolve() / (PRIVATE + '.txt')
            path.write_bytes(PRIVATE.encode())
            items = attachments.register_attachments(store, {'id': 'cid', 'cwd': root}, paths=[str(path)])
            self.assertEqual(items[0]['path'], str(path))
            store.set_state.assert_called_once()
            self.assertEqual(self.one('attachment.registered')['size_bytes'], len(PRIVATE.encode()))
        store.get_state.return_value = None
        with self.assertRaises(attachments.AttachmentError):
            attachments.resolve_attachments(store, 'cid', [PRIVATE])
        self.assertEqual(self.one('attachment.failed')['operation'], 'resolve')

    def test_partial_memory_search_and_missing_skill(self):
        with patch.object(user_memory_tools, '_ensure_dir'), \
                patch.object(user_memory_tools.glob_module, 'glob', return_value=[PRIVATE] * 2), \
                patch.object(user_memory_tools, 'open', create=True, side_effect=OSError(PRIVATE)):
            result = user_memory_tools.SearchMemoryTool().execute(content_pattern=PRIVATE)
        self.assertEqual(result, {'ok': True, 'matches': [], 'count': 0})
        self.assertEqual(self.one('memory.search.partial')['count'], 2)
        with tempfile.TemporaryDirectory() as root, self.assertRaises(catalog.SkillNotFoundError):
            catalog.SkillCatalog(root).uninstall(PRIVATE)
        self.assertEqual(self.one('skill.change.failed')['operation'], 'uninstall')
