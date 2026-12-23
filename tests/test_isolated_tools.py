"""只读工具的进程、协议与 glob 兼容性测试；不启动服务。"""
import glob
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from server import isolated_tools as isolated
from server.model_retry import RunCancelled
from tools.file_tools import FileInfoTool
from tools.read_tools import ListDirTool, ReadFileTool
from tools.search_tools import GlobTool, GrepTool


class IsolatedTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.events = []
        self.cancel = threading.Event()
        timeout = patch.dict(os.environ, NYALIV3_TOOL_TIMEOUT='10')
        timeout.start()
        self.addCleanup(timeout.stop)

    def execute(self, tool, **args):
        return isolated.execute_isolated(
            tool, args, cwd=self.root, cancel_event=self.cancel,
            result_consumer=lambda msg, ok=True: self.events.append((msg, ok)),
        )

    def test_exact_allowlist_and_pre_cancel(self):
        class CustomGlob(GlobTool):
            pass

        for tool in (GlobTool(), ListDirTool(), ReadFileTool(), FileInfoTool()):
            self.assertTrue(isolated.supports(tool))
        with patch.object(isolated.subprocess, 'Popen') as spawn:
            for tool in (CustomGlob(), GrepTool(), Mock(spec=ListDirTool)):
                self.assertFalse(isolated.supports(tool))
                with self.assertRaises(TypeError):
                    self.execute(tool)
            self.cancel.set()
            with self.assertRaises(RunCancelled):
                self.execute(GlobTool(), pattern='*')
            spawn.assert_not_called()
        self.assertEqual(self.events, [])

    def test_four_builtin_results_and_consumer(self):
        file = self.root / '文件 名.py'
        file.write_bytes('一\n二\n'.encode())
        result = self.execute(ListDirTool(), path=str(self.root))
        self.assertEqual(result, dict(ok=True, path=str(self.root), count=1, result=[file.name]))
        result = self.execute(FileInfoTool(), path=str(file))
        self.assertEqual(result['size_bytes'], file.stat().st_size)
        result = self.execute(GlobTool(), pattern='*.py', __cwd__='伪造目录', result_consumer=42)
        self.assertEqual(result['matches'], [str(file)])
        self.assertEqual(self.execute(ReadFileTool(), path=str(file)),
                         ReadFileTool().execute(path=str(file)))
        self.assertEqual([ok for msg, ok in self.events], [True] * 4)
        failure = self.execute(ReadFileTool(), path=str(self.root / 'missing'))
        self.assertIsInstance(failure, str)
        self.assertEqual(self.events[-1], (failure, False))

    def test_large_reply_and_no_arguments_on_command_line(self):
        file = self.root / 'private-file-name.txt'
        body = '字' * 60000
        file.write_text(body, encoding='utf-8')
        with patch.object(isolated.subprocess, 'Popen', wraps=subprocess.Popen) as spawn:
            result = self.execute(ReadFileTool(), path=str(file), line_numbers=False, max_chars=60000)
        self.assertEqual(result, body)
        self.assertNotIn(file.name, str(spawn.call_args.args[0]))

    def test_timeout_config(self):
        for value in ('', 'x', '0', '-1', 'nan', 'inf', '3601'):
            os.environ['NYALIV3_TOOL_TIMEOUT'] = value
            self.assertEqual(isolated._timeout_seconds(), 30)
        os.environ['NYALIV3_TOOL_TIMEOUT'] = '0.25'
        self.assertEqual(isolated._timeout_seconds(), 0.25)

    def _stalled_worker(self, *, cancel):
        # 只替换入口脚本；Popen、标准流、轮询、强杀及回收均走真实系统调用。
        # 不读超大输入，写了半包后停住；依赖阻塞式管道收发的实现会卡在这里。
        script = self.root / 'stalled.py'
        script.write_text(
            'import sys, time\n'
            'sys.stdout.buffer.write(b"{" + b" " * 262144)\n'
            'sys.stdout.buffer.flush()\n'
            'open(__file__ + ".ready", "w").close()\n'
            'time.sleep(15)\n', encoding='utf-8',
        )
        ready = Path(str(script) + '.ready')
        if cancel:
            # 进程已写出部分响应后才置位，排除只命中启动前取消检查的假阳性。
            self.cancel = Mock(is_set=ready.exists)
        else:
            os.environ['NYALIV3_TOOL_TIMEOUT'] = '1'
        children = []
        popen = subprocess.Popen

        def record(*args, **kwargs):
            child = popen(*args, **kwargs)
            children.append(child)
            return child

        start = time.monotonic()
        with patch.object(isolated, '__file__', str(script)), \
                patch.object(isolated.subprocess, 'Popen', side_effect=record):
            args = dict(pattern='p' * 262144)
            if cancel:
                with self.assertRaises(RunCancelled):
                    self.execute(GlobTool(), **args)
                self.assertEqual(self.events, [])
            else:
                result = self.execute(GlobTool(), **args)
                self.assertFalse(result['ok'])
                self.assertEqual(result['error_code'], 'timeout')
                self.assertEqual(self.events, [(result['msg'], False)])
        self.assertLess(time.monotonic() - start, 5)
        self.assertTrue(ready.exists())
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].returncode)  # 不替被测代码调用 poll/wait
        self.assertNotEqual(children[0].returncode, 0)

    def test_cancel_kills_and_reaps(self):
        self._stalled_worker(cancel=True)

    def test_timeout_kills_and_reaps(self):
        self._stalled_worker(cancel=False)

    @unittest.skipUnless(hasattr(os, 'mkfifo'), '需要 POSIX FIFO')
    def test_real_read_file_blocked_in_open(self):
        pipe = self.root / 'fifo'
        os.mkfifo(pipe)
        os.environ['NYALIV3_TOOL_TIMEOUT'] = '0.5'
        result = self.execute(ReadFileTool(), path=str(pipe), line_numbers=False)
        self.assertEqual(result['error_code'], 'timeout')


class GlobTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / 'root'
        for item in ('one.py', 'src/a.py', 'src/lib/b.py', 'src/.hidden.py', '.git/x.py', 'x.txt'):
            path = self.root / item
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()

    def test_stdlib_semantics(self):
        for pattern in ('**', '**/', '**/*', '**/*.py', '**/a.py', '**/.hidden.py',
                        'src/**', 'src/**/', 'src/**/?.py', '[s]rc/*/', 'src/lib/',
                        './**/*.py', '.git/*.py', '**/**/b.py', str(self.root / '**' / '*.py')):
            for recursive in (False, True):
                with self.subTest(pattern=pattern, recursive=recursive):
                    expected = [os.path.normpath(os.path.join(self.root, name)) for name in
                                glob.iglob(pattern, root_dir=self.root, recursive=recursive)]
                    result = GlobTool().execute(pattern, root_dir=str(self.root), recursive=recursive)
                    self.assertCountEqual(result['matches'], expected)
                    self.assertFalse(result['truncated'])

    def test_scan_cap_without_any_match_and_normal_result_cap(self):
        tool = GlobTool()
        result = tool.execute('**/*.py', root_dir=str(self.root), max_results=1)
        self.assertEqual((result['count'], result['returned'], result['truncated']), (3, 1, True))
        self.assertNotIn('count_is_lower_bound', result)
        tool.SCAN_LIMIT = 2
        for pattern in ('*.none', '**/*.none', '**/missing'):
            result = tool.execute(pattern, root_dir=str(self.root))
            self.assertEqual(result['matches'], [])
            self.assertTrue(result['truncated'])
            self.assertTrue(result['count_is_lower_bound'])
            self.assertIn('不完整', result['hint'])

    def _assert_no_descent(self):
        for pattern in ('**/*.py', '*/**/*.py', '**/*/*.py', 'link/**/*.py'):
            result = GlobTool().execute(pattern, root_dir=str(self.root))
            self.assertFalse(result['truncated'])
            self.assertFalse(any('link' in Path(p).relative_to(self.root).parts for p in result['matches']))
        link = str(self.root / 'link')
        leaves = GlobTool().execute('**/*', root_dir=str(self.root))['matches']
        self.assertIn(link, leaves)
        self.assertEqual(GlobTool().execute('**/*.py', root_dir=link + os.sep)['matches'], [])

    def test_symlink_cycle_is_leaf(self):
        try:
            (self.root / 'link').symlink_to(self.root, target_is_directory=True)
        except (NotImplementedError, OSError) as exc:
            self.skipTest(str(exc))
        self._assert_no_descent()

    @unittest.skipUnless(os.name == 'nt', '仅 Windows 有 junction')
    def test_windows_junction_is_leaf(self):
        import _winapi
        if not hasattr(_winapi, 'CreateJunction'):
            self.skipTest('当前 Python 无 CreateJunction')
        _winapi.CreateJunction(str(self.root / 'src'), str(self.root / 'link'))
        self._assert_no_descent()


if __name__ == '__main__':
    unittest.main()
