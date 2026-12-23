"""Offline integration tests for real sinks, Flask streams and model retries."""
import io
import json
import logging
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask, Response
from observability import bind, configure, emit, network_call, shutdown, snapshot, watch_tool
from observability.web import install


class DiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.console = self.enterContext(redirect_stderr(io.StringIO()))
        self.addCleanup(shutdown)

    def rows(self, filename='app'):
        return [json.loads(s) for s in (self.root / (filename + '.jsonl')).read_text('utf8').splitlines()]

    def test_redaction_single_writer_and_error_routing(self):
        handlers = list(logging.root.handlers)
        writer = configure(self.root, level='INFO')
        self.assertIs(configure(self.root), writer)
        secret = 'sk-private-CANARY'
        with bind(invocation_id='a' * 32, pending_id=secret, model=secret):
            try:
                raise ValueError('https://private.invalid/' + secret)
            except ValueError as exc:
                emit('model.request.failed', level='ERROR', exc=exc, url=secret, cmd=secret,
                     stdin=secret, content=secret, tool=secret, reason=secret, http_status=401)
            emit('model.request.response', level='DEBUG')
        self.assertEqual(snapshot(), {})
        logging.getLogger('test.foreign').warning(secret)
        shutdown()
        self.assertFalse(writer.thread.is_alive())
        self.assertEqual(handlers, logging.root.handlers)
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(self.rows('error'), rows)
        self.assertEqual(self.rows('model'), rows)
        self.assertNotIn(secret, repr(rows))
        self.assertNotIn('private.invalid', repr(rows))
        self.assertEqual(rows[0]['invocation_id'], 'a' * 32)
        self.assertEqual(rows[0]['error_type'], 'ValueError')
        self.assertTrue(rows[0]['stack'])

    def test_workers_have_independent_contexts(self):
        configure(self.root, level='INFO')
        def job(i):
            with bind(run_id=f'{i:032x}'):
                emit('run.started', count=i)
            self.assertEqual(snapshot(), {})
        with ThreadPoolExecutor(6) as pool:
            list(pool.map(job, range(80)))
        shutdown()
        self.assertEqual({int(r['run_id'],16):r['count'] for r in self.rows()}, {i:i for i in range(80)})

    def test_rotation(self):
        configure(self.root, max_bytes=400, backups=2, level='INFO')
        for n in range(30):
            emit('run.finished', count=n)
        shutdown()
        self.assertEqual(len(list(self.root.glob('app.jsonl*'))), 3)
        self.assertEqual(self.rows()[-1]['count'], 29)

    def test_writer_failure_falls_back_without_recursion(self):
        bad = self.root / 'not-a-folder'
        bad.touch()
        configure(bad, level='INFO')
        for _ in range(3):
            emit('service.starting', password='CANARY')
        shutdown()
        self.assertEqual(self.console.getvalue().count('diagnostics.sink_unavailable'), 1)
        self.assertNotIn('CANARY', self.console.getvalue())
        self.assertIn('service.starting', self.console.getvalue())

    def test_full_queue_does_not_block_and_reserves_error_slot(self):
        from observability.config import _Writer
        original = _Writer._publish
        blocked, release = threading.Event(), threading.Event()
        def stalled(writer, data):
            blocked.set()
            release.wait(3)
            original(writer, data)
        with patch.object(_Writer, '_publish', stalled):
            configure(self.root, capacity=8, level='INFO')
            emit('run.started')
            self.assertTrue(blocked.wait(1))
            try:
                for i in range(50):
                    emit('run.queued', count=i)
                emit('storage.commit.failed', level='ERROR')
            finally:
                release.set()
            shutdown()
        self.assertEqual(self.rows('error')[0]['event'], 'storage.commit.failed')
        self.assertTrue(any(r['event']=='diagnostics.dropped' and r['count']>0 for r in self.rows()))

    def test_cancel_wait_has_tool_context(self):
        cancel = threading.Event()
        cancel.set()
        configure(self.root, level='INFO')
        with bind(tool='shell_exec'), watch_tool(cancel):
            emit('tool.started')
            deadline = time.monotonic() + 3
            while 'tool.cancel_wait' not in self.console.getvalue() and time.monotonic() < deadline:
                time.sleep(0.02)
        shutdown()
        self.assertEqual([r['tool'] for r in self.rows() if r['event']=='tool.cancel_wait'], ['shell_exec'])

    def test_wsgi_disconnect_and_early_rejection(self):
        app = Flask(__name__)
        @app.before_request
        def check():
            from flask import request
            if request.method == 'POST':
                return 'no', 403
        @app.route('/stream/<name>', methods=['GET', 'POST'])
        def stream(name):
            def body():
                emit('run.started')
                yield 'one'
                yield 'two'
            return Response(body())
        install(app)
        install(app)
        configure(self.root, level='DEBUG')
        client = app.test_client()
        response = client.get('/stream/CANARY?token=CANARY', buffered=False)
        self.assertEqual(snapshot(), {})
        response.close()
        self.assertEqual(client.post('/stream/CANARY', buffered=True).status_code, 403)
        shutdown()
        rows = self.rows()
        self.assertNotIn('CANARY', repr(rows))
        self.assertEqual([r['event'] for r in rows], ['run.started','http.request.disconnected','http.request.completed'])
        self.assertEqual(rows[0]['request_id'], rows[1]['request_id'])
        self.assertNotEqual(rows[0]['request_id'], rows[2]['request_id'])
        self.assertEqual(rows[-1]['route'], '/stream/<name>')
        self.assertEqual(rows[-1]['http_status'], 403)

    def test_runtime_cancel_releases_worker_and_conversation(self):
        from message import MessageSeq
        from server import engine, isolated_tools
        from server.runtime.manager import RunManager
        from tools.read_tools import ListDirTool
        configure(self.root, level='INFO')
        script = self.root / 'stuck.py'
        script.write_text('import time\nopen(__file__+".ready","w").close()\ntime.sleep(12)\n', encoding='ascii')
        ready = Path(str(script) + '.ready')
        runtime = RunManager(max_workers=1)
        self.addCleanup(runtime.shutdown, wait=True)
        prompt = SimpleNamespace(get_tool_by_name=lambda name: ListDirTool())
        call = {'id': 'a', 'function': {'name': 'list_dir', 'arguments': '{"path":"CANARY"}'}}
        def factory(run):
            return engine._execute_one_tool(MessageSeq(), prompt, call, conversation_id='conv',
                                            cwd=str(self.root), cancel_event=run.cancel)
        with patch.object(isolated_tools, '__file__', str(script)), patch.dict('os.environ', NYALIV3_TOOL_TIMEOUT='10'):
            run, _ = runtime.submit('conv', factory)
            deadline = time.monotonic() + 4
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(ready.exists())
            self.assertTrue(runtime.cancel('conv')[0])
            runtime._executor.submit(snapshot).result(timeout=3)
            self.assertEqual(run.status, 'cancelled')
        following, _ = runtime.submit('conv', lambda run: iter(()))
        runtime._executor.submit(snapshot).result(timeout=3)
        self.assertEqual(following.status, 'done')
        shutdown()
        rows = self.rows()
        self.assertNotIn('CANARY', repr(rows))
        self.assertEqual([r['event'] for r in rows if r['event'] == 'tool.cancelled'], ['tool.cancelled'])

    def test_retry_to_real_files(self):
        from client import ModelAPIError
        from message import MessageSeq
        from server import engine, model_retry
        configure(self.root, level='INFO')
        def post(url, **kwargs):
            return SimpleNamespace(status_code=502)
        def failure():
            network_call('model.stream', post, 'https://CANARY.invalid', stream=True)
            raise ModelAPIError('CANARY', status=502)
            yield
        def success():
            yield {'type':'content', 'content':'CANARY'}
            yield {'type':'finish','content':'stop'}
            yield {'type':'usage','usage':{'completion_tokens':3,'total_tokens':3}}
        with (patch.object(engine, 'model_config', return_value={'api_type':'chat'}),
              patch.object(engine, 'model_context', return_value=100),
              patch.object(engine, 'compute_cost_known', return_value=0.0),
              patch.object(model_retry, 'backoff_delay', return_value=0),
              patch.object(engine, 'stream_completions', side_effect=[failure(),success()]),
              bind(root_run_id='a'*32)):
            list(engine._stream_model_round(MessageSeq(), SimpleNamespace(), tools=[], model='demo',
                 effort='high', thinking=False, outcome=engine._RoundOutcome(), round_no=1,
                 cache={'key':'CANARY'}, usage=engine._UsageRecorder(None,'conv','demo')))
        shutdown()
        rows = self.rows('model')
        events = {row['event']:row for row in rows}
        self.assertNotIn('CANARY', repr(rows) + self.console.getvalue())
        self.assertEqual(events['network.response']['invocation_id'], events['model.request.failed']['invocation_id'])
        self.assertEqual(events['model.request.failed']['http_status'], 502)
        self.assertEqual(events['model.retry.recovered']['retries'], 1)
        self.assertEqual(events['model.usage.received']['output_tokens'], 3)
        self.assertEqual(len({r['invocation_id'] for r in rows if r['event']=='model.request.started'}), 2)
        self.assertEqual({r['root_run_id'] for r in rows}, {'a'*32})
