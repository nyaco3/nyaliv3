"""Offline checks for runtime telemetry and the unchanged public event contract."""
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from flask import Flask

from observability import bind, snapshot
from server import activity, api, app, pending, scheduler
from server.runtime import manager


SECRET = 'never-log-this-private-text'
CID = 'c' * 32
QID = 'a' * 32
REQUEST = 'b' * 32


class RuntimeLoggingTests(unittest.TestCase):
    def setUp(self):
        self.records = []
        self.lock = threading.Lock()
        for module in (manager, pending, scheduler, activity, api, app):
            self.enterContext(patch.object(module, 'emit', self.record))
        self.store = pending.PendingQuestionStore()
        self.runtime = manager.RunManager(
            max_workers=1, buffer_events=3,
            pending_probe=self.store.contains, pending_drop=self.store.pop,
        )
        self.addCleanup(self.runtime.shutdown, wait=True)

    def record(self, event, *, level='INFO', exc=None, **fields):
        # Exception objects go through the central exc channel, never str(exc).
        with self.lock:
            self.records.append((event, level, exc, {**snapshot(), **fields}))

    def tearDown(self):
        for event, level, exc, fields in self.records:
            self.assertNotIn(SECRET, repr((event, level, fields)))
            self.assertEqual(level, level.upper())
            if exc is not None:
                self.assertIsInstance(exc, BaseException)

    def events(self, name):
        return [fields for event, _, _, fields in self.records if event == name]

    def drain(self):
        # A barrier in the same single-worker pool waits for finalization and
        # samples its context after the Run has relinquished the thread.
        return self.runtime._executor.submit(snapshot).result(timeout=5)

    def question(self, run):
        self.store.put(QID, {'messages': [SECRET]})
        yield {'type': 'question', 'id': QID, 'question': SECRET}

    def test_resume_links_root_but_uses_new_request_and_cleans_worker(self):
        contexts = []

        def answer(run):
            contexts.append(snapshot())
            token, _ = self.store.claim(QID)
            self.store.commit(QID, token)
            yield {'type': 'content', 'content': SECRET}

        with bind(request_id=REQUEST):
            root, _ = self.runtime.submit(CID, self.question, client_turn_id=SECRET)
        clean = self.drain()
        self.assertFalse(clean.get('run_id'))
        self.assertFalse(clean.get('request_id'))
        self.assertEqual(self.events('pending.stored')[0]['request_id'], REQUEST)
        self.assertEqual(self.events('run.waiting')[0]['pending_id'], QID)
        self.assertEqual(root.status, 'waiting_input')
        self.assertIs(root, self.runtime.submit(CID, answer, client_turn_id=SECRET)[0])
        self.assertIsNone(self.runtime.submit(CID, answer)[0])
        self.assertIsNone(self.runtime.submit(CID, answer, resume_qid='wrong')[0])
        with bind(request_id='d' * 32):
            resumed, _ = self.runtime.submit(CID, answer, kind='answer', resume_qid=QID)
        self.drain()
        self.assertEqual([e['reason'] for e in self.events('run.rejected')],
                         ['waiting_input', 'invalid_resume'])
        self.assertEqual(contexts[0]['request_id'], 'd' * 32)
        self.assertEqual(contexts[0]['conversation_id'], CID)
        self.assertEqual(contexts[0]['run_id'], resumed.id)
        self.assertEqual(contexts[0]['root_run_id'], root.id)
        self.assertNotEqual(resumed.id, root.id)
        self.assertEqual(self.events('run.finished')[0]['status'], 'done')
        self.assertNotIn('request_id', resumed.snapshot())
        self.assertFalse(self.store.contains(QID))

    def test_engine_error_does_not_change_wire_status(self):
        def factory(run):
            yield {'type': 'error', 'content': SECRET}

        run, _ = self.runtime.submit(CID, factory)
        self.drain()
        wire = list(self.runtime.subscribe(CID))
        self.assertEqual([item['type'] for item in wire], ['run_start', 'error', 'run_end'])
        self.assertEqual(wire[1]['content'], SECRET)
        self.assertEqual(wire[-1]['status'], 'done')
        self.assertIsNone(run.error)
        self.assertEqual(self.events('run.finished')[0]['status'], 'engine_error')
        self.assertEqual(len(self.events('run.engine_error')), 1)

    def test_worker_failure_and_rejections(self):
        def broken(run):
            raise RuntimeError(SECRET)

        self.assertEqual(self.runtime.submit(CID, broken, admit=lambda: SECRET), (None, SECRET))
        run, _ = self.runtime.submit(CID, broken)
        self.drain()
        self.assertEqual(run.status, 'failed')
        self.assertIn(SECRET, run.error)
        self.assertEqual(self.events('run.worker_exception')[0]['run_id'], run.id)
        self.runtime.shutdown(wait=True)
        self.assertIsNone(self.runtime.submit(CID, broken)[0])
        self.assertEqual([f['reason'] for f in self.events('run.rejected')],
                         ['admission_denied', 'closed'])

    def test_lock_wait_and_cooperative_cancel(self):
        waiting = threading.Event()

        def signal(event, **fields):
            self.record(event, **fields)
            if event == 'activity.waiting':
                waiting.set()

        with patch.object(activity, 'emit', signal):
            with activity.conversation_activity.hold(CID):
                run, _ = self.runtime.submit(CID, lambda run: iter(()))
                self.assertTrue(waiting.wait(5))
                self.assertEqual(self.runtime.cancel(CID), (True, None))
            self.drain()
        self.assertEqual(run.status, 'cancelled')
        self.assertGreaterEqual(self.events('activity.acquired')[0]['wait_ms'], 0)
        self.assertEqual(self.events('run.cancel_requested')[0]['run_id'], run.id)

    def test_cancel_waiting_failure_keeps_retryable_checkpoint(self):
        self.runtime.submit(CID, self.question)
        self.drain()
        with patch.object(self.runtime, '_pending_drop', side_effect=RuntimeError(SECRET)):
            self.assertFalse(self.runtime.cancel(CID)[0])
        self.assertEqual(self.runtime.status(CID)['status'], 'waiting_input')
        self.assertEqual(self.events('run.cancel_failed')[0]['pending_id'], QID)
        self.assertEqual(self.runtime.cancel(CID), (True, None))
        self.assertFalse(self.store.contains(QID))
        self.assertEqual(self.events('run.finished')[0]['status'], 'cancelled')

    def test_subscription_overflow_reset_revocation_and_exception(self):
        self.runtime._queue_size = 1
        ready = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def stream(run):
            yield {'type': 'content', 'content': SECRET}
            ready.set()
            release.wait(5)
            for _ in range(5):
                yield {'type': 'content', 'content': SECRET}

        self.runtime.submit(CID, stream)
        self.assertTrue(ready.wait(5))
        consumer = self.runtime.subscribe(CID)
        self.assertEqual(next(consumer)['type'], 'run_start')
        release.set()
        self.drain()
        list(consumer)
        self.assertEqual(len(self.events('run.subscription_overflow')), 1)
        self.assertEqual(list(self.runtime.subscribe(CID))[0]['type'], 'reset')
        self.assertEqual(len(self.events('run.subscription_reset')), 1)
        denial = {'type': 'error', 'content': SECRET}
        self.assertEqual(list(self.runtime.subscribe(CID, access_check=lambda: denial)), [denial])
        self.assertTrue(self.events('run.subscription_revoked'))
        with self.assertRaises(RuntimeError):
            list(self.runtime.subscribe(CID, access_check=Mock(side_effect=RuntimeError(SECRET))))
        self.assertTrue(self.events('run.subscription_failed'))
        self.assertFalse(self.runtime._buffers[CID].subs)

    def test_claim_reject_release_commit(self):
        self.store.put(QID, {'prompt': SECRET})
        with self.assertRaises(ValueError):
            self.store.claim(QID, lambda data: SECRET)
        token, _ = self.store.claim(QID)
        self.assertIsNone(self.store.claim(QID))
        self.store.release(QID, token)
        other, _ = self.store.claim(QID)
        with self.assertRaises(RuntimeError):
            self.store.commit(QID, token)
        self.store.commit(QID, other)
        self.assertEqual([e['reason'] for e in self.events('pending.claim_rejected')],
                         ['invalid_answer', 'claimed'])
        self.assertEqual(len(self.events('pending.released')), 1)
        self.assertEqual(len(self.events('pending.committed')), 1)

    def test_schedule_worker_to_runtime_and_waiting_clue(self):
        jobs = scheduler.ScheduleManager()
        task_id = jobs.create(CID, SECRET, '* * * * *', False)['id']
        jobs._executor = self.enterContext(ThreadPoolExecutor(max_workers=1))
        store = Mock()
        store.get.return_value = {'messages': []}
        jobs.configure(lambda task: app._run_scheduled_task(
            task, None, store, None, None, jobs, self.runtime))
        with patch.object(app, '_scheduled_events', side_effect=lambda *a, **kw: self.question(kw['run'])):
            with bind(request_id=REQUEST):
                jobs.trigger_now(CID, task_id)
            jobs._executor.submit(snapshot).result(timeout=5)
        self.drain()
        started = self.events('run.started')[0]
        self.assertEqual(started['request_id'], REQUEST)
        self.assertEqual(started['task_id'], task_id)
        self.assertEqual(self.events('schedule.finished')[0]['run_id'], started['run_id'])
        self.assertEqual(self.events('schedule.state_retained')[0]['pending_id'], QID)
        self.assertIsNone(jobs.trigger_now(CID, task_id))
        self.assertEqual(self.events('schedule.trigger_rejected')[0]['status'], 'waiting')
        self.assertEqual(jobs.get_namespace(CID)[0]['value']['status'], 'waiting')

    def test_dispatch_failure_does_not_rewrite_queued_state(self):
        jobs = scheduler.ScheduleManager()
        task_id = jobs.create(CID, SECRET, '* * * * *', False)['id']
        jobs._executor = Mock()
        jobs._executor.submit.side_effect = RuntimeError(SECRET)
        with self.assertRaises(RuntimeError):
            jobs.trigger_now(CID, task_id)
        self.assertEqual(self.events('schedule.dispatch_failed')[0]['task_id'], task_id)
        self.assertEqual(jobs.get_namespace(CID)[0]['value']['status'], 'queued')

    def test_local_stream_failure_logging_preserves_exception(self):
        with api._local_stream_log('chat') as observe:
            observe({'type': 'error', 'content': SECRET})
        with self.assertRaises(RuntimeError):
            with api._local_stream_log('answer', QID):
                raise RuntimeError(SECRET)
        self.assertEqual([f['status'] for f in self.events('local_stream.finished')],
                         ['engine_error', 'failed'])
        self.assertEqual(self.events('local_stream.exception')[0]['pending_id'], QID)

    def test_model_list_keeps_transport_arguments(self):
        web = Flask(__name__)
        store = web.config['MODEL_SOURCE_STORE'] = Mock()
        store._validate_connection.return_value = {'endpoint': 'https://example.invalid/v1'}
        response = Mock(status_code=200)
        response.json.return_value = {'data': []}
        with web.test_request_context('/', method='POST', json={'api_key': SECRET}), \
                patch.object(api, '_same_origin_write', return_value=None), \
                patch.object(api, 'network_call', return_value=response) as network:
            result = api.fetch_remote_models()
        network.assert_called_once_with('model.list', api.requests.get, result.get_json()['url'],
                                        headers={'Accept': 'application/json',
                                                 'Authorization': 'Bearer ' + SECRET}, timeout=(10, 30))
        self.assertEqual(result.get_json()['models'], [])


if __name__ == '__main__':
    unittest.main()
