"""引擎边界离线回归：不请求供应商，不读用户文件，不拉起子进程。"""
import json
import threading
import unittest
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from types import SimpleNamespace
from unittest.mock import Mock, patch

from client import ModelAPIError, _responses_input, api_messages
from message import MessageSeq
from server import engine, model_retry
from tools.read_tools import ReadFileTool


SECRET = 'https://private.invalid/never-log-this'
STOP = {'type': 'finish', 'content': 'stop'}


def stream(*items):
    for item in items:
        if isinstance(item, BaseException):
            raise item
        yield item


class EngineLoggingTests(unittest.TestCase):
    def setUp(self):
        self.emit = self.enterContext(patch.object(engine, 'emit'))
        self.seq = MessageSeq()
        self.cancel = threading.Event()
        self.prompt = SimpleNamespace(build_tools=lambda: [], get_tool_by_name=lambda name: None)

    def tearDown(self):
        self.assertNotIn(SECRET, repr(self.emit.call_args_list))

    def events(self, event):
        return [call.kwargs for call in self.emit.call_args_list if call.args[0] == event]

    def one(self, event):
        rows = self.events(event)
        self.assertEqual(len(rows), 1, event)
        return rows[0]


class ModelLoggingTests(EngineLoggingTests):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(engine, 'model_config', return_value={'api_type': 'chat'}))
        self.enterContext(patch.object(engine, 'model_context', return_value=100))
        self.enterContext(patch.object(engine, 'compute_cost_known', return_value=0.0))
        self.enterContext(patch.object(model_retry, 'backoff_delay', return_value=0.0))
        self.adapter = self.enterContext(patch.object(engine, 'stream_completions'))
        self.usage = engine._UsageRecorder(None, 'conv', 'demo')
        self.outcome = engine._RoundOutcome()

    def model_round(self, *streams):
        self.adapter.side_effect = streams
        return engine._stream_model_round(
            self.seq, self.prompt, tools=[], model='demo', effort='high', thinking=True,
            outcome=self.outcome, round_no=3, cache={'key': SECRET}, usage=self.usage,
            cancel_event=self.cancel,
        )

    def test_partial_retry_and_credential_switch_match_billing_without_context_leak(self):
        current = ContextVar('invocation', default=None)
        seen = []

        @contextmanager
        def bind(**fields):
            token = current.set(fields['invocation_id'])
            try:
                yield
            finally:
                current.reset(token)

        def second_attempt():
            seen.append(current.get())
            yield {'type': '_prompt_cache_reset', 'key': SECRET}
            seen.append(current.get())
            yield {'type': 'content', 'content': 'tail'}
            yield STOP
            yield {'type': 'usage', 'usage': {'total_tokens': 10}}

        items = []
        with patch.object(engine, 'bind', bind):
            first = stream({'type': 'content', 'content': SECRET}, ModelAPIError(SECRET, status=429))
            for item in self.model_round(first, second_attempt()):
                self.assertIsNone(current.get())
                items.append(item)
        started = self.events('model.request.started')
        ids = [row['invocation_id'] for row in started]
        self.assertEqual(len(set(ids)), 3)
        self.assertEqual(seen, ids[1:])
        self.assertEqual([row['attempt'] for row in started], [1, 2, 2])
        self.assertEqual([item['usage']['invocation_id'] for item in items if item['type'] == 'usage'], ids)
        failed, switched = self.events('model.request.interrupted')
        self.assertEqual((failed['http_status'], failed['partial']), (429, True))
        self.assertEqual(switched['reason'], 'credential_switch')
        self.assertEqual(self.one('model.retry.scheduled')['error_code'], model_retry.CODE_RATE_LIMITED)
        self.assertEqual(self.one('model.retry.woken')['reason'], 'timer')
        self.assertEqual(self.one('model.retry.recovered')['retries'], 1)
        self.assertTrue(self.one('model.request.completed')['usage_received'])
        self.assertEqual(self.one('model.round.finished')['round'], 3)
        self.assertEqual(items[-1], STOP)
        self.assertEqual(self.outcome.content, SECRET + 'tail')
        self.assertEqual(self.seq.to_list(), [])

    def test_manual_wake(self):
        control = model_retry.RetryControl()
        with model_retry.use_retry_control(control), patch.object(model_retry, 'backoff_delay', return_value=10):
            for item in self.model_round(stream(ConnectionError(SECRET)), stream(STOP)):
                if item['type'] == 'retry':
                    self.assertTrue(control.wake(item['retry_id']))
        self.assertEqual(self.one('model.retry.woken')['reason'], 'manual')
        self.assertEqual(self.one('model.request.failed')['attempt'], 1)

    def test_cancel_during_retry_never_resends(self):
        gen = self.model_round(stream(ConnectionError(SECRET)))
        with self.assertRaises(engine.RunCancelled):
            for item in gen:
                if item['type'] == 'retry':
                    self.cancel.set()
        self.assertEqual(self.adapter.call_count, 1)
        self.assertEqual(self.one('model.retry.cancelled')['retries'], 1)
        self.assertFalse(self.events('model.retry.woken'))
        self.assertEqual(self.one('model.round.finished')['status'], 'cancelled')

    def test_cancel_during_stream_does_not_mask_billing_failure(self):
        gen = self.model_round(stream({'type': 'content', 'content': SECRET}, STOP))
        next(gen)
        self.cancel.set()
        with patch.object(self.usage, 'record_unknown', side_effect=OSError(SECRET)), self.assertRaises(engine.RunCancelled):
            next(gen)
        self.assertTrue(self.one('model.request.cancelled')['partial'])
        self.assertFalse(self.one('model.usage.failed')['usage_received'])
        self.assertFalse(self.events('model.retry.scheduled'))

    def test_close_during_subagent_stream_settles_once_and_does_not_yield(self):
        self.usage = engine._UsageRecorder(None, 'conv', 'demo', scope=engine.SCOPE_SUBAGENT, scope_id='child')
        source = self.model_round(stream({'type': 'content', 'content': SECRET}, STOP))
        gen = engine._forward_subagent_events(source, 'child', [])
        with patch.object(self.usage, 'record_unknown', wraps=self.usage.record_unknown) as settle:
            self.assertEqual(next(gen)['id'], 'child')
            gen.close()
        interrupted = self.one('model.request.interrupted')
        self.assertEqual(interrupted['scope_id'], 'child')
        settle.assert_called_once()
        self.assertEqual(settle.call_args.kwargs['invocation_id'], interrupted['invocation_id'])
        self.assertEqual(self.one('model.round.finished')['status'], 'interrupted')

    def test_after_finish_disconnect_does_not_resend(self):
        items = list(self.model_round(stream(STOP, ConnectionError(SECRET))))
        self.assertEqual(items[-1], STOP)
        self.assertEqual(self.one('model.request.interrupted')['reason'], 'after_finish')
        self.assertFalse(self.events('model.retry.scheduled'))
        self.assertEqual(self.one('model.round.finished')['status'], 'completed')

    def test_local_write_failure_is_not_a_transport_retry(self):
        gen = self.model_round(stream(STOP, {'type': 'usage', 'usage': {'total_tokens': 3}}))
        with patch.object(self.usage, 'record', side_effect=OSError(SECRET)), self.assertRaises(OSError):
            list(gen)
        self.assertTrue(self.one('model.usage.failed')['usage_received'])
        self.assertFalse(self.events('model.retry.scheduled'))

    def test_exhausted_then_manual_resume_same_round(self):
        self.seq.system('system')
        self.adapter.side_effect = [stream(TimeoutError(SECRET)), stream(STOP)]
        store = engine.PendingQuestionStore()
        with (patch.object(engine, 'pending_store', store), patch.object(engine, 'MAX_RETRIES', 0),
              patch.object(engine.compaction, 'attach_validated'),
              patch.object(engine, 'apply_run_user_messages', return_value=False)):
            initial = list(engine.run_agent(self.seq, self.prompt, 'demo', role='demo'))
            question = initial[-1]
            self.assertEqual(question['tool'], engine.MODEL_RETRY_TOOL)
            with patch.object(engine, '_prepare_pending_resume', return_value=(self.prompt, self.seq, None)):
                resumed = list(engine.resume_agent(question['id'], 'retry', None))
        self.assertEqual(store.size(), 0)
        self.assertEqual(resumed[-1], STOP)
        self.assertEqual(self.one('model.retry.exhausted')['retries'], 0)
        self.assertEqual(self.one('model.retry.manual_pending')['round'], 1)
        self.assertEqual(self.one('model.retry.manual')['reason'], 'retry')
        self.assertEqual(self.one('model.retry.recovered')['reason'], 'manual')
        self.assertEqual([row['round'] for row in self.events('model.request.started')], [1, 1])


