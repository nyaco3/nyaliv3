"""离线验证：独立临时数据库、可控单调时钟；不访问生产文件或网络。"""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from filelock import Timeout
from flask import Flask, g
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from observability import snapshot
from server import auth_keys, db, settings
from server.auth import AuthError, errors, install_auth
from server.auth.credentials import KeyStore, Snapshot
from server.auth.state import StateStore
from server.conversations import ConversationStore, HistoryConflict


PRIVATE = 'private-value-must-never-be-logged'
INVOCATION = 'a' * 32


class StorageLoggingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / PRIVATE
        self.records = []
        for module in (db, errors):
            self.enterContext(patch.object(module, 'emit', self.record))

    def record(self, event, *, level='INFO', exc=None, **fields):
        # 中央 exc 通道只验证对象类型，绝不把含 SQL/参数的异常转换为字符串。
        self.records.append((event, level, type(exc) if exc is not None else None,
                             {**snapshot(), **fields}))

    def tearDown(self):
        for event, level, exc_type, fields in self.records:
            self.assertEqual(level, level.upper())
            if exc_type is not None:
                self.assertTrue(issubclass(exc_type, BaseException))
            self.assertNotIn(PRIVATE, repr((event, fields)))
            self.assertNotRegex(repr(fields), r'BEGIN IMMEDIATE|INSERT INTO|UPDATE sessions|SELECT ')

    def events(self, event):
        return [fields for name, _, _, fields in self.records if name == event]

    def store(self, cls=ConversationStore):
        store = cls(self.root / 'test.db')
        self.addCleanup(store._engine.dispose)
        return store

    def conversation(self):
        store = self.store()
        cid = store.create('test', PRIVATE, 'high', True)['id']
        return store, cid

    def test_initialization_and_normal_hot_path(self):
        store, cid = self.conversation()
        prefs = self.store(settings.SettingsStore)
        self.assertEqual([e['kind'] for e in self.events('storage.initialized')],
                         ['conversations', 'settings'])
        self.records.clear()
        store.set_state(cid, PRIVATE, PRIVATE, PRIVATE)
        self.assertEqual(store.get_state(cid, PRIVATE, PRIVATE), PRIVATE)
        with self.assertRaises(HistoryConflict):
            store.get_history_page(cid, before=0, revision=99)
        self.assertEqual(prefs.get_permission(), settings.DEFAULT_PERMISSION)
        self.assertFalse(self.records)
        with patch('server.settings.create_engine', side_effect=OSError(PRIVATE)):
            with self.assertRaises(OSError):
                self.store(settings.SettingsStore)
        self.assertEqual(self.events('storage.init.failed')[0]['kind'], 'settings')

    def test_deferred_subagent_history_keeps_group_and_latest_todos(self):
        store, cid = self.conversation()
        todos = [{'key': 't1', 'value': {'title': 'test', 'status': 'completed'}}]
        old = {'type': 'state', 'namespace': 'todo', 'data': [{'key': 'old'}]}
        events = [old, {**old, 'data': todos}, {'type': 'content', 'content': PRIVATE},
                  {'type': 'state', 'namespace': 'other', 'data': []}]
        record = {'id': 'child', 'group_id': 'batch', 'group_size': 2, 'events': events}
        cleared = {'id': 'second', 'events': [old, {**old, 'data': []}]}
        store.save_messages(cid, [{'role': 'subagent', 'content': json.dumps(item)}
                                  for item in (record, cleared, {'id': 'legacy', 'events': []})])
        page = store.get_history_page(cid)
        first, second, legacy = page['messages']
        self.assertTrue(first['detail_deferred'])
        self.assertEqual(json.loads(first['content']), {**record, 'events': [], 'todos': todos})
        self.assertEqual(json.loads(second['content'])['todos'], [])
        self.assertEqual(json.loads(legacy['content']), {'id': 'legacy', 'events': []})
        detail = store.get_history_message(cid, 0, page['history_revision'])
        self.assertEqual(json.loads(detail['content']), record)

    def test_lock_and_slow_thresholds_emit_once_after_transaction(self):
        store, cid = self.conversation()
        self.records.clear()
        for wait, total, event in ((249, 999, None), (250, 999, 'storage.lock.wait'),
                                   (250, 1000, 'storage.transaction.slow')):
            with self.subTest(wait=wait, total=total):
                with patch.object(db, 'monotonic_ns', side_effect=[0, 0, wait * 10**6, total * 10**6]):
                    store.update(cid, expected_history_revision=0, title=PRIVATE)
                self.assertEqual([r[0] for r in self.records], [event] if event else [])
                if event:
                    fields = self.events(event)[0]
                    self.assertEqual((fields['wait_ms'], fields['elapsed_ms']), (wait, total))
                    self.assertEqual(fields['conversation_id'], cid)
                self.records.clear()

    def test_begin_and_commit_errors_preserve_rollback_and_no_false_success(self):
        store, cid = self.conversation()
        with patch.object(Session, 'execute', side_effect=RuntimeError(PRIVATE)):
            with self.assertRaises(RuntimeError):
                store.set_state(cid, PRIVATE, PRIVATE, PRIVATE)
        self.assertEqual(self.events('storage.begin.failed')[0]['operation'], 'set_state')
        with patch.object(Session, 'commit', side_effect=RuntimeError(PRIVATE)):
            with self.assertRaises(RuntimeError):
                store.save_unknown_usage(cid, invocation_id=INVOCATION, reason=PRIVATE)
        failed = self.events('storage.commit.failed')
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]['invocation_id'], INVOCATION)
        self.assertFalse(self.events('storage.usage.written'))
        self.assertIsNone(store.get(cid)['usage'])
        with self.assertRaises(RuntimeError):
            with store._immediate_session():
                raise RuntimeError(PRIVATE)
        self.assertEqual(len(self.events('storage.transaction.failed')), 1)

    def test_real_constraint_error_is_not_formatted_or_swallowed(self):
        store = self.store()
        with self.assertRaises(IntegrityError):
            store.set_state(PRIVATE, PRIVATE, PRIVATE, PRIVATE)
        self.assertEqual(self.events('storage.commit.failed')[0]['operation'], 'set_state')
        self.assertIsNone(store.get_state(PRIVATE, PRIVATE, PRIVATE))

    def test_usage_idempotence_and_no_free_text(self):
        store, cid = self.conversation()
        first = store.save_unknown_usage(cid, invocation_id=INVOCATION, reason=PRIVATE, label=PRIVATE)
        again = store.save_unknown_usage(cid, invocation_id=INVOCATION, reason=PRIVATE)
        self.assertEqual(len(again['history']), 1)
        self.assertEqual(first['history'], again['history'])
        self.assertEqual(first['history'][0]['reason'], PRIVATE)
        self.assertEqual(self.events('storage.usage.written')[0]['status'], 'unknown')
        self.assertEqual(self.events('storage.usage.deduplicated')[0]['invocation_id'], INVOCATION)
        store.save_unknown_usage(cid, invocation_id=PRIVATE, reason=PRIVATE)
        self.assertNotIn('invocation_id', self.events('storage.usage.written')[-1])
        self.assertIsNone(store.save_unknown_usage(PRIVATE))
        self.assertEqual(self.events('storage.usage.skipped')[0]['status'], 'missing')
        with patch('server.conversations.compute_cost_known', return_value=1.25):
            data = store.save_usage(cid, {'total_hit': 10}, invocation_id='b' * 32, label=PRIVATE)
        self.assertEqual(data['total_hit'], 10)
        self.assertEqual(data['total_cost'], 1.25)
        self.assertEqual(self.events('storage.usage.written')[-1]['status'], 'known')

    def test_settings_fallback_keeps_manual_confirmation_and_defaults(self):
        store = self.store(settings.SettingsStore)
        store.set('permission', 'mode', PRIVATE)
        self.assertEqual(store.get_permission(), settings.DEFAULT_PERMISSION)
        store.set('personalization', 'theme', PRIVATE)
        store.set('personalization', 'density', PRIVATE)
        self.assertEqual(store.get_personalization(), settings.DEFAULT_PERSONALIZATION)
        with settings.use_settings_store(store), patch.object(store, 'get', side_effect=OSError(PRIVATE)):
            self.assertEqual(settings.current_permission(), settings.DEFAULT_PERMISSION)
            self.assertEqual(settings.current_subagent_models(), [])
        fallbacks = self.events('storage.settings.fallback')
        self.assertEqual([e['reason'] for e in fallbacks],
                         ['invalid_mode', 'invalid_value', 'read_failed', 'read_failed'])
        self.assertEqual(fallbacks[1]['count'], 2)

    def auth_state(self):
        state = StateStore(self.root / 'auth.db')
        # 仅测试状态层，不调用签名验证或写入真实凭据文件。
        credential = dict(id=PRIVATE, type='p256', public_key={}, created_at=1)
        state.sync_trust(Snapshot(PRIVATE, (credential,)))
        return state, credential

    def test_session_lifecycle_no_validation_noise_and_audit_unchanged(self):
        state, credential = self.auth_state()
        row, token = state.create_session(credential, 'web')
        sid = row['id']
        before = len(self.records)
        for _ in range(3):
            self.assertEqual(state.validate_session(token, 'web')['id'], sid)
        self.assertEqual(len(self.records), before)
        state.reauthenticate(sid, PRIVATE)
        state.revoke(sid, reason=PRIVATE)
        state.revoke(sid)
        self.assertEqual(len(self.events('auth.session.created')), 1)
        self.assertEqual(len(self.events('auth.session.reauthenticated')), 1)
        self.assertEqual([e['reason'] for e in self.events('auth.session.revoked')], ['other'])
        with state.connection() as conn:
            rows = conn.execute('SELECT event, detail FROM audit ORDER BY id').fetchall()
        self.assertEqual([r['event'] for r in rows], ['login', 'reauth', 'session_revoked'])
        self.assertEqual(json.loads(rows[-1]['detail']), {'reason': PRIVATE})
        for secret in (sid, token, row['token_hash']):
            self.assertNotIn(secret, repr(self.records))

    def test_audit_failure_rolls_back_login_and_propagates(self):
        state, credential = self.auth_state()
        with patch.object(state, '_write_audit', side_effect=sqlite3.OperationalError(PRIVATE)):
            with self.assertRaises(AuthError) as caught:
                state.create_session(credential, 'web')
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(state.sessions(), [])
        self.assertEqual(len(self.events('auth.audit.failed')), 1)
        self.assertFalse(self.events('auth.session.created'))
        with patch.object(state, 'cleanup', side_effect=RuntimeError(PRIVATE)):
            with self.assertRaises(RuntimeError):
                state.audit(PRIVATE, detail={'reason': PRIVATE})
        self.assertEqual(len(self.events('auth.audit.failed')), 2)
        with state.connection() as conn:
            self.assertEqual(conn.execute('SELECT count(*) FROM audit').fetchone()[0], 0)

    def test_http_and_stream_rejections_keep_response_contract(self):
        app = Flask(__name__)
        service = install_auth(app, dict(mode='authenticated', key_file=self.root / 'keys.json',
                                         state_file=self.root / 'auth.db'))
        response = app.test_client().get('/api/auth/status', headers={'Host': PRIVATE + '.invalid'})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()['code'], 'host_forbidden')
        with app.test_request_context():
            g.auth_token, g.auth_client = PRIVATE, 'web'
            check = service.capture_stream_check()
        with patch.object(service, 'validate_token', side_effect=AuthError('session_revoked', PRIVATE, 401)):
            self.assertEqual(check(), dict(type='auth_required', code='session_revoked', status=401, content=PRIVATE))
        self.assertEqual([e['error_code'] for e in self.events('auth.rejected')],
                         ['host_forbidden', 'session_revoked'])

    def test_file_lock_and_cli_errors_are_sanitized(self):
        keys = KeyStore(self.root / 'keys.json')
        keys.lock = MagicMock()
        keys.lock.__enter__.side_effect = Timeout(PRIVATE)
        with self.assertRaises(AuthError) as caught:
            keys.read()
        self.assertEqual(caught.exception.status, 503)
        self.assertEqual(self.events('auth.keys.lock.failed')[0]['reason'], 'timeout')
        with patch('builtins.print'):
            self.assertEqual(auth_keys.main(['--file', str(keys.path), 'add', '--public-key',
                                             str(self.root / 'absent'), '--name', PRIVATE]), 2)
        self.assertEqual(self.events('auth.rejected')[0]['operation'], 'cli')

    def test_telemetry_failure_does_not_change_storage_or_auth(self):
        store, cid = self.conversation()
        state, credential = self.auth_state()
        with patch.object(db, 'emit', Mock(side_effect=RuntimeError(PRIVATE))), \
                patch.object(errors, 'emit', Mock(side_effect=RuntimeError(PRIVATE))):
            self.assertIsNotNone(store.save_unknown_usage(cid, invocation_id=INVOCATION))
            row, token = state.create_session(credential, 'web')
            self.assertEqual(state.validate_session(token, 'web')['id'], row['id'])


if __name__ == '__main__':
    unittest.main()
