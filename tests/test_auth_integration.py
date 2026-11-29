"""Authentication at the real CLI / Flask / RunManager seams, entirely offline.

Only temporary stores are constructed. No production app, scheduler, process-wide
store binding, default pending-store operation, HTTP listener or model call is
allowed. Real P-256 signatures are used; these are not browser/Passkey tests.

The stream/legacy tests intentionally express authentication-contract.md targets,
including authenticated mode with RUNTIME_V1_ENABLED=False and no persisted cid.
Run from the repository root: python -m pytest -q tests/test_auth_integration.py
"""
from __future__ import annotations

from contextlib import ExitStack
import hashlib
import json
import re
import socket
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
import pytest
import requests

import client as model_client
from model_sources import ModelSourceStore, use_model_source_store
from prompt.base_prompt import ScenarioPrompt
from server import api
from server.__main__ import parse_options
from server.app import create_app
from server.auth import AuthConfig
from server.auth.credentials import KeyStore, normalize_jwk, p256_id
from server.auth.util import b64, unb64
from server.auth_keys import main as auth_keys_main
from server.pending import PendingQuestionStore
from server.registry import PromptRegistry
from server.runtime import RunManager
from server.settings import SettingsStore, use_settings_store
from server.conversations import ConversationStore

ORIGIN = "https://auth.integration.test"
MODEL = "auth-integration-offline"
ROLE = "auth-integration"
NATIVE = {"X-Nyaliv3-Client": "native"}
WAIT = 3.0
REVOCATION_WAIT = 2.5  # Contract: check an idle subscription at least every 1s.
WORKER_LIMIT = 8.0


class OfflinePrompt(ScenarioPrompt):
    display_name = "离线认证测试（无工具）"
    tools = []
    needs_cwd = True
    enable_read_image = False
    enable_image_generation = False
    enable_document_conversion = False
    enable_browser = False
    enable_subagent = False
    enable_visualization = False
    enable_context_fold = False


def _keypair():
    private = ec.generate_private_key(ec.SECP256R1())
    numbers = private.public_key().public_numbers()
    jwk = normalize_jwk({"kty": "EC", "crv": "P-256",
                         "x": b64(numbers.x.to_bytes(32, "big")),
                         "y": b64(numbers.y.to_bytes(32, "big"))})
    return private, {"id": p256_id(jwk), "name": "integration-key", "type": "p256",
                     "public_key": jwk, "created_at": 1700000000}