class SubagentGroupTests(EngineLoggingTests):
    def setUp(self):
        super().setUp()
        tools = {'subagent': SimpleNamespace(streaming=True),
                 'lookup': SimpleNamespace(parallel_safe=True, spill_exempt=True, execute=lambda **kw: 'found')}
        self.prompt.get_tool_by_name = tools.get
        self.child_prompt = SimpleNamespace(build=lambda: 'system', _effective_tools=lambda: [])
        self.enterContext(patch.object(engine, 'make_subagent_prompt', return_value=self.child_prompt))
        self.enterContext(patch.object(engine, '_parallel_limit', return_value=2))
        self.enterContext(patch.object(engine, 'run_agent', self.run_child))

    @staticmethod
    def run_child(seq, *args, **kwargs):
        seq.assistant('answer')
        yield STOP

    @staticmethod
    def child(task, **options):
        args = {'type': 'read', 'task': task, **options}
        return {'id': task, 'function': {'name': 'subagent', 'arguments': json.dumps(args)}}

    def test_groups_follow_parallel_segments_without_changing_model_input(self):
        calls = [self.child('a'), {'id': 'b', 'function': {'name': 'lookup', 'arguments': '{}'}},
                 self.child('c', type='work', parallel=True), self.child('d', parallel=False),
                 self.child('e'), self.child('f'), self.child('g', parallel=False),
                 self.child('h'), {'id': 'i', 'function': {'name': 'lookup', 'arguments': '{}'}}]
        expected = MessageSeq()
        expected.assistant('', tool_calls=json.loads(json.dumps(calls)))
        self.seq.assistant('', tool_calls=calls)
        events = list(engine._execute_calls(self.seq, self.prompt, calls, model='demo'))
        records = [json.loads(m['content']) for m in self.seq.to_list() if m['role'] == 'subagent']
        self.assertEqual([r['task'] for r in records], list('acdefgh'))
        for first, second in ((records[0], records[1]), (records[3], records[4])):
            self.assertIsInstance(first['group_id'], str)
            self.assertTrue(first['group_id'])
            self.assertEqual(first['group_id'], second['group_id'])
            self.assertEqual((first['group_size'], second['group_size']), (2, 2))
        self.assertNotEqual(records[0]['group_id'], records[3]['group_id'])
        for single in (records[2], records[5], records[6]):
            self.assertNotIn('group_id', single)
            self.assertNotIn('group_size', single)
        for record in records:
            edges = [e for e in events if e.get('id') == record['id'] and 'state' in e]
            self.assertEqual([e['state'] for e in edges], ['start', 'done'])
            for event in edges:
                for key in ('group_id', 'group_size'):
                    self.assertEqual(event.get(key), record.get(key))
        for call in calls:
            expected.tool('found' if call['function']['name'] == 'lookup' else 'answer', call['id'])
        self.assertEqual(api_messages(self.seq), api_messages(expected))
        self.assertEqual(_responses_input(self.seq), _responses_input(expected))

    def test_group_survives_pending_cancel_and_manual_resume(self):
        def ask(*args, **kwargs):
            yield {'type': 'question', 'id': 'q'}
            return {'pending': True, 'id': 'q'}

        group = {'group_id': 'batch', 'group_size': 2}
        call = self.child('a', type='work', parallel=True)
        with patch.object(engine, 'run_agent', ask):
            gen = engine._execute_subagent_stream(self.seq, self.prompt, call, model='demo', ui_group=group)
            with self.assertRaises(StopIteration) as stopped:
                while True:
                    next(gen)
        store = Mock()
        engine._finish_pending_child(self.seq, call, stopped.exception.value['subagent'], store, 'conv')
        record = json.loads(self.seq.to_list()[0]['content'])
        meta = store.set_state.call_args.args[-1]
        data = {'subagent': {**meta, 'events': record['events']}, 'call': call, 'subagent_resume': (0, 1)}
        events = list(engine._resume_subagent_pending(
            data, None, self.seq, self.prompt, None,
            prepared=(self.child_prompt, engine._restore_messages(meta['messages'])),
        ))
        edges = [event for event in events if 'state' in event]
        self.assertEqual([e['state'] for e in edges], ['start', 'done'])
        for item in [record, *edges, json.loads(self.seq.to_list()[0]['content'])]:
            self.assertEqual({key: item[key] for key in group}, group)
        self.assertEqual(self.seq.to_list()[1]['content'], 'answer')


