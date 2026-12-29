"""离线覆盖调用方的日志边界、异常语义和跨线程关联，不依赖真实上游。"""
import gc
import json
import tempfile
import threading
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import artifacts
import chatgpt_oauth as auth
import client
import compaction
import media_files
import model_sources
from observability import bind, network_call, snapshot
from server import approval, title_generation as titles


PRIVATE = 'private-marker'
URL = 'https://example.invalid/' + PRIVATE
CFG = dict(api_type='completion', api_model=PRIVATE, endpoint=URL, api_key=PRIVATE)


def response(body, status=200):
    result = requests.Response()
    result.status_code = status
    result._content = body if isinstance(body, bytes) else json.dumps(body).encode()
    result._content_consumed = True
    return result


class NetworkLogging(unittest.TestCase):
    def setUp(self):
        self.events = []

    def capture(self, *modules):
        # exc 由 observability 专门处理；这里检查业务方传入的事件名与结构化字段。
        def record(event, *, exc=None, **fields):
            self.events.append((event, fields))
        for module in modules:
            self.enterContext(patch.object(module, 'emit', record))
        self.addCleanup(lambda: self.assertNotIn(PRIVATE, repr(self.events)))

    def fields(self, event):
        matches = [fields for name, fields in self.events if name == event]
        self.assertTrue(matches, event)
        return matches[-1]

    def test_stream_preserves_headers_only_and_thread_context(self):
        for cancel in (None, threading.Event()):
            with self.subTest(cancellable=cancel is not None):
                seen = []
                reply = response(b'')
                reply.iter_lines = Mock(side_effect=AssertionError('premature read'))
                session = Mock()

                def post(url, **kwargs):
                    seen.append((snapshot(), threading.get_ident(), url, kwargs))
                    return reply

                session.post = post
                before = snapshot()
                with patch.object(client, '_stream_session', return_value=session), \
                        patch.object(client, 'network_call', wraps=network_call) as logged, \
                        bind(invocation_id='a' * 32):
                    with client._open_stream(URL, headers={'Authorization': PRIVATE},
                                             timeout=(3, 4), cancel_event=cancel) as actual:
                        self.assertIs(actual, reply)
                        session.close.assert_not_called()
                self.assertEqual(logged.call_args.args[:2], ('model.stream', post))
                context, thread, url, args = seen[0]
                self.assertEqual(context['invocation_id'], 'a' * 32)
                self.assertEqual(thread != threading.get_ident(), cancel is not None)
                self.assertEqual(url, URL)
                self.assertTrue(args['stream'])
                self.assertEqual(args['headers']['Authorization'], PRIVATE)
                self.assertEqual(snapshot(), before)
                reply.iter_lines.assert_not_called()
                session.close.assert_called_once_with()

    def test_connect_error_is_same_exception_and_closes_session(self):
        failure = requests.Timeout(URL)
        session = Mock()

        def post(*args, **kwargs):
            raise failure

        session.post = post
        with self.assertRaises(requests.Timeout) as caught:
            client._post_cancellable(session, threading.Event(), URL)
        self.assertIs(caught.exception, failure)
        session.close.assert_called_once_with()

    def test_client_non_streaming_requests(self):
        cfg = dict(CFG, api_type='responses', supports_file_api=True, supports_video=True,
                   supports_image_generation=True)
        message = {'type': 'message', 'content': [{'type': 'output_text', 'text': PRIVATE}]}
        image = {'type': 'image_generation_call', 'result': PRIVATE}
        replies = [response({'ok': True}), response({'output': [image]}), response({'output': [message]})]
        with patch.object(requests, 'post', side_effect=replies) as send, \
                patch.object(client, 'network_call', wraps=network_call) as logged, \
                patch.object(client, 'api_messages', return_value=[]), \
                patch.object(media_files, 'file_id', return_value=PRIVATE), \
                patch.object(client, 'model_config', return_value=CFG) as config:
            self.assertEqual(client.completions(Mock(), model=PRIVATE), {'ok': True})
            config.return_value = cfg
            self.assertEqual(client.generate_image(PRIVATE, PRIVATE)['result'], PRIVATE)
            item = {'mime': 'video/mp4', 'name': PRIVATE}
            self.assertEqual(client.analyze_video(cfg, item, b'data', PRIVATE), PRIVATE)
        self.assertEqual([call.args[0] for call in logged.call_args_list],
                         ['model.completion', 'model.image', 'model.video'])
        self.assertEqual([call.kwargs['timeout'] for call in send.call_args_list],
                         [client.REQUEST_TIMEOUT, (10, 300), client.REQUEST_TIMEOUT])
        self.assertFalse(send.call_args.kwargs['allow_redirects'])

    def test_oauth_request_and_untrusted_error_code(self):
        self.capture(client)
        form = {'grant_type': 'refresh_token', 'refresh_token': PRIVATE}
        with patch.object(auth.requests, 'request', return_value=response({'error': 'invalid_grant'}, 400)) as send, \
                patch.object(auth, 'network_call', wraps=network_call) as logged, \
                self.assertRaises(auth.InvalidGrant):
            auth._request(URL, form=form)
        self.assertEqual(logged.call_args.args[:2], ('oauth.refresh', send))
        send.assert_called_once_with('POST', URL, data=form, headers={}, timeout=(15, 30), allow_redirects=False)
        with self.assertRaises(client.ModelAPIError):
            client._plan_error({}, {}, response({'error': PRIVATE}, 403))
        self.assertEqual(self.fields('model.plan.failed')['error_code'], 'unknown')

    def test_rotation_recovery_and_failed_remote_revoke(self):
        self.capture(auth)
        provider = 'chatgpt:' + PRIVATE + ':account'
        profile = dict(provider=provider, client=PRIVATE, sub=PRIVATE,
                       tokens=dict(scope=auth.SCOPES, expires=0, earliest=0, refresh_token=PRIVATE))
        successor = dict(access_token=PRIVATE, refresh_token=PRIVATE, id_token=PRIVATE,
                         token_type='Bearer', expires_in=3600)
        self.enterContext(patch.object(auth, '_lock', side_effect=lambda name: nullcontext()))
        self.enterContext(patch.object(auth, '_load', return_value=profile))
        self.enterContext(patch.object(auth, '_atomic'))
        with patch.object(auth, '_grant', return_value=successor) as grant, \
                patch.object(auth, 'verify_identity', side_effect=[auth.VerificationUnavailable(PRIVATE), {}]):
            with self.assertRaises(auth.VerificationUnavailable):
                auth.access_token(provider)
            self.assertEqual(self.fields('oauth.refresh.failed')['reason'], 'verification_unavailable')
            self.assertIn('rotation', profile)
            self.assertEqual(auth.access_token(provider), PRIVATE)
            grant.assert_called_once()
            self.assertEqual(self.fields('oauth.refresh.completed')['kind'], 'recover_rotation')
        with patch.object(auth, '_endpoint', side_effect=auth.OAuthError(PRIVATE)):
            self.assertFalse(auth.logout(PRIVATE))
        self.assertNotIn('tokens', profile)
        self.assertEqual(self.fields('oauth.revoke.failed')['level'], 'WARNING')

    def test_approval_schema_then_manual_fallback(self):
        self.capture(approval)
        denied = json.dumps({'decision': 'deny', 'reason': PRIVATE})
        replies = [response(PRIVATE, 422), response({'choices': [{'message': {'content': denied}}]})]
        with patch.object(approval, 'model_config', return_value=CFG), \
                patch.object(approval, 'endpoint_for', return_value=(URL, {})), \
                patch.object(approval, 'api_model_for', return_value=PRIVATE), \
                patch.object(requests, 'post', side_effect=replies) as send:
            result = approval.review_permission(PRIVATE, tool_name=PRIVATE, question=PRIVATE)
        self.assertEqual(result, json.loads(denied))
        formats = [json.loads(call.kwargs['data'])['response_format']['type'] for call in send.call_args_list]
        self.assertEqual(formats, ['json_schema', 'json_object'])
        self.assertEqual(self.fields('approval.format.fallback')['status'], 'json_object')
        self.assertEqual(self.fields('approval.fallback')['reason'], 'denied')
        with self.assertRaises(approval.ApprovalError):
            approval.review_permission('', tool_name=PRIVATE)
        self.assertEqual(self.fields('approval.fallback')['reason'], 'review_failed')

    def test_title_skip_and_compare_and_set(self):
        self.capture(titles)
        store, settings, models = Mock(), Mock(), Mock()
        models.require.return_value = CFG
        settings.get.return_value = PRIVATE
        store.finish_title.return_value = False
        submit = titles.TitleGenerator(store, settings, models)
        slots = threading.BoundedSemaphore(1)
        self.enterContext(patch.object(titles, '_SLOTS', slots))
        submit(PRIVATE, [])
        self.assertEqual(self.fields('title.skipped')['reason'], 'empty_input')
        seen = []

        def post(*args, **kwargs):
            seen.append(snapshot())
            return response({'choices': [{'message': {'content': PRIVATE}}]})

        with patch.object(requests, 'post', post):
            submit(PRIVATE, [{'role': 'user', 'content': PRIVATE}])
            self.assertTrue(slots.acquire(timeout=5))
            slots.release()
        store.finish_title.assert_called_with(PRIVATE, PRIVATE)
        self.assertEqual(self.fields('title.completed')['status'], 'superseded')
        self.assertEqual(seen[0]['invocation_id'], store.save_unknown_usage.call_args.kwargs['invocation_id'])

    def test_media_upload_cache_and_download(self):
        self.capture(media_files)
        cfg = dict(CFG, api_type='responses', supports_file_api=True)
        with patch.object(media_files, '_cache', media_files.OrderedDict()), \
                patch.object(requests, 'post', return_value=response({'id': PRIVATE})) as send:
            for _ in range(2):
                self.assertEqual(media_files.file_id(cfg, b'data', 'image/png', PRIVATE), PRIVATE)
            send.assert_called_once()
            self.assertFalse(send.call_args.kwargs['allow_redirects'])
        self.assertEqual(self.fields('media.upload.skipped')['reason'], 'cache_hit')
        img = response(b'image')
        img.headers['Content-Type'] = 'image/png'
        with patch.object(artifacts, '_validate_public_http_url'), \
                patch.object(requests, 'get', return_value=img), \
                patch.object(artifacts, 'network_call', wraps=network_call) as logged:
            self.assertEqual(artifacts._download_http_image(URL), (b'image', 'image/png', URL))
        self.assertEqual(logged.call_args.args[0], 'media.image.download')

    def test_store_and_compaction_log_no_user_fields(self):
        self.capture(model_sources, compaction)
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.addCleanup(gc.collect)
        models = model_sources.ModelSourceStore(Path(root) / (PRIVATE + '.db'))
        with self.assertRaises(model_sources.ModelSourceError):
            models.create_source(dict(CFG, name=PRIVATE, models=[]))
        self.assertEqual(self.fields('model_source.failed')['operation'], 'create_source')
        self.assertFalse(models.delete(PRIVATE))
        self.assertEqual(self.fields('model_source.completed')['status'], 'not_found')
        store = Mock()
        store.get_state.side_effect = OSError(PRIVATE)
        self.assertFalse(compaction.load_state(store, PRIVATE).active)
        self.assertEqual(self.fields('compaction.load.failed')['reason'], 'use_original')
        store.delete_state.side_effect = OSError(PRIVATE)
        self.assertFalse(compaction.clear(store=store, conversation_id=PRIVATE).active)
        self.assertEqual(self.fields('compaction.save.failed')['operation'], 'delete')


if __name__ == '__main__':
    unittest.main()