def _sign(private, payload):
    der = private.sign(unb64(payload), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    return b64(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


def _forbidden(*args, **kwargs):
    raise AssertionError("Integration tests must not call the network or real engine")


class StubWorker:
    """A real RunManager worker, with bounded waiting and explicit release.

    The generator's finally block is observable: closing an HTTP subscriber must
    not reach it while this worker is parked. No cancellation is used for cleanup.
    """

    def __init__(self, *, backlog=0):
        self.backlog = backlog
        self.parked = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        self.cancel_event = None
        self.thread_id = None

    def events(self, cancel_event=None):
        self.thread_id = threading.get_ident()
        self.cancel_event = cancel_event
        try:
            yield {"type": "content", "content": "stub-ready"}
            for index in range(self.backlog):
                yield {"type": "content", "content": f"backlog-secret-{index}"}
            self.parked.set()
            if not self.release.wait(WORKER_LIMIT):
                raise AssertionError("Test failed to release its bounded stub worker")
            yield {"type": "content", "content": "stub-completed"}
            yield {"type": "finish", "content": "stop"}
        finally:
            self.finished.set()


class Collector:
    """Bounded consumer helper; daemon is a final safety net, not cleanup."""

    def __init__(self, iterable):
        self.items = []
        self.errors = []
        self.done = threading.Event()

        def consume():
            try:
                self.items.extend(iterable)
            except BaseException as exc:
                self.errors.append(exc)
            finally:
                self.done.set()

        self.thread = threading.Thread(target=consume, name="auth-test-subscriber", daemon=True)
        self.thread.start()

    def result(self, timeout=WAIT):
        assert self.done.wait(timeout), "Subscription failed to terminate within its bound"
        self.thread.join(timeout=0.2)
        assert not self.errors, self.errors
        return self.items


def _ndjson(chunks):
    # NDJSON boundaries need not coincide with transport chunk boundaries.
    pending = ""
    for chunk in chunks:
        pending += chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
        while "\n" in pending:
            line, pending = pending.split("\n", 1)
            if line:
                yield json.loads(line)
    assert not pending.strip(), "Incomplete final NDJSON segment"


def _through_ready(events):
    for _ in range(20):
        item = next(events)
        if item.get("content") == "stub-ready":
            return
    pytest.fail("Stub worker's first content was not delivered")


def _security_headers(response):
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Pragma"] == "no-cache"
    for header in ("Access-Control-Allow-Origin", "Access-Control-Allow-Credentials",
                   "Access-Control-Allow-Headers", "Access-Control-Allow-Methods"):
        assert header not in response.headers


@pytest.fixture
def env_factory(tmp_path, monkeypatch):
    """Explicit app-scoped dependencies; the default pending singleton is untouched."""
    monkeypatch.setattr(requests.sessions.Session, "request", _forbidden)
    monkeypatch.setattr(socket, "create_connection", _forbidden)
    monkeypatch.setattr(socket.socket, "connect", _forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", _forbidden)
    monkeypatch.setattr(model_client, "stream_completions", _forbidden)
    monkeypatch.setattr(api, "run_agent", _forbidden)
    monkeypatch.setattr(api, "resume_agent", _forbidden)
    environments = []

    def make(*, mode="authenticated", origin=ORIGIN, runtime=False, seed=True):
        root = tmp_path / f"app-{len(environments)}"
        assert root.drive.upper() != "Y:", "Tests must not write to Y:"
        root.mkdir()
        store = ConversationStore(root / "conversations.sqlite3")
        models = ModelSourceStore(root / "models.sqlite3")
        settings = SettingsStore(root / "settings.sqlite3")
        skill_root = root / "skills"
        skill_root.mkdir()
        private, credential = _keypair()
        key_file, state_file = root / "authorized_keys.json", root / "auth.sqlite3"
        keys = KeyStore(key_file)
        if seed:
            before = keys.read(allow_missing=True)
            keys.mutate(before.revision, lambda entries: KeyStore.add(entries, credential),
                        allow_missing=True)
        models.create({"id": MODEL, "api_model": "offline", "display_name": "离线测试模型",
                       "endpoint": "https://offline.invalid/v1", "api_type": "completion",
                       "api_key": "", "context": 4096, "supports_vision": False})
        registry = PromptRegistry()
        registry.register(ROLE, OfflinePrompt)
        config = AuthConfig(mode=mode, origins=(origin,), key_file=key_file,
                            state_file=state_file)
        app = create_app(registry=registry, model_allowlist=[MODEL], allow_cors=True,
                         conversation_store=store, model_source_store=models,
                         settings_store=settings, skill_root=str(skill_root),
                         runtime_v1_enabled=runtime, start_runtime=False,
                         bind_process_defaults=False, auth_config=config)
        app.config["TESTING"] = True
        assert app.config["RUNTIME_STARTED"] is False
        assert not app.config["SCHEDULE_MANAGER"].is_running
        pending = PendingQuestionStore()

        def context():
            stack = ExitStack()
            stack.enter_context(app.app_context())
            stack.enter_context(use_model_source_store(models))
            stack.enter_context(use_settings_store(settings))
            return stack

        # The factory-created manager has no workers yet. Replace it with an
        # explicitly isolated pending probe/drop, never invoking default probes.
        app.config["RUN_MANAGER"].shutdown(wait=True)
        manager = RunManager(max_workers=2, context_factory=context,
                             pending_probe=pending.contains, pending_drop=pending.pop)
        app.config["RUN_MANAGER"] = manager
        monkeypatch.setattr(api, "pending_store", pending)
        native = app.test_client(use_cookies=False)

        def request(method, path, *, data=None, token=None, headers=None,
                    base_url=None, **kwargs):
            combined = dict(NATIVE)
            if token:
                combined["Authorization"] = "Bearer " + token
            combined.update(headers or {})
            return native.open(path, method=method, base_url=base_url or origin,
                               headers=combined, json=data, **kwargs)

        env = SimpleNamespace(app=app, root=root, store=store, models=models, settings=settings,
                              pending=pending, manager=manager, keys=keys, private=private,
                              credential=credential, origin=origin, request=request,
                              service=app.extensions["nyaliv3_auth"], workers=[], collectors=[])
        environments.append(env)
        return env

    yield make
    # Never manager.cancel(): disconnect/revocation tests assert cancel stays clear.
    for env in environments:
        for worker in env.workers:
            worker.release.set()
    for env in environments:
        env.manager.shutdown(wait=True)
        for collector in env.collectors:
            collector.thread.join(timeout=WAIT)
        env.store._engine.dispose()
        env.settings._engine.dispose()


@pytest.fixture
def env(env_factory):
    return env_factory()


def _login(env):
    challenge = env.request("POST", "/api/auth/challenge", data={"purpose": "login", "type": "p256",
                            "credential_id": env.credential["id"]})
    assert challenge.status_code == 200, challenge.get_json()
    value = challenge.get_json()
    response = env.request("POST", "/api/auth/verify", data={"challenge_id": value["id"],
                           "credential_id": env.credential["id"],
                           "signature": _sign(env.private, value["payload"])})
    assert response.status_code == 200, response.get_json()
    result = response.get_json()
    assert result["authenticated"] is True and result["token"]
    assert "Set-Cookie" not in response.headers
    _security_headers(response)
    return result


def _capture(env, token):
    # Capture inside the request; every subsequent invocation is context-free.
    with env.app.test_request_context("/api/roles", base_url=env.origin,
                                      headers=dict(NATIVE, Authorization="Bearer " + token)):
        assert env.app.preprocess_request() is None
        return env.service.capture_stream_check()


def _conversation(env, token):
    response = env.request("POST", "/api/conversations", token=token,
                           data={"role": ROLE, "model": MODEL, "cwd": str(env.root),
                                 "title": "认证集成测试", "thinking": False, "effort": "none"})
    assert response.status_code in (200, 201), response.get_json()
    return response.get_json()["conversation"]["id"]


def _worker(env, *, backlog=0):
    worker = StubWorker(backlog=backlog)
    env.workers.append(worker)
    return worker


def _collect(env, iterable):
    collector = Collector(iterable)
    env.collectors.append(collector)
    return collector


def _start_worker(env, cid, *, backlog=0):
    worker = _worker(env, backlog=backlog)
    run, error = env.manager.submit(cid, lambda run: worker.events(run.cancel))
    assert run is not None and error is None
    assert worker.parked.wait(WAIT)
    return run, worker


def _assert_still_running(env, cid, run, worker):
    assert not run.cancel.is_set()
    assert not worker.finished.is_set()
    assert env.manager.status(cid)["status"] == "running"


def test_cli_without_arguments_is_local_127_only(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PORT", raising=False)
    options = parse_options([])  # Parsing only; never call main/create production app.
    assert (options.mode, options.host, options.port) == ("local", "127.0.0.1", 5002)
    assert options.auth_config.mode == "local"
    assert options.auth_config.key_file.parent == tmp_path / ".nyaliv3"
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize('arguments, mode, host', [
    ([], 'local', '127.0.0.1'),
    (['--mode', 'authenticated'], 'authenticated', '0.0.0.0'),
    (['--mode', 'authenticated', '--host', '127.0.0.1'], 'authenticated', '127.0.0.1'),
])
def test_main_passes_validated_mode_and_bind_to_stub_server(tmp_path, monkeypatch, capsys, arguments, mode, host):
    import importlib
    app_module = importlib.import_module('server.app')
    entry = importlib.import_module('server.__main__')
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv('PORT', raising=False)
    calls = {}

    def fake_factory(**kwargs):
        calls['factory'] = kwargs
        return SimpleNamespace(run=lambda **options: calls.update(bind=options))

    monkeypatch.setattr(app_module, 'create_app', fake_factory)
    entry.main(arguments)
    assert calls['factory']['auth_config'].mode == mode
    assert calls['bind'] == {'host': host, 'port': 5002, 'threaded': True, 'use_reloader': False}
    output = capsys.readouterr().out
    if mode == 'local':
        assert 'NO AUTHENTICATION' in output and 'frp' in output
    else:
        assert '认证模式' in output
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("arguments", [
    ["--host", "0.0.0.0"], ["--host", "localhost"], ["--host", "::1"],
    ["--mode", "local", "--origin", "https://remote.example"],
    ["--mode", "authenticated", "--origin", "http://remote.example"],
    ["--mode", "authenticated", "--host", "not-an-ip"],
    ["--port", "0"], ["--port", "65536"],
    ["--auth-keys", "same", "--auth-state", "same"],
])
def test_cli_conflicts_are_rejected_before_resource_creation(tmp_path, monkeypatch, arguments):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PORT", raising=False)
    with pytest.raises(SystemExit) as exc:
        parse_options(arguments)
    assert exc.value.code == 2
    assert list(tmp_path.iterdir()) == []


def test_cli_explicit_port_precedes_environment_and_origins_follow_port(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PORT", "15040")
    assert parse_options([]).port == 15040
    options = parse_options(["--mode", "authenticated", "--port", "15041"])
    assert options.host == "0.0.0.0"
    assert options.auth_config.origins == ("http://127.0.0.1:15041", "http://localhost:15041")
    monkeypatch.setenv("PORT", "invalid")
    assert parse_options(["--port", "15042"]).port == 15042
    with pytest.raises(SystemExit):
        parse_options([])
    assert list(tmp_path.iterdir()) == []


def test_local_and_authenticated_loopback_are_explicit_not_source_inferred(env_factory):
    local = env_factory(mode="local", origin="http://127.0.0.1:15022", seed=False)
    secured = env_factory(origin="http://127.0.0.1:15023")
    assert local.request("GET", "/api/roles").status_code == 200
    status = local.request("GET", "/api/auth/status").get_json()
    assert status["authenticated"] is True and status["session_id"] is None
    assert not local.keys.path.exists()
    assert secured.request("GET", "/api/roles").status_code == 401
    assert secured.request("GET", "/api/auth/status").get_json()["authenticated"] is False
    token = _login(secured)["token"]
    assert secured.request("GET", "/api/roles", token=token).status_code == 200


# Independent contract allowlist, not imported from the implementation under test.
_PUBLIC_METHODS = {
    "web.index": {"GET", "HEAD"}, "auth.status": {"GET", "HEAD"},
    "auth.challenge": {"POST"}, "auth.verify": {"POST"},
    "auth.enrollments_create": {"POST"}, "auth.enrollments_prove": {"POST"},
    "auth.enrollments_assert": {"POST"}, "auth.enrollments_status": {"POST"},
}


def _sample_rule(rule):
    def replace(match):
        return "1" if match.group(0).startswith("<int:") else "integration-sample"
    return re.sub(r"<[^>]+>", replace, rule.rule)


def test_every_nonpublic_rule_and_method_denies_before_executing_view(env, monkeypatch):
    # Seeded valid key is important: 503 for missing auth config is not proof of 401.
    assert len(env.keys.read().credentials) == 1
    executed = []

    def forbidden_view(*args, **kwargs):
        executed.append(True)
        raise AssertionError("Unauthenticated request entered a protected view")

    protected = []
    for rule in env.app.url_map.iter_rules():
        for method in sorted(rule.methods):
            if method in _PUBLIC_METHODS.get(rule.endpoint, set()):
                continue
            # The only static route sample is deliberately NOT public CSS/JS.
            path = "/static/private.json" if rule.endpoint == "web.static" else _sample_rule(rule)
            protected.append((rule.endpoint, method, path))
    assert protected and any(path == "/api/chat" for _, _, path in protected)
    for endpoint, _, _ in protected:
        monkeypatch.setitem(env.app.view_functions, endpoint, forbidden_view)
    for endpoint, method, path in protected:
        response = env.request(method, path, data={} if method not in ("GET", "HEAD", "OPTIONS") else None)
        assert response.status_code == 401, (endpoint, method, path, response.get_data(as_text=True))
        if method != "HEAD":
            assert response.get_json()["code"] == "auth_required"
        _security_headers(response)
        assert not executed, (endpoint, method, path)


def test_exact_public_resources_not_whole_static_or_auth_prefix(env):
    for path in ("/", "/static/js/app.js", "/static/css/style.css", "/api/auth/status",
                 "/static/manifest.json"):
        response = env.request("GET", path)
        assert response.status_code == 200, path
        _security_headers(response)
    for path in ("/static/private.json", "/api/auth/not-public", "/missing-business-route"):
        assert env.request("GET", path).status_code == 401


def test_real_p256_login_roles_and_conversation_crud(env):
    session = _login(env)
    token = session["token"]
    roles = env.request("GET", "/api/roles", token=token)
    assert roles.get_json()["roles"][ROLE]["tools"] == []
    cid = _conversation(env, token)
    listed = env.request("GET", "/api/conversations", token=token)
    assert cid in {item["id"] for item in listed.get_json()["conversations"]}
    detail = env.request("GET", f"/api/conversations/{cid}", token=token)
    assert detail.get_json()["conversation"]["title"] == "认证集成测试"
    assert env.request("PATCH", f"/api/conversations/{cid}", token=token,
                       data={"title": "只改临时会话"}).status_code == 200
    assert env.request("DELETE", f"/api/conversations/{cid}", token=token).status_code == 204
    assert env.request("GET", f"/api/conversations/{cid}", token=token).status_code == 404
    _security_headers(roles)
    _security_headers(listed)
    _security_headers(detail)


def test_missing_first_key_can_enroll_prove_and_be_trusted_by_file_cli(env_factory):
    env = env_factory(seed=False)
    status = env.request("GET", "/api/auth/status")
    assert status.status_code == 200 and status.get_json()["authenticated"] is False
    assert env.request("GET", "/api/roles").status_code == 503
    candidate = env.request("POST", "/api/auth/enrollments",
                            data={"type": "p256", "name": "first-key",
                                  "public_key": env.credential["public_key"]})
    assert candidate.status_code == 200, candidate.get_json()
    candidate = candidate.get_json()
    proof = env.request("POST", f"/api/auth/enrollments/{candidate['id']}/prove",
                        data={"token": candidate["token"],
                              "signature": _sign(env.private, candidate["payload"])})
    assert proof.status_code == 200, proof.get_json()
    proved = proof.get_json()
    assert proved["package"]["credential"]["id"] == env.credential["id"]
    assert candidate["token"] not in proved["pairing_url"]
    assert not env.keys.path.exists(), "Proof is not automatic network approval"
    package_file = env.root / "proved-first-key.json"
    package_file.write_text(json.dumps(proved["package"]), encoding="utf-8")
    # Invoke the trusted CLI function, NOT a shell/subprocess. Both paths are temp.
    assert auth_keys_main(["--file", str(env.keys.path), "--state", str(env.service.config.state_file),
                           "add", "--package", str(package_file)]) == 0
    token = _login(env)["token"]
    assert env.request("GET", "/api/roles", token=token).status_code == 200
    assert _conversation(env, token)


def test_browser_real_signature_cookie_csrf_and_transport_boundary(env):
    browser = env.app.test_client()
    status = browser.get("/api/auth/status", base_url=env.origin)
    csrf = status.get_json()["csrf_token"]
    cookie = status.headers["Set-Cookie"]
    assert all(part in cookie for part in ("__Host-nyaliv3_csrf=", "HttpOnly", "Secure", "SameSite=Strict", "Path=/"))
    headers = {"Origin": env.origin, "X-CSRF-Token": csrf, "Sec-Fetch-Site": "same-origin"}
    data = {"purpose": "login", "type": "p256", "credential_id": env.credential["id"]}
    for bad_headers, code in (({"Origin": env.origin}, "csrf"),
                              ({"X-CSRF-Token": csrf}, "origin_forbidden"),
                              ({**headers, "Origin": "https://evil.test"}, "origin_forbidden")):
        response = browser.post("/api/auth/challenge", base_url=env.origin, json=data, headers=bad_headers)
        assert response.status_code == 403 and response.get_json()["code"] == code
        _security_headers(response)
    challenge = browser.post("/api/auth/challenge", base_url=env.origin, json=data, headers=headers).get_json()
    proof = browser.post("/api/auth/verify", base_url=env.origin, headers=headers,
                         json={"challenge_id": challenge["id"], "credential_id": env.credential["id"],
                               "signature": _sign(env.private, challenge["payload"])})
    assert proof.status_code == 200 and "token" not in proof.get_json()
    assert "__Host-nyaliv3_session=" in proof.headers["Set-Cookie"]
    assert all(part in proof.headers["Set-Cookie"] for part in ("HttpOnly", "Secure", "SameSite=Strict"))
    assert browser.get("/api/roles", base_url=env.origin).status_code == 200
    create = {"role": ROLE, "model": MODEL, "cwd": str(env.root)}
    rejected = browser.post("/api/conversations", base_url=env.origin, json=create, headers={"Origin": env.origin})
    assert rejected.status_code == 403 and rejected.get_json()["code"] == "csrf"
    assert browser.post("/api/conversations", base_url=env.origin, json=create, headers=headers).status_code == 200
    assert browser.get("/api/roles", base_url=env.origin,
                       headers={"Sec-Fetch-Site": "same-site"}).status_code == 403
    _security_headers(proof)


@pytest.mark.parametrize("headers,base_url", [
    ({"Origin": "https://evil.test"}, None),
    ({"Origin": ORIGIN}, None),  # Native is not an Origin bypass.
    ({"Sec-Fetch-Site": "cross-site"}, None),
    ({"Sec-Fetch-Site": "same-origin"}, None),
    ({"Cookie": "unrelated=1"}, None),
    ({}, "https://evil.test"),
])
def test_native_header_never_bypasses_host_origin_or_browser_metadata(env, headers, base_url):
    token = _login(env)["token"]
    response = env.request("GET", "/api/roles", token=token, headers=headers, base_url=base_url)
    assert response.status_code == 403
    _security_headers(response)


def test_no_store_and_no_cors_even_when_legacy_hook_tries_to_enable_them(env):
    @env.app.after_request
    def legacy_headers(response):
        response.headers["Cache-Control"] = "public, max-age=3600"
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Credentials"] = "true"
        return response

    assert env.app.config["ALLOW_CORS"] is False
    for method, path in (("GET", "/api/auth/status"), ("GET", "/api/roles"),
                         ("OPTIONS", "/api/conversations")):
        _security_headers(env.request(method, path))


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_media_is_protected_for_get_and_head_with_real_temporary_artifact(env, method):
    token = _login(env)["token"]
    cid = _conversation(env, token)
    image = b"\x89PNG\r\n\x1a\n" + b"offline-auth-integration-image"
    image_file = env.root / "fixture.png"
    image_file.write_bytes(image)
    artifact = {"id": hashlib.sha256(image).hexdigest(), "path": str(image_file),
                "root": str(env.root), "mime_type": "image/png", "size": len(image)}
    env.store.save_messages(cid, [{"role": "assistant", "content": "fixture", "image_outputs": [artifact]}])
    path = f"/api/conversations/{cid}/generated-images/{artifact['id']}"
    denied = env.request(method, path)
    assert denied.status_code == 401
    _security_headers(denied)
    response = env.request(method, path, token=token)
    assert response.status_code == 200
    assert response.mimetype == "image/png"
    assert response.data == (image if method == "GET" else b"")
    _security_headers(response)
    response.close()


@pytest.mark.parametrize("ping", [True, False], ids=["idle-ping", "idle-ping-disabled"])
def test_idle_stream_revocation_only_ends_that_subscriber(env, ping):
    first, second = _login(env), _login(env)
    cid = _conversation(env, first["token"])
    check, other_check = _capture(env, first["token"]), _capture(env, second["token"])
    run, worker = _start_worker(env, cid)
    since = env.manager.status(cid)["last_seq"]
    entered = threading.Event()

    def observed_check():
        result = check()
        entered.set()
        return result

    revoked = _collect(env, env.manager.subscribe(cid, since, include_control=False, ping=ping,
                                                 access_check=observed_check))
    other = _collect(env, env.manager.subscribe(cid, since, ping=False, access_check=other_check))
    assert entered.wait(WAIT)
    started = time.monotonic()
    env.service.state.revoke(first["session_id"])
    items = revoked.result(REVOCATION_WAIT)
    assert time.monotonic() - started < REVOCATION_WAIT
    assert len(items) == 1 and items[0]["type"] == "auth_required"
    assert items[0]["status"] == 401 and items[0]["code"] == "session_revoked"
    _assert_still_running(env, cid, run, worker)
    worker.release.set()
    other_items = other.result()
    assert any(item.get("content") == "stub-completed" for item in other_items)
    assert not any(item["type"] == "auth_required" for item in other_items)
    assert env.manager.status(cid)["status"] == "done"
    assert not run.cancel.is_set()


def test_backlog_is_rechecked_between_events_and_not_poisoned_for_other_subscribers(env):
    first, second = _login(env), _login(env)
    cid = _conversation(env, first["token"])
    check, other_check = _capture(env, first["token"]), _capture(env, second["token"])
    run, worker = _start_worker(env, cid, backlog=3)
    stream = env.manager.subscribe(cid, 0, include_control=False, ping=False, access_check=check)
    assert next(stream)["content"] == "stub-ready"
    env.service.state.revoke(first["session_id"])
    remainder = list(stream)
    assert len(remainder) == 1 and remainder[0]["type"] == "auth_required"
    assert "backlog-secret" not in json.dumps(remainder)
    _assert_still_running(env, cid, run, worker)
    worker.release.set()
    other = _collect(env, env.manager.subscribe(cid, 0, ping=False, access_check=other_check)).result()
    assert sum(item.get("content", "").startswith("backlog-secret-") for item in other) == 3
    assert any(item.get("content") == "stub-completed" for item in other)
    assert not any(item["type"] == "auth_required" for item in other)


def _install_api_worker(env, monkeypatch, kind, *, cid=None):
    worker = _worker(env)
    if kind == "chat":
        def fake_agent(*args, cancel_event=None, **kwargs):
            yield from worker.events(cancel_event)
        monkeypatch.setattr(api, "run_agent", fake_agent)
        data = {"model": MODEL, "effort": "none", "thinking": False}
        if cid is None:
            data.update(role=ROLE, messages=[{"role": "user", "content": "offline only"}])
        else:
            data.update(conversation_id=cid, operation="append", content="offline only",
                        expected_history_revision=env.store.get(cid)["history_revision"],
                        client_turn_id=str(uuid4()))
        path = "/api/chat"
    else:
        qid = "auth-integration-pending"
        env.pending.put(qid, {"conversation_id": cid, "messages": [], "role": ROLE, "model": MODEL})

        def fake_resume(question_id, answer, registry, *, cancel_event=None, **kwargs):
            assert env.pending.pop(question_id) is not None
            yield from worker.events(cancel_event)
        monkeypatch.setattr(api, "resume_agent", fake_resume)
        path, data = "/api/answer", {"question_id": qid, "answer": "offline answer"}
    return worker, path, data


@pytest.mark.parametrize("kind", ["chat", "answer"])
@pytest.mark.parametrize("runtime_enabled", [False, True], ids=["legacy-flag-off", "runtime-flag-on"])
def test_authenticated_no_cid_legacy_disconnect_never_closes_or_cancels_worker(
        env_factory, monkeypatch, kind, runtime_enabled):
    env = env_factory(runtime=runtime_enabled)
    token = _login(env)["token"]
    worker, path, data = _install_api_worker(env, monkeypatch, kind, cid=None)
    response = env.request("POST", path, token=token, data=data, buffered=False)
    try:
        assert response.status_code == 200, response.status_code
        events = _ndjson(iter(response.response))
        _through_ready(events)
        assert worker.cancel_event is not None, "Authenticated legacy request must use a background Run"
        assert worker.thread_id != threading.get_ident(), "Engine ran in the HTTP request thread"
        assert worker.parked.wait(WAIT)
        _security_headers(response)
    finally:
        # Closing only the subscriber must leave the fake model generator parked.
        response.close()
    assert not worker.finished.is_set(), "HTTP close propagated GeneratorExit to the engine"
    assert not worker.cancel_event.is_set(), "HTTP close cancelled the background Run"
    worker.release.set()
    assert worker.finished.wait(WAIT)


@pytest.mark.parametrize("kind", ["chat", "answer", "events"])
def test_real_api_streams_forward_auth_check_and_do_not_cancel_shared_run(env, monkeypatch, kind):
    first, second = _login(env), _login(env)
    cid = _conversation(env, first["token"])
    other_check = _capture(env, second["token"])
    if kind == "events":
        run, worker = _start_worker(env, cid)
        method, path, data = "GET", f"/api/conversations/{cid}/events", None
    else:
        worker, path, data = _install_api_worker(env, monkeypatch, kind, cid=cid)
        method, run = "POST", None
    ready = threading.Event()

    def consume_api():
        # Create, iterate AND close stream_with_context in the same thread.
        # Moving a partially consumed Flask generator across threads is invalid.
        response = env.request(method, path, token=first["token"], data=data, buffered=False)
        try:
            assert response.status_code == 200
            _security_headers(response)
            for item in _ndjson(iter(response.response)):
                if item.get("content") == "stub-ready":
                    ready.set()
                yield item
        finally:
            response.close()

    reader = _collect(env, consume_api())
    try:
        assert ready.wait(WAIT), reader.errors
        assert worker.cancel_event is not None
        assert worker.thread_id != reader.thread.ident
        assert worker.parked.wait(WAIT)
        env.service.state.revoke(first["session_id"])
        items = reader.result(REVOCATION_WAIT)
        failures = [item for item in items if item["type"] == "auth_required"]
        assert len(failures) == 1 and items[-1] == failures[0]
        assert failures[0]["status"] == 401
        assert not worker.cancel_event.is_set() and not worker.finished.is_set()
        if run is not None:
            _assert_still_running(env, cid, run, worker)
        other = _collect(env, env.manager.subscribe(cid, 0, ping=False, access_check=other_check))
        worker.release.set()
        assert any(item.get("content") == "stub-completed" for item in other.result())
        assert env.manager.status(cid)["status"] == "done"
    finally:
        worker.release.set()
        reader.done.wait(WAIT)