class ToolLoggingTests(EngineLoggingTests):
    def setUp(self):
        super().setUp()
        self.tool = ReadFileTool()
        self.prompt.get_tool_by_name = lambda name: self.tool
        self.isolated = self.enterContext(patch.object(engine, 'execute_isolated'))
        self.watch = self.enterContext(patch.object(engine, 'watch_tool', side_effect=lambda signal: nullcontext()))

    def call(self, call_id='a'):
        return {'id': call_id, 'function': {'name': 'read_file', 'arguments': json.dumps({'path': SECRET + call_id})}}

    def execute(self):
        return list(engine._execute_one_tool(self.seq, self.prompt, self.call(), cwd=SECRET, cancel_event=self.cancel))

    def test_whitelisted_tool_uses_isolation_and_preserves_result(self):
        def run(tool, args, *, cwd, cancel_event, result_consumer):
            self.assertIs(tool, self.tool)
            self.assertEqual(args, {'path': SECRET + 'a'})
            self.assertEqual(cwd, SECRET)
            self.assertIs(cancel_event, self.cancel)
            result_consumer(SECRET, True)
            return {'ok': True, 'data': SECRET}

        self.isolated.side_effect = run
        with patch.object(ReadFileTool, 'execute') as direct:
            event, = self.execute()
            direct.assert_not_called()
        self.watch.assert_called_once_with(self.cancel)
        self.assertEqual(event['content'], SECRET)
        self.assertEqual(self.seq.to_list()[0]['content'], event['raw_json'])
        self.assertEqual(self.one('tool.completed')['kind'], 'isolated')

    def test_timeout_is_a_failed_tool_not_a_cancel(self):
        self.isolated.return_value = {'ok': False, 'error_code': 'timeout'}
        event, = self.execute()
        self.assertFalse(event['ok'])
        self.assertEqual(json.loads(self.seq.to_list()[0]['content']), self.isolated.return_value)
        self.assertEqual(self.one('tool.failed')['error_code'], 'timeout')
        self.assertFalse(self.events('tool.completed'))

    def test_cancel_propagates_without_fabricating_a_serial_result(self):
        self.isolated.side_effect = engine.RunCancelled(SECRET)
        with self.assertRaises(engine.RunCancelled):
            self.execute()
        self.assertEqual(self.seq.to_list(), [])
        self.assertEqual(self.one('tool.cancelled')['tool_call_id'], 'a')

    def test_parallel_cancel_joins_and_closes_started_calls_in_order(self):
        def run(tool, args, *, cancel_event, **kwargs):
            if args['path'].endswith('b'):
                self.cancel.set()
                model_retry.ensure_not_cancelled(cancel_event)
            return 'completed'

        self.isolated.side_effect = run
        calls = [self.call('a'), self.call('b')]
        with patch.object(engine, '_parallel_limit', return_value=2), self.assertRaises(engine.RunCancelled):
            list(engine._execute_calls(self.seq, self.prompt, calls, cancel_event=self.cancel))
        replies = self.seq.to_list(include_tool_results=True)
        self.assertEqual([m['tool_call_id'] for m in replies], ['a', 'b'])
        self.assertEqual(replies[0]['content'], 'completed')
        self.assertFalse(replies[1]['tool_results'][0]['ok'])
        self.assertEqual(self.one('tool.parallel.joined')['status'], 'stopped')

    def test_confirm_then_denied_never_uses_isolated_execute(self):
        def resume(answer, *, result_consumer, **kwargs):
            result_consumer(SECRET, False)
            return {'ok': False}

        self.tool = SimpleNamespace(web_interactive=True, confirm_interactive=True,
                                    confirm_payload=lambda args: {}, resume_execute=resume)
        with patch.object(engine, 'current_permission', return_value={'mode': 'ask'}):
            confirm, = self.execute()
        self.assertEqual(self.one('tool.pending')['pending_id'], confirm['id'])
        self.assertEqual(self.seq.to_list(), [])
        events = engine._apply_pending_answer(self.seq, self.prompt, self.call(), '拒绝', SECRET,
                                              cancel_event=self.cancel)
        self.assertFalse(events[0]['ok'])
        self.assertEqual(self.one('tool.rejected')['reason'], 'denied')
        self.watch.assert_called_once_with(self.cancel)
        self.isolated.assert_not_called()

    def test_persistence_failure_preserves_original_exception(self):
        self.seq.user(SECRET)
        error = OSError(SECRET)
        store = SimpleNamespace(save_messages=Mock(side_effect=error))
        with self.assertRaises(OSError) as raised:
            engine._persist_conversation(self.seq, store, 'conv')
        self.assertIs(raised.exception, error)
        self.assertEqual(self.one('conversation.persist_failed')['conversation_id'], 'conv')

    def test_same_name_plugin_stays_inline_even_if_observers_fail(self):
        self.tool = SimpleNamespace(name='read_file', execute=Mock(return_value='ok'))
        self.emit.side_effect = OSError(SECRET)
        self.watch.side_effect = RuntimeError(SECRET)
        with patch.object(engine, 'bind', side_effect=RuntimeError(SECRET)):
            event, = self.execute()
        self.assertTrue(event['ok'])
        self.assertIs(self.tool.execute.call_args.kwargs['__message_seq__'], self.seq)
        self.isolated.assert_not_called()


if __name__ == '__main__':
    unittest.main()
