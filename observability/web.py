"""Observe the WSGI lifetime (including early auth replies and streamed responses)."""
import time
import uuid
from . import bind, emit


class _Response:
    def __init__(self, response, fields, finish):
        self.response = response
        self.iterator = iter(response)
        self.fields = fields
        self.finish = finish
        self.closed = False

    def __iter__(self):
        return self

    def __next__(self):
        with bind(**self.fields):
            try:
                return next(self.iterator)
            except StopIteration:
                self.finish('completed')
                raise
            except Exception as exc:
                self.finish('failed', exc)
                raise

    def close(self):
        if self.closed:
            return
        self.closed = True
        with bind(**self.fields):
            try:
                close = getattr(self.response, 'close', None)
                if close:
                    close()
            finally:
                self.finish('disconnected')


def install(app):
    if app.extensions.get('observability'):
        return
    from flask import request
    app.extensions['observability'] = True
    original = app.wsgi_app

    @app.after_request
    def remember_rule(response):
        request.environ['nyaliv3.rule'] = request.url_rule.rule if request.url_rule else None
        return response

    def observe(environ, start_response):
        started = time.monotonic()
        fields = {'request_id': uuid.uuid4().hex}
        status = 0
        finished = False

        def begin(line, headers, exc_info=None):
            nonlocal status
            status = int(line[:3])
            return start_response(line, headers, exc_info) if exc_info else start_response(line, headers)

        def finish(outcome, exc=None):
            nonlocal finished
            if finished:
                return
            finished = True
            ms = round((time.monotonic() - started) * 1000)
            method = environ.get('REQUEST_METHOD')
            level = 'ERROR' if exc is not None or status >= 500 else 'INFO'
            if level == 'INFO' and method in ('GET', 'HEAD') and status < 400 and ms < 1000 and outcome == 'completed':
                level = 'DEBUG'
            emit('http.request.' + outcome, level=level, exc=exc, http_status=status,
                 route=environ.get('nyaliv3.rule'), elapsed_ms=ms,
                 method=method if method in ('GET','HEAD','POST','PUT','DELETE','PATCH','OPTIONS') else 'other')

        with bind(**fields):
            try:
                return _Response(original(environ, begin), fields, finish)
            except Exception as exc:
                finish('failed', exc)
                raise

    app.wsgi_app = observe
