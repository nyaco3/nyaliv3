"""Isolated authentication tests: temporary files, direct Flask app, no chat DB.

The WebAuthn fixtures construct standard, cryptographically signed synthetic
attestations/assertions. They are not a claim of browser/physical-authenticator
or real synced-passkey testing.
"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import threading
from types import SimpleNamespace

import cbor2
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from flask import Blueprint, Flask, jsonify
import pytest

from server.auth import AuthConfig, AuthError, install_auth
from server.auth.credentials import KeyStore, fingerprint, normalize_jwk, p256_id
from server.auth.crypto import verify_p256
from server.auth.state import ABSOLUTE_TTL, IDLE_TTL, RECENT_TTL, StateStore
from server.auth.util import b64, canonical, digest, opaque, unb64
from server.auth_keys import approve_package, import_p256, main as keys_main

ORIGIN = "https://auth.example"
NATIVE = {"X-Nyaliv3-Client": "native"}


def keypair(label="test-key", created_at=1700000000):
    private = ec.generate_private_key(ec.SECP256R1())
    numbers = private.public_key().public_numbers()
    jwk = {"kty": "EC", "crv": "P-256", "x": b64(numbers.x.to_bytes(32, "big")),
           "y": b64(numbers.y.to_bytes(32, "big"))}
    credential = {"id": p256_id(jwk), "name": label, "type": "p256", "public_key": normalize_jwk(jwk),
                  "created_at": created_at}
    return private, credential


def sign(private, payload):
    der = private.sign(unb64(payload), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    return b64(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


def make_env(tmp_path, *, mode="authenticated", seed=True):
    origin = ORIGIN if mode == "authenticated" else "http://localhost:5002"
    private, credential = keypair()
    key_file, state_file = tmp_path / "keys.json", tmp_path / "auth.sqlite3"
    keys = KeyStore(key_file)
    if seed:
        empty = keys.read(allow_missing=True)
        keys.mutate(empty.revision, lambda entries: KeyStore.add(entries, credential), allow_missing=True)
    app = Flask(__name__, static_folder=None)
    app.config["TESTING"] = True
    web = Blueprint("web", __name__)
    web.add_url_rule("/", "index", lambda: "login shell")
    web.add_url_rule("/static/<path:filename>", "static", lambda filename: filename)
    app.register_blueprint(web)
    app.add_url_rule("/api/business", "business", lambda: jsonify(ok=True), methods=["GET", "POST"])
    app.add_url_rule("/download/secret", "download", lambda: "secret")
    app.add_url_rule("/api/auth/not-public", "not_public", lambda: "secret")
    service = install_auth(app, AuthConfig(mode=mode, origins=(origin,), rp_id="auth.example" if mode == "authenticated" else "localhost",
                                         key_file=key_file, state_file=state_file))
    now = [1700000000]
    service.state.clock = lambda: now[0]
    client = app.test_client(use_cookies=False)

    def request(method, path, *, data=None, token=None, headers=None, base_url=None):
        combined = dict(NATIVE)
        if token:
            combined["Authorization"] = "Bearer " + token
        combined.update(headers or {})
        return client.open(path, method=method, json=data, headers=combined, base_url=base_url or origin)

    return SimpleNamespace(app=app, service=service, keys=keys, private=private, credential=credential,
                           client=client, request=request, now=now, origin=origin, path=tmp_path)


@pytest.fixture
def env(tmp_path):
    return make_env(tmp_path)


def login(env, private=None, credential=None, *, token=None, purpose="login"):
    private, credential = private or env.private, credential or env.credential
    challenge = env.request("POST", "/api/auth/challenge", token=token,
                            data={"purpose": purpose, "type": "p256", "credential_id": credential["id"]})
    assert challenge.status_code == 200, challenge.get_json()
    challenge = challenge.get_json()
    response = env.request("POST", "/api/auth/verify", token=token,
                          data={"challenge_id": challenge["id"], "credential_id": credential["id"],
                                "signature": sign(private, challenge["payload"])})
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def enroll(env, private=None, credential=None):
    if private is None:
        private, credential = keypair("candidate")
    created = env.request("POST", "/api/auth/enrollments", data={"type": "p256", "name": credential["name"],
                         "public_key": credential["public_key"]})
    assert created.status_code == 200, created.get_json()
    created = created.get_json()
    proof = env.request("POST", f"/api/auth/enrollments/{created['id']}/prove",
                        data={"token": created["token"], "signature": sign(private, created["payload"])})
    assert proof.status_code == 200, proof.get_json()
    return private, credential, created, proof.get_json()


def add_direct(env, credential):
    before = env.keys.read()
    return env.keys.mutate(before.revision, lambda entries: KeyStore.add(entries, credential))


def test_p256_contract_id_and_strict_public_key():
    private, credential = keypair()
    jwk = credential["public_key"]
    ordered = {"crv": "P-256", "kty": "EC", "x": jwk["x"], "y": jwk["y"]}
    expected = "p256-" + b64(hashlib.sha256(json.dumps(ordered, separators=(",", ":")).encode()).digest())
    assert credential["id"] == expected
    with pytest.raises(AuthError):
        normalize_jwk(dict(jwk, d=opaque()))
    with pytest.raises(AuthError):
        normalize_jwk(dict(jwk, x=jwk["x"] + "="))
    with pytest.raises(AuthError):
        normalize_jwk(dict(jwk, x=b64(bytes(32)), y=b64(bytes(32))))
    payload = b64(b"test payload")
    verify_p256(jwk, payload, sign(private, payload))
    with pytest.raises(AuthError):
        verify_p256(jwk, payload, b64(private.sign(b"test payload", ec.ECDSA(hashes.SHA256()))))


def test_config_rejects_remote_plaintext_and_bad_identity(tmp_path):
    for origin in ("http://auth.example", "https://auth.example/path", "https://a:b@auth.example", "https://auth.example?x=1"):
        with pytest.raises(ValueError):
            AuthConfig(mode="authenticated", origins=(origin,))
    with pytest.raises(ValueError):
        AuthConfig(mode="local", origins=(ORIGIN,))
    with pytest.raises(ValueError):
        AuthConfig(mode="authenticated", origins=(ORIGIN,), rp_id="example")
    with pytest.raises(ValueError):
        AuthConfig(key_file=tmp_path / "same", state_file=tmp_path / "same")


def test_missing_local_file_does_not_lock_business_or_management(tmp_path):
    local = make_env(tmp_path, mode="local", seed=False)
    assert local.request("GET", "/api/business").status_code == 200
    response = local.request("GET", "/api/auth/credentials")
    assert response.status_code == 200 and response.get_json()["credentials"] == []
    assert not local.keys.path.exists()
    local.keys.path.write_text("broken", encoding="utf-8")
    assert local.request("GET", "/api/business").status_code == 200
    assert local.request("GET", "/api/auth/credentials").status_code == 503
    assert local.service.capture_stream_check()() is None


def test_file_errors_never_overwrite_or_use_last_good(env):
    token = login(env)["token"]
    good = env.keys.path.read_bytes()
    env.keys.path.write_bytes(b'{"version":1,"credentials":[],"credentials":[]}')
    response = env.request("GET", "/api/business", token=token)
    assert response.status_code == 503 and response.get_json()["code"] == "auth_config_unavailable"
    with pytest.raises(AuthError):
        env.keys.mutate("bogus", lambda entries: entries.clear(), allow_missing=True)
    assert b'"credentials":[],"credentials"' in env.keys.path.read_bytes()
    env.keys.path.write_bytes(good)
    assert env.request("GET", "/api/business", token=token).status_code == 200
    env.keys.path.unlink()
    assert env.request("GET", "/api/business", token=token).status_code == 503
    # A protected request alone observes deletion; no public status call is
    # needed for durable revocation when an old file is later restored.
    env.keys.path.write_bytes(good)
    assert env.request("GET", "/api/business", token=token).status_code == 401
    fresh_token = login(env)["token"]
    assert env.request("GET", "/api/business", token=fresh_token).status_code == 200
    with env.app.test_request_context('/api/business', base_url=ORIGIN,
            headers={'X-Nyaliv3-Client': 'native', 'Authorization': 'Bearer ' + fresh_token}):
        assert env.app.preprocess_request() is None
        check = env.service.capture_stream_check()
    env.keys.path.unlink()
    assert check()['status'] == 503
    env.keys.path.write_bytes(good)
    assert check()['status'] == 401


def test_revision_atomic_parallel_writers_and_last_key(env):
    private2, credential2 = keypair("second")
    before = env.keys.read()
    barrier = threading.Barrier(2)

    def add():
        store = KeyStore(env.keys.path)
        barrier.wait()
        try:
            store.mutate(before.revision, lambda entries: KeyStore.add(entries, credential2))
            return "ok"
        except AuthError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: add(), range(2))) == ["ok", "revision_conflict"]
    current = env.keys.read()
    remaining = env.keys.mutate(current.revision, lambda entries: KeyStore.remove(entries, credential2["id"]))
    with pytest.raises(AuthError) as error:
        env.keys.mutate(remaining.revision, lambda entries: KeyStore.remove(entries, env.credential["id"]))
    assert error.value.code == "last_credential"
    assert len(env.keys.read().credentials) == 1


def test_atomic_challenge_consumption_across_connections(env):
    state = env.service.state
    cid = state.create_challenge(kind="p256", purpose="login", origin=ORIGIN, client="native", binding="native",
                                 credential_id=None, session_id=None, payload={"payload": b64(b"test")})
    barrier = threading.Barrier(8)

    def claim(_):
        barrier.wait()
        try:
            return state.claim_challenge(cid)["id"]
        except AuthError:
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert list(pool.map(claim, range(8))).count(cid) == 1


def test_default_deny_covers_non_api_and_fake_auth_prefix(env):
    for path in ("/api/business", "/download/secret", "/api/auth/not-public", "/api/auth/credentials", "/api/auth/sessions",
                 "/api/auth/enrollments/anything", "/static/private.json", "/unknown"):
        assert env.request("GET", path).status_code == 401, path
    assert env.request("GET", "/").status_code == 200
    assert env.request("GET", "/static/app.js").status_code == 200
    assert env.request("GET", "/static/style.css").status_code == 200
    assert env.request("GET", "/api/auth/status").get_json()["authenticated"] is False


def test_host_origin_metadata_and_native_header(env):
    token = login(env)["token"]
    assert env.request("GET", "/api/business", token=token, base_url="https://evil.example").status_code == 403
    for headers in ({"Origin": "https://evil.example"}, {"Origin": ORIGIN}, {"Sec-Fetch-Site": "cross-site"},
                    {"Sec-Fetch-Site": "same-origin"}, {"Cookie": "unrelated=1"}):
        assert env.request("GET", "/api/business", token=token, headers=headers).status_code == 403
    response = env.request("GET", "/api/business", token=token)
    assert response.status_code == 200
    assert "Access-Control-Allow-Origin" not in response.headers
    assert response.headers["Cache-Control"] == "no-store"


def test_browser_cookie_csrf_bootstrap_and_transport_separation(env):
    browser = env.app.test_client()
    status = browser.get("/api/auth/status", base_url=ORIGIN)
    csrf = status.get_json()["csrf_token"]
    assert "HttpOnly" in status.headers["Set-Cookie"] and "SameSite=Strict" in status.headers["Set-Cookie"]
    assert "Secure" in status.headers["Set-Cookie"] and "__Host-nyaliv3_csrf=" in status.headers["Set-Cookie"]
    data = {"type": "p256", "purpose": "login", "credential_id": env.credential["id"]}
    assert browser.post("/api/auth/challenge", base_url=ORIGIN, json=data, headers={"Origin": ORIGIN}).status_code == 403
    assert browser.post("/api/auth/challenge", base_url=ORIGIN, json=data, headers={"X-CSRF-Token": csrf}).status_code == 403
    headers = {"Origin": ORIGIN, "X-CSRF-Token": csrf, "Sec-Fetch-Site": "same-origin"}
    challenge = browser.post("/api/auth/challenge", base_url=ORIGIN, json=data, headers=headers).get_json()
    proof = browser.post("/api/auth/verify", base_url=ORIGIN, headers=headers,
        json={"challenge_id": challenge["id"], "credential_id": env.credential["id"], "signature": sign(env.private, challenge["payload"])})
    assert proof.status_code == 200 and "token" not in proof.get_json()
    assert "__Host-nyaliv3_session=" in proof.headers["Set-Cookie"]
    assert browser.get("/api/business", base_url=ORIGIN).status_code == 200
    assert browser.post("/api/business", base_url=ORIGIN, json={}, headers={"Origin": ORIGIN}).status_code == 403
    assert browser.post("/api/business", base_url=ORIGIN, json={}, headers=headers).status_code == 200
    assert browser.get("/api/business", base_url=ORIGIN, headers={"Sec-Fetch-Site": "same-site"}).status_code == 403
    # A native token is not accepted as a web session, or vice versa.
    native = login(env)["token"]
    assert browser.get("/api/business", base_url=ORIGIN, headers={"Authorization": "Bearer " + native}).status_code == 403


def test_session_lifetimes_activity_and_token_hashing(env):
    result = login(env)
    token = result["token"]
    with env.service.state.connection() as conn:
        row = dict(conn.execute("SELECT * FROM sessions WHERE id=?", (result["session_id"],)).fetchone())
        assert row["token_hash"] == digest(token) and row["token_hash"] != token
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    env.now[0] += 86400
    assert env.request("GET", "/api/business", token=token).status_code == 200
    assert env.service.validate_token(token, "native")["last_active_at"] == row["last_active_at"]
    assert env.request("POST", "/api/auth/activity", data={}, token=token).status_code == 200
    assert env.service.validate_token(token, "native")["last_active_at"] == env.now[0]
    env.now[0] += IDLE_TTL
    assert env.request("GET", "/api/business", token=token).get_json()["code"] == "session_expired"
    # Explicit activity can refresh idle time, never absolute lifetime.
    second = login(env)
    start = env.now[0]
    for days in (6, 12, 18, 24, 29):
        env.now[0] = start + days * 86400
        assert env.request("POST", "/api/auth/activity", data={}, token=second["token"]).status_code == 200
    env.now[0] = start + ABSOLUTE_TTL
    assert env.request("GET", "/api/business", token=second["token"]).status_code == 401


def test_recent_auth_bound_to_same_session_and_same_credential(env):
    private2, credential2 = keypair("second")
    add_direct(env, credential2)
    first, second = login(env), login(env)
    env.now[0] += RECENT_TTL + 1
    revision = env.keys.read().revision
    rejected = env.request("PATCH", f"/api/auth/credentials/{env.credential['id']}", token=first["token"],
                           data={"expected_revision": revision, "name": "rename"})
    assert rejected.status_code == 403 and rejected.get_json()["code"] == "reauth_required"
    challenge = env.request("POST", "/api/auth/challenge", token=first["token"],
                            data={"type": "p256", "purpose": "reauth"}).get_json()
    wrong_session = env.request("POST", "/api/auth/verify", token=second["token"],
        data={"challenge_id": challenge["id"], "credential_id": env.credential["id"], "signature": sign(env.private, challenge["payload"])})
    assert wrong_session.status_code == 401
    challenge = env.request("POST", "/api/auth/challenge", token=first["token"],
                            data={"type": "p256", "purpose": "reauth"}).get_json()
    wrong_credential = env.request("POST", "/api/auth/verify", token=first["token"],
        data={"challenge_id": challenge["id"], "credential_id": credential2["id"], "signature": sign(private2, challenge["payload"])})
    assert wrong_credential.status_code == 401
    before = env.service.validate_token(first["token"], "native")
    result = login(env, token=first["token"], purpose="reauth")
    assert result["session_id"] == first["session_id"] and "token" not in result
    after = env.service.validate_token(first["token"], "native")
    assert after["expires_at"] == before["expires_at"] and after["last_active_at"] == before["last_active_at"]
    assert after["reauth_at"] == env.now[0]


def test_challenge_replay_expiry_and_cross_purpose(env):
    challenge = env.request("POST", "/api/auth/challenge", data={"type": "p256", "purpose": "login"}).get_json()
    proof = {"challenge_id": challenge["id"], "credential_id": env.credential["id"], "signature": sign(env.private, challenge["payload"])}
    assert env.request("POST", "/api/auth/verify", data=proof).status_code == 200
    assert env.request("POST", "/api/auth/verify", data=proof).status_code == 401
    expired = env.request("POST", "/api/auth/challenge", data={"type": "p256", "purpose": "login"}).get_json()
    env.now[0] += 120
    assert env.request("POST", "/api/auth/verify", data={"challenge_id": expired["id"], "credential_id": env.credential["id"],
                                                       "signature": sign(env.private, expired["payload"])}).status_code == 401
    _, _, candidate, _ = enroll(env, env.private, env.credential)
    fresh = env.request("POST", "/api/auth/challenge", data={"type": "p256", "purpose": "login"}).get_json()
    assert env.request("POST", "/api/auth/verify", data={"challenge_id": fresh["id"], "credential_id": env.credential["id"],
                                                       "signature": sign(env.private, candidate["payload"])}).status_code == 401


def test_stream_closure_survives_context_and_never_revives_after_readd(env):
    login_result = login(env)
    token = login_result["token"]
    with env.app.test_request_context("/api/business", base_url=ORIGIN,
                                     headers=dict(NATIVE, Authorization="Bearer " + token)):
        env.app.preprocess_request()
        check = env.service.capture_stream_check()
    assert check() is None
    good = env.keys.path.read_bytes()
    env.keys.path.write_text("damaged", encoding="utf-8")
    assert check()["status"] == 503
    env.keys.path.write_bytes(good)
    assert check() is None
    before = env.keys.read()
    env.keys.mutate(before.revision, lambda entries: entries.clear())
    assert check()["status"] == 401
    empty = env.keys.read()
    env.keys.mutate(empty.revision, lambda entries: KeyStore.add(entries, env.credential))
    assert check()["status"] == 401
    assert login(env)["token"] != token


def test_delete_readd_without_intermediate_request_changes_grant_epoch(env):
    result = login(env)
    before = env.keys.read()
    env.keys.mutate(before.revision, lambda entries: entries.clear())
    empty = env.keys.read()
    env.keys.mutate(empty.revision, lambda entries: KeyStore.add(entries, env.credential))
    assert env.request("GET", "/api/business", token=result["token"]).status_code == 401


def test_candidate_isolation_proof_qr_approval_and_no_auto_login(env):
    owner = login(env)["token"]
    private, credential, created, proof = enroll(env)
    assert proof["status"] == "proved"
    assert created["token"] not in json.dumps(proof)
    assert "#enroll=" in proof["pairing_url"] and "fingerprint=" in proof["pairing_url"]
    assert proof["qr_svg"].startswith("<svg")
    assert proof["pairing_url"].startswith(ORIGIN + "/#")
    assert env.keys.read().find(credential["id"]) is None
    challenge = env.request("POST", "/api/auth/challenge", data={"type": "p256", "purpose": "login", "credential_id": credential["id"]}).get_json()
    assert env.request("POST", "/api/auth/verify", data={"challenge_id": challenge["id"], "credential_id": credential["id"],
                                                       "signature": sign(private, challenge["payload"])}).status_code == 401
    assert env.request("GET", f"/api/auth/enrollments/{created['id']}").status_code == 401
    assert env.request("POST", f"/api/auth/enrollments/{created['id']}/status", data={"token": opaque()}).status_code == 401
    approved = env.request("POST", "/api/auth/credentials", token=owner,
                           data={"expected_revision": env.keys.read().revision, "enrollment_id": created["id"], "name": "approved"})
    assert approved.status_code == 200, approved.get_json()
    status = env.request("POST", f"/api/auth/enrollments/{created['id']}/status", data={"token": created["token"]}).get_json()
    assert status["status"] == "approved" and "token" not in status and "session_id" not in status
    assert login(env, private, credential)["token"]
    repeated = env.request("POST", "/api/auth/credentials", token=owner,
                           data={"expected_revision": env.keys.read().revision, "enrollment_id": created["id"]})
    assert repeated.status_code == 409


def test_pending_and_expired_candidates_cannot_be_approved(env):
    owner = login(env)["token"]
    private, credential = keypair()
    created = env.request("POST", "/api/auth/enrollments", data={"type": "p256", "name": "pending", "public_key": credential["public_key"]}).get_json()
    data = {"expected_revision": env.keys.read().revision, "enrollment_id": created["id"]}
    assert env.request("POST", "/api/auth/credentials", token=owner, data=data).status_code == 409
    env.now[0] += 600
    assert env.request("POST", f"/api/auth/enrollments/{created['id']}/status", data={"token": created["token"]}).get_json()["status"] == "expired"
    assert env.request("POST", f"/api/auth/enrollments/{created['id']}/prove", data={"token": created["token"],
                                                                                 "signature": sign(private, created["payload"])}).status_code == 401


def test_cli_package_requires_verified_state_and_accepts_first_credential(env, tmp_path):
    _, _, created, proof = enroll(env)
    destination = KeyStore(tmp_path / "recovery-keys.json")
    modified = json.loads(json.dumps(proof["package"]))
    modified["credential"]["name"] = "tampered"
    with pytest.raises(AuthError):
        approve_package(destination, env.service.state, modified)
    assert not destination.path.exists()
    snapshot = approve_package(destination, env.service.state, proof["package"])
    assert len(snapshot.credentials) == 1
    assert snapshot.credentials[0]["id"] == proof["package"]["credential"]["id"]
    with pytest.raises(AuthError):
        approve_package(destination, env.service.state, proof["package"])


def test_cli_public_key_only_and_corrupt_file_is_not_repaired_silently(tmp_path, capsys):
    private, credential = keypair()
    public = private.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    imported = import_p256(public, "imported")
    assert imported["id"] == credential["id"]
    path, keys = tmp_path / "public.pem", tmp_path / "keys.json"
    path.write_bytes(public)
    assert keys_main(["--file", str(keys), "add", "--public-key", str(path), "--name", "first"]) == 0
    keys.write_bytes(b"broken")
    assert keys_main(["--file", str(keys), "add", "--public-key", str(path), "--name", "first"]) == 2
    assert keys.read_bytes() == b"broken"
    path.write_bytes(private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    assert keys_main(["--file", str(tmp_path / "other.json"), "add", "--public-key", str(path), "--name", "no"]) == 2
    assert not (tmp_path / "other.json").exists()


def test_public_limits_body_bounds_and_bounded_cleanup(env):
    for index in range(10):
        assert env.request("POST", "/api/auth/enrollments", data={"type": "p256", "name": "limited", "public_key": env.credential["public_key"]}).status_code == 200
    response = env.request("POST", "/api/auth/enrollments", data={"type": "p256", "name": "limited", "public_key": env.credential["public_key"]})
    assert response.status_code == 429 and response.headers["Retry-After"] == "60"
    too_large = env.request("POST", "/api/auth/challenge", data={"padding": "x" * 70000})
    assert too_large.status_code == 413
    env.now[0] += 180
    assert env.request("POST", "/api/auth/challenge", data={"purpose": "login", "type": "p256"}).status_code == 200


def webauthn_registration(private, options, *, origin=ORIGIN, uv=True, synced=False, count=0):
    raw_id = bytes.fromhex("0a" * 32)
    public = private.public_key().public_numbers()
    cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: public.x.to_bytes(32, "big"), -3: public.y.to_bytes(32, "big")})
    flags = 0x41 | (0x04 if uv else 0) | (0x18 if synced else 0)
    auth_data = (hashlib.sha256(options["rp"]["id"].encode()).digest() + bytes([flags]) + count.to_bytes(4, "big")
                 + bytes(16) + len(raw_id).to_bytes(2, "big") + raw_id + cose)
    client = canonical({"type": "webauthn.create", "challenge": options["challenge"], "origin": origin, "crossOrigin": False})
    return {"id": b64(raw_id), "rawId": b64(raw_id), "type": "public-key",
            "response": {"clientDataJSON": b64(client), "attestationObject": b64(cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data}))},
            "clientExtensionResults": {"credProps": {"rk": True}}}


def webauthn_assertion(private, credential, options, *, origin=ORIGIN, rp_id="auth.example", uv=True, count=0, synced=False):
    flags = 0x01 | (0x04 if uv else 0) | (0x18 if synced else 0)
    auth_data = hashlib.sha256(rp_id.encode()).digest() + bytes([flags]) + count.to_bytes(4, "big")
    client = canonical({"type": "webauthn.get", "challenge": options["challenge"], "origin": origin, "crossOrigin": False})
    signature = private.sign(auth_data + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
    return {"id": credential["credential_id"], "rawId": credential["credential_id"], "type": "public-key",
            "response": {"clientDataJSON": b64(client), "authenticatorData": b64(auth_data), "signature": b64(signature),
                         "userHandle": credential["user_handle"]}, "clientExtensionResults": {}}


def registered_webauthn(env, *, synced=False, count=0):
    private = ec.generate_private_key(ec.SECP256R1())
    created_response = env.request("POST", "/api/auth/enrollments", data={"type": "webauthn", "name": "passkey"})
    assert created_response.status_code == 200, created_response.get_json()
    created = created_response.get_json()
    registered_response = env.request("POST", f"/api/auth/enrollments/{created['id']}/prove",
        data={"token": created["token"], "response": webauthn_registration(
            private, created["publicKey"], synced=synced, count=count)})
    assert registered_response.status_code == 200, registered_response.get_json()
    registered = registered_response.get_json()
    assert registered["status"] == "registered"
    credential = env.service.state.enrollment(created["id"])["credential"]
    return private, created, registered, credential


def test_webauthn_real_library_uv_rp_origin_and_synced_counters(env):
    owner = login(env)["token"]
    private = ec.generate_private_key(ec.SECP256R1())
    created = env.request("POST", "/api/auth/enrollments", data={"type": "webauthn", "name": "synced passkey"}).get_json()
    options = created["publicKey"]
    selection = options["authenticatorSelection"]
    assert selection["residentKey"] == "required" and selection["userVerification"] == "required"
    registered = env.request("POST", f"/api/auth/enrollments/{created['id']}/prove",
        data={"token": created["token"], "response": webauthn_registration(private, options, synced=True)})
    assert registered.status_code == 200, registered.get_json()
    assert registered.get_json()["status"] == "registered" and "package" not in registered.get_json()
    credential = env.service.state.enrollment(created["id"])["credential"]
    proof = env.request("POST", f"/api/auth/enrollments/{created['id']}/assert", data={"token": created["token"],
        "response": webauthn_assertion(private, credential, registered.get_json()["publicKey"], synced=True)})
    assert proof.status_code == 200, proof.get_json()
    assert proof.get_json()["package"]["credential"] == credential
    assert env.request("POST", "/api/auth/credentials", token=owner,
                       data={"expected_revision": env.keys.read().revision, "enrollment_id": created["id"]}).status_code == 200
    for count in (5, 3, 0):
        challenge = env.request("POST", "/api/auth/challenge", data={"type": "webauthn", "purpose": "login"}).get_json()
        assert not challenge["publicKey"].get("allowCredentials")
        response = webauthn_assertion(private, credential, challenge["publicKey"], count=count, synced=True)
        verified = env.request("POST", "/api/auth/verify", data={"challenge_id": challenge["id"], "response": response})
        assert verified.status_code == 200, verified.get_json()
    for overrides in ({"uv": False}, {"origin": "https://evil.example"}, {"rp_id": "evil.example"}):
        challenge = env.request("POST", "/api/auth/challenge", data={"type": "webauthn", "purpose": "login"}).get_json()
        response = webauthn_assertion(private, credential, challenge["publicKey"], synced=True, **overrides)
        assert env.request("POST", "/api/auth/verify", data={"challenge_id": challenge["id"], "response": response}).status_code == 401


def test_webauthn_registration_rejects_missing_uv_and_nonresident(env):
    private = ec.generate_private_key(ec.SECP256R1())
    for uv, resident in ((False, True), (True, False)):
        created = env.request("POST", "/api/auth/enrollments", data={"type": "webauthn", "name": "rejected"}).get_json()
        response = webauthn_registration(private, created["publicKey"], uv=uv)
        response["clientExtensionResults"]["credProps"]["rk"] = resident
        assert env.request("POST", f"/api/auth/enrollments/{created['id']}/prove",
                           data={"token": created["token"], "response": response}).status_code == 401


def test_enrollment_approval_has_one_concurrent_consumer(env):
    owner = login(env)["token"]
    _, _, created, _ = enroll(env)
    revision = env.keys.read().revision
    barrier = threading.Barrier(2)

    def approve(_):
        client = env.app.test_client(use_cookies=False)
        barrier.wait()
        response = client.post("/api/auth/credentials", base_url=ORIGIN,
            headers=dict(NATIVE, Authorization="Bearer " + owner),
            json={"expected_revision": revision, "enrollment_id": created["id"]})
        return response.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(approve, range(2))) == [200, 409]
    assert len(env.keys.read().credentials) == 2


def test_first_candidate_can_only_be_trusted_through_server_file_authority(tmp_path):
    instance = make_env(tmp_path, seed=False)
    bootstrap = instance.request("GET", "/api/auth/status")
    assert bootstrap.status_code == 200 and bootstrap.get_json()["authenticated"] is False
    private, credential, created, proof = enroll(instance)
    assert instance.request("POST", "/api/auth/credentials", data={"expected_revision": digest(b""),
                                                                  "enrollment_id": created["id"]}).status_code == 503
    assert not instance.keys.path.exists()
    approve_package(instance.keys, instance.service.state, proof["package"])
    assert login(instance, private, credential)["token"]


def test_revocation_logout_and_session_listing_never_expose_token(env):
    first, second = login(env), login(env)
    listing = env.request("GET", "/api/auth/sessions", token=first["token"]).get_json()
    assert len(listing["sessions"]) == 2
    assert sum(row["current"] for row in listing["sessions"]) == 1
    assert "token" not in json.dumps(listing) and "hash" not in json.dumps(listing)
    assert env.request("DELETE", f"/api/auth/sessions/{second['session_id']}", token=first["token"], data={}).status_code == 200
    assert env.request("GET", "/api/business", token=second["token"]).status_code == 401
    assert env.request("POST", "/api/auth/logout", token=first["token"], data={}).status_code == 200
    assert env.request("GET", "/api/business", token=first["token"]).status_code == 401
    with env.service.state.connection() as conn:
        assert conn.execute("SELECT count(*) FROM audit WHERE event='session_revoked'").fetchone()[0] == 2


def test_no_origin_or_csrf_error_handler_cookie_crash(env):
    browser = env.app.test_client(use_cookies=False)
    response = browser.get("/api/auth/status", base_url=ORIGIN, headers={"Authorization": "Bearer " + opaque()})
    assert response.status_code == 403
    assert "Set-Cookie" not in response.headers
    response = env.request("POST", "/api/auth/enrollments",
                           data={"type": "p256", "name": "\ud800", "public_key": env.credential["public_key"]})
    assert response.status_code == 400


def test_cose_private_parameters_rejected():
    from server.auth.credentials import validate_cose
    private = ec.generate_private_key(ec.SECP256R1())
    public = private.public_key().public_numbers()
    cose = {1: 2, 3: -7, -1: 1, -2: public.x.to_bytes(32, "big"), -3: public.y.to_bytes(32, "big")}
    validate_cose(cbor2.dumps(cose))
    cose[-4] = private.private_numbers().private_value.to_bytes(32, "big")
    with pytest.raises(AuthError):
        validate_cose(cbor2.dumps(cose))


def test_config_normalize_mapping_port_idempotency_and_no_file_creation(tmp_path):
    values = {"mode": "authenticated", "origins": ["https://AUTH.example:443/", ORIGIN],
              "key_file": tmp_path / "not-created" / "keys.json",
              "state_file": tmp_path / "not-created" / "state.sqlite3"}
    config = AuthConfig.normalize(values)
    assert config.origins == (ORIGIN,) and config.rp_id == "auth.example"
    assert AuthConfig.normalize(config) is config
    assert config.normalize() is config and config.normalize().mode == "authenticated"
    assert AuthConfig.normalize(port=8765).origins == ("http://127.0.0.1:8765", "http://localhost:8765")
    assert not (tmp_path / "not-created").exists()
    with pytest.raises(ValueError):
        AuthConfig.normalize(dict(values, unexpected=True))
    with pytest.raises(TypeError):
        AuthConfig.normalize("authenticated")
    for port in (True, 0, 65536, "5002"):
        with pytest.raises(ValueError):
            AuthConfig.normalize(port=port)
    with pytest.raises(ValueError):
        AuthConfig(origins=None)
    with pytest.raises(ValueError):
        AuthConfig(key_file=tmp_path / "same", state_file=tmp_path / "child" / ".." / "same")


@pytest.mark.parametrize("origin", [
    "https://auth.example\\evil", "https://auth.example\x00", "https://auth.example?",
    "https://auth.example#", "https://auth.example:", "https://a..example", "https://-a.example",
    "https://a-.example", "https://a_b.example", "https://%61uth.example", "https://auth.example.",
    "https://\u0430uth.example", "https://auth.example:65536", "https://auth.example:0",
])
def test_origin_identity_rejects_ambiguous_or_nonascii_hosts(origin):
    with pytest.raises(ValueError):
        AuthConfig(mode="authenticated", origins=(origin,))


def test_parent_rp_multi_origin_and_ip_availability():
    origins = ("https://login.example.com", "https://admin.example.com", "https://other.example.org")
    config = AuthConfig(mode="authenticated", origins=origins, rp_id="example.com")
    assert config.webauthn_available(origins[0]) and config.webauthn_available(origins[1])
    assert not config.webauthn_available(origins[2])
    assert not config.webauthn_available("https://unconfigured.example.com")
    for rp_id in ("com", "example.org.evil", "EXAMPLE.com", "a..example.com", "127.0.0.1"):
        with pytest.raises(ValueError):
            AuthConfig(mode="authenticated", origins=origins[:2], rp_id=rp_id)
    ip_config = AuthConfig(mode="authenticated", origins=("https://[::1]:8443", "http://127.0.0.1:5002"))
    assert ip_config.rp_id == "localhost"
    assert all(not ip_config.webauthn_available(origin) for origin in ip_config.origins)


def test_install_mapping_extension_and_security_hook_order(tmp_path):
    from flask import request
    app = Flask(__name__, static_folder=None)
    app.config["TESTING"] = True
    app.add_url_rule("/api/business", "business", lambda: jsonify(secret=True))

    @app.before_request
    def legacy_early_return():
        if request.path == "/api/business":
            return jsonify(bypassed=True)

    @app.after_request
    def legacy_cors(response):
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Cache-Control"] = "public, max-age=3600"
        return response

    config = {"mode": "authenticated", "origins": (ORIGIN,), "key_file": tmp_path / "keys.json",
              "state_file": tmp_path / "state.sqlite3"}
    keys = KeyStore(config["key_file"])
    _, credential = keypair()
    before = keys.read(allow_missing=True)
    keys.mutate(before.revision, lambda entries: KeyStore.add(entries, credential), allow_missing=True)
    service = install_auth(app, config)
    assert app.extensions["nyaliv3_auth"] is service

    @app.after_request
    def later_cors(response):
        response.headers["Access-Control-Allow-Credentials"] = "true"
        return response

    response = app.test_client().get("/api/business", base_url=ORIGIN, headers=NATIVE)
    assert response.status_code == 401 and "bypassed" not in response.get_json()
    assert response.headers["Cache-Control"] == "no-store"
    assert all(not header.startswith("Access-Control-Allow-") for header in response.headers.keys())
    with pytest.raises(RuntimeError):
        install_auth(app, config)


def test_browser_first_key_bootstrap_can_prove_without_trusting_it(tmp_path):
    instance = make_env(tmp_path, seed=False)
    browser = instance.app.test_client()
    status = browser.get("/api/auth/status", base_url=ORIGIN)
    assert status.status_code == 200
    data = status.get_json()
    assert data["authenticated"] is False and data["session_id"] is None
    assert "key_file" not in data and "state_file" not in data and "credentials" not in data
    headers = {"Origin": ORIGIN, "X-CSRF-Token": data["csrf_token"]}
    created = browser.post("/api/auth/enrollments", base_url=ORIGIN, headers=headers,
        json={"type": "p256", "name": "first browser", "public_key": instance.credential["public_key"]})
    assert created.status_code == 200
    created = created.get_json()
    proof = browser.post(f"/api/auth/enrollments/{created['id']}/prove", base_url=ORIGIN, headers=headers,
        json={"token": created["token"], "signature": sign(instance.private, created["payload"])})
    assert proof.status_code == 200 and proof.get_json()["status"] == "proved"
    assert "Set-Cookie" not in proof.headers and "session_id" not in proof.get_json()
    assert browser.get("/api/business", base_url=ORIGIN).status_code == 503
    assert not instance.keys.path.exists()
    instance.keys.path.write_bytes(b"damaged")
    assert browser.get("/api/auth/status", base_url=ORIGIN).status_code == 503


def test_auth_json_encoding_and_uniform_proof_errors(env):
    from server.auth.util import strict_json
    for raw in (b'\xef\xbb\xbf{}', '{}'.encode("utf-16"), '{}'.encode("utf-32"),
                b'{"x":1,"x":2}', b'{"x":NaN}', b'{"x":1e999}', b'{"x":"\\ud800"}'):
        with pytest.raises(AuthError):
            strict_json(raw)
        response = env.client.post("/api/auth/challenge", base_url=ORIGIN, headers=NATIVE,
                                   data=raw, content_type="application/json")
        assert response.status_code == 400
    for challenge_id in (None, "", "not valid", {"id": "x"}):
        response = env.request("POST", "/api/auth/verify", data={"challenge_id": challenge_id})
        assert response.status_code == 401 and response.get_json()["code"] == "invalid_proof"
    for token in (None, "", "invalid==", 123):
        response = env.request("POST", "/api/auth/enrollments/unknown/status", data={"token": token})
        assert response.status_code == 401 and response.get_json()["code"] == "invalid_proof"
    with pytest.raises(AuthError):
        canonical({"surrogate": "\ud800"})


def test_credential_rename_preserves_sessions_but_grant_change_revokes(env):
    result = login(env)
    revision = env.keys.read().revision
    renamed = env.request("PATCH", f"/api/auth/credentials/{env.credential['id']}", token=result["token"],
                          data={"name": "renamed", "expected_revision": revision})
    assert renamed.status_code == 200
    assert env.request("GET", "/api/business", token=result["token"]).status_code == 200
    before = env.keys.read()
    def new_grant(entries):
        entries[0]["grant_id"] = opaque(16)
    env.keys.mutate(before.revision, new_grant)
    assert env.request("GET", "/api/business", token=result["token"]).status_code == 401


def test_observed_revocation_survives_restart_and_old_file_restore(env):
    from server.auth import AuthService
    result = login(env)
    old_bytes = env.keys.path.read_bytes()
    before = env.keys.read()
    env.keys.mutate(before.revision, lambda entries: entries.clear())
    assert env.request("GET", "/api/business", token=result["token"]).status_code == 401
    env.keys.path.write_bytes(old_bytes)
    restarted = AuthService(env.service.config)
    restarted.state.clock = env.service.state.clock
    with pytest.raises(AuthError) as error:
        restarted.validate_token(result["token"], "native")
    assert error.value.status == 401 and error.value.code == "session_revoked"


def test_file_atomic_replace_failure_and_external_revision_change(env, monkeypatch):
    import server.auth.credentials as credentials_module
    original = env.keys.path.read_bytes()
    before = env.keys.read()
    def change_name(entries):
        entries[0]["name"] = "not committed"
    with monkeypatch.context() as patch:
        def fail_replace(*args, **kwargs):
            raise OSError("simulated replace failure")
        patch.setattr(credentials_module.os, "replace", fail_replace)
        with pytest.raises(AuthError) as error:
            env.keys.mutate(before.revision, change_name)
        assert error.value.status == 503
    assert env.keys.path.read_bytes() == original
    assert not list(env.keys.path.parent.glob(env.keys.path.name + ".*.tmp"))
    external = original + b"\n"
    def external_editor(entries):
        change_name(entries)
        env.keys.path.write_bytes(external)
    with pytest.raises(AuthError) as error:
        env.keys.mutate(before.revision, external_editor)
    assert error.value.code == "revision_conflict"
    assert env.keys.path.read_bytes() == external


def test_cli_last_key_empty_revision_and_strict_single_public_pem(env, capsys):
    original = env.keys.path.read_bytes()
    assert keys_main(["--file", str(env.keys.path), "remove", env.credential["id"]]) == 2
    assert env.keys.path.read_bytes() == original
    public = env.private.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    private = env.private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    for raw in (public + private, public + public, public + b"trailing garbage"):
        with pytest.raises(AuthError):
            import_p256(raw, "rejected")
    _, _, created, proof = enroll(env)
    destination = KeyStore(env.path / "new-keys.json")
    with pytest.raises(AuthError) as error:
        approve_package(destination, env.service.state, proof["package"], expected_revision="")
    assert error.value.code == "revision_conflict" and not destination.path.exists()
    assert env.service.state.enrollment(created["id"])["status"] == "proved"


def test_session_active_and_total_capacity_reclaim_only_dead_rows(env, monkeypatch):
    import server.auth.state as state_module
    monkeypatch.setattr(state_module, "MAX_ACTIVE_SESSIONS", 2)
    monkeypatch.setattr(state_module, "MAX_SESSION_RECORDS", 4)
    state = env.service.state
    with env.service.trusted() as snapshot:
        credential = snapshot.credentials[0]
    first, first_token = state.create_session(credential, "native")
    second, second_token = state.create_session(credential, "native")
    with pytest.raises(AuthError) as error:
        state.create_session(credential, "native")
    assert error.value.code == "limited"
    state.revoke(first["id"])
    third, _ = state.create_session(credential, "native")
    state.revoke(second["id"])
    fourth, fourth_token = state.create_session(credential, "native")
    state.revoke(third["id"])
    fifth, fifth_token = state.create_session(credential, "native")
    assert state.validate_session(fourth_token, "native")["id"] == fourth["id"]
    assert state.validate_session(fifth_token, "native")["id"] == fifth["id"]
    with state.connection() as conn:
        assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] <= 4
    for token in (first_token, second_token):
        with pytest.raises(AuthError):
            state.validate_session(token, "native")


def test_challenge_active_total_caps_and_evicted_replay(env, monkeypatch):
    import server.auth.state as state_module
    monkeypatch.setattr(state_module, "MAX_CHALLENGES", 2)
    monkeypatch.setattr(state_module, "MAX_CHALLENGE_RECORDS", 3)
    state = env.service.state
    def create():
        return state.create_challenge(kind="p256", purpose="login", origin=ORIGIN, client="native",
            binding="native", credential_id=None, session_id=None, payload={"payload": b64(b"test")})
    first, second = create(), create()
    with pytest.raises(AuthError) as error:
        create()
    assert error.value.code == "limited"
    state.claim_challenge(first)
    third = create()
    state.claim_challenge(second)
    fourth = create()
    with state.connection() as conn:
        assert conn.execute("SELECT count(*) FROM challenges").fetchone()[0] <= 3
    for used in (first, second):
        with pytest.raises(AuthError):
            state.claim_challenge(used)
    assert state.claim_challenge(third)["id"] == third
    assert state.claim_challenge(fourth)["id"] == fourth


def test_enrollment_capacity_and_global_limit_persist_failed_attempts(env, monkeypatch):
    import server.auth.state as state_module
    monkeypatch.setattr(state_module, "MAX_ENROLLMENTS", 2)
    monkeypatch.setattr(state_module, "MAX_ENROLLMENT_RECORDS", 3)
    state = env.service.state
    def create():
        eid, token = opaque(24), opaque()
        state.create_enrollment(enrollment_id=eid, token=token, kind="p256", name="test", origin=ORIGIN,
                                client="native", payload={})
        return eid
    first, second = create(), create()
    with pytest.raises(AuthError):
        create()
    state.fail_proof(first)
    third = create()
    state.fail_proof(second)
    fourth = create()
    with state.connection() as conn:
        assert conn.execute("SELECT count(*) FROM enrollments").fetchone()[0] <= 3
    assert state.enrollment(third)["status"] == state.enrollment(fourth)["status"] == "pending"
    for index in range(10):
        try:
            state.limit("isolated", str(index), per_minute=10, global_limit=3)
            assert index < 3
        except AuthError as error:
            assert index >= 3 and error.code == "limited"
    with state.connection() as conn:
        assert conn.execute("SELECT count(*) FROM rate_limits WHERE scope='isolated'").fetchone()[0] == 4
        assert conn.execute("SELECT count FROM rate_limits WHERE scope='isolated' AND subject='global'").fetchone()[0] == 10


def test_cleanup_only_bounded_challenge_batch(env):
    state = env.service.state
    with state.transaction() as conn:
        conn.executemany("INSERT INTO challenges(id,kind,purpose,origin,client,binding,payload,expires_at) "
                         "VALUES(?,'p256','login',?,'native','native','{}',?)",
                         [(str(index), ORIGIN, env.now[0] - 1) for index in range(250)])
        state.cleanup(conn)
        assert conn.execute("SELECT count(*) FROM challenges").fetchone()[0] == 50


def trusted_webauthn(env, *, synced=False):
    owner = login(env)["token"]
    private, created, registered, credential = registered_webauthn(env, synced=synced)
    proof = env.request("POST", f"/api/auth/enrollments/{created['id']}/assert", data={"token": created["token"],
        "response": webauthn_assertion(private, credential, registered["publicKey"], synced=synced)})
    assert proof.status_code == 200, proof.get_json()
    assert proof.get_json()["package"]["credential"] == credential
    approved = env.request("POST", "/api/auth/credentials", token=owner, data={"expected_revision": env.keys.read().revision,
                          "enrollment_id": created["id"]})
    assert approved.status_code == 200, approved.get_json()
    return private, credential


def assert_webauthn(env, private, credential, *, count=0, synced=False, token=None, purpose="login", mutate=None):
    challenge_response = env.request("POST", "/api/auth/challenge", token=token,
                                    data={"type": "webauthn", "purpose": purpose})
    assert challenge_response.status_code == 200, challenge_response.get_json()
    challenge = challenge_response.get_json()
    response = webauthn_assertion(private, credential, challenge["publicKey"], count=count, synced=synced)
    if mutate:
        mutate(response)
    return env.request("POST", "/api/auth/verify", token=token,
                       data={"challenge_id": challenge["id"], "response": response})


@pytest.mark.parametrize("synced", [False, True])
def test_webauthn_backup_eligibility_cannot_change(env, synced):
    private, credential = trusted_webauthn(env, synced=synced)
    assert assert_webauthn(env, private, credential, count=1, synced=synced).status_code == 200
    assert assert_webauthn(env, private, credential, count=2, synced=not synced).status_code == 401
    if not synced:
        assert assert_webauthn(env, private, credential, count=1, synced=False).status_code == 401
        assert assert_webauthn(env, private, credential, count=0, synced=False).status_code == 401
    assert assert_webauthn(env, private, credential, count=2, synced=synced).status_code == 200


def test_webauthn_preloaded_key_learns_backup_eligibility_from_verified_assertion(env):
    private, credential = trusted_webauthn(env, synced=True)
    with env.service.state.transaction() as conn:
        conn.execute("DELETE FROM authenticator_state")
    assert env.service.state.counter(credential) == (0, None)
    assert assert_webauthn(env, private, credential, synced=True).status_code == 200
    assert env.service.state.counter(credential) == (0, True)


def test_webauthn_same_credential_reauth_handle_and_cross_origin_checks(env):
    private, credential = trusted_webauthn(env)
    authenticated = assert_webauthn(env, private, credential, count=1).get_json()
    token = authenticated["token"]
    env.now[0] += RECENT_TTL + 1
    wrong_kind = env.request("POST", "/api/auth/challenge", token=token, data={"type": "p256", "purpose": "reauth"})
    assert wrong_kind.status_code == 401
    before = env.service.validate_token(token, "native")
    verified = assert_webauthn(env, private, credential, count=2, token=token, purpose="reauth")
    assert verified.status_code == 200 and "token" not in verified.get_json()
    assert verified.get_json()["session_id"] == authenticated["session_id"]
    after = env.service.validate_token(token, "native")
    assert after["expires_at"] == before["expires_at"] and after["last_active_at"] == before["last_active_at"]
    def wrong_handle(response):
        response["response"]["userHandle"] = opaque()
    assert assert_webauthn(env, private, credential, count=3, mutate=wrong_handle).status_code == 401
    def iframe_context(response):
        data = json.loads(unb64(response["response"]["clientDataJSON"]))
        data["crossOrigin"] = True
        response["response"]["clientDataJSON"] = b64(canonical(data))
    assert assert_webauthn(env, private, credential, count=3, mutate=iframe_context).status_code == 401


def test_webauthn_parent_domain_ceremonies_use_exact_origin():
    from server.auth import crypto
    private = ec.generate_private_key(ec.SECP256R1())
    origin, rp_id, handle = "https://login.example.com", "example.com", opaque()
    options = crypto.registration_options(rp_id, bytes(32), unb64(handle))
    response = webauthn_registration(private, options, origin=origin)
    credential, count, multi = crypto.verify_registration(response, challenge=options["challenge"], origin=origin,
        rp_id=rp_id, user_handle=handle, credential_name="parent RP", now=1700000000)
    authentication = crypto.authentication_options(rp_id, bytes.fromhex("ab" * 32))
    assertion = webauthn_assertion(private, credential, authentication, origin=origin, rp_id=rp_id, count=1)
    assert crypto.verify_assertion(assertion, credential, challenge=authentication["challenge"], origin=origin,
        rp_id=rp_id, sign_count=count, multi_device=multi) == (1, False)
    with pytest.raises(AuthError):
        crypto.verify_assertion(assertion, credential, challenge=authentication["challenge"], origin="https://admin.example.com",
            rp_id=rp_id, sign_count=count, multi_device=multi)


def test_sensitive_session_revocation_requires_recent_auth(env):
    first, second = login(env), login(env)
    env.now[0] += RECENT_TTL
    response = env.request("DELETE", f"/api/auth/sessions/{second['session_id']}", token=first["token"], data={})
    assert response.status_code == 403 and response.get_json()["code"] == "reauth_required"
    assert env.request("GET", "/api/business", token=second["token"]).status_code == 200
    login(env, token=first["token"], purpose="reauth")
    assert env.request("DELETE", f"/api/auth/sessions/{second['session_id']}", token=first["token"], data={}).status_code == 200
    assert env.request("GET", "/api/business", token=second["token"]).status_code == 401


def test_candidate_failed_signature_is_one_shot_and_never_trusted(env):
    wrong, _ = keypair()
    created = env.request("POST", "/api/auth/enrollments", data={"type": "p256", "name": "candidate",
                          "public_key": env.credential["public_key"]}).get_json()
    path = f"/api/auth/enrollments/{created['id']}/prove"
    assert env.request("POST", path, data={"token": created["token"], "signature": sign(wrong, created["payload"])}).status_code == 401
    assert env.request("POST", path, data={"token": created["token"], "signature": sign(env.private, created["payload"])}).status_code == 401
    status = env.request("POST", f"/api/auth/enrollments/{created['id']}/status", data={"token": created["token"]}).get_json()
    assert status == {"status": "expired"}
    with env.service.state.connection() as conn:
        assert conn.execute("SELECT count(*) FROM authenticator_state").fetchone()[0] == 0


@pytest.mark.parametrize("label", ["a\u202eb", "a\u200bb", "a\x85b", "a\x00b"])
def test_credential_names_reject_invisible_control_formatting(env, label):
    response = env.request("POST", "/api/auth/enrollments", data={"type": "p256", "name": label,
                           "public_key": env.credential["public_key"]})
    assert response.status_code == 400


def test_ipv6_origin_is_canonical_and_not_webauthn():
    config = AuthConfig(mode="authenticated", origins=("https://[0:0:0:0:0:0:0:1]:8443",))
    assert config.origins == ("https://[::1]:8443",)
    assert config.rp_id == "localhost" and not config.webauthn_available(config.origins[0])


def test_auth_sources_are_utf8_ascii_identifiers_and_compile_without_execution():
    import io
    import tokenize
    root = Path(__file__).resolve().parents[1]
    paths = list((root / "server" / "auth").glob("*.py")) + [root / "server" / "auth_keys.py", Path(__file__)]
    for path in paths:
        raw = path.read_bytes()
        source = raw.decode("utf-8")
        assert not source.startswith("\ufeff") and "\x00" not in source and "\ufffd" not in source
        compile(source, str(path), "exec")
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.NAME:
                assert token.string.isascii(), (path.name, token.start, token.string)


def test_webauthn_fmt_none_stops_at_registered_without_package_or_approval(env):
    owner = login(env)["token"]
    _, created, registered, credential = registered_webauthn(env)
    assert set(registered) == {"status", "publicKey"}
    options = registered["publicKey"]
    assert options["challenge"] != created["publicKey"]["challenge"]
    assert len(unb64(options["challenge"])) == 32
    assert options["userVerification"] == "required"
    assert options["rpId"] == "auth.example"
    assert options["allowCredentials"] == [{"id": credential["credential_id"], "type": "public-key"}]
    row = env.service.state.enrollment(created["id"])
    assert row["status"] == "registered" and row["proof_used"] == 1
    assert row["token_hash"] == digest(created["token"])
    assert row["payload"]["authenticator"] == {"sign_count": 0, "multi_device": False}
    assert row["payload"]["assertion"]["challenge"] == options["challenge"]
    assert row["payload"]["assertion"]["expires_at"] == env.now[0] + 120
    path = f"/api/auth/enrollments/{created['id']}"
    assert env.request("POST", path + "/status", data={"token": created["token"]}).get_json() == {"status": "registered"}
    assert env.request("GET", path, token=owner).get_json() == {"status": "registered"}
    assert env.request("GET", path + "/assert").status_code == 401
    assert env.request("POST", path + "/assert/other", data={"token": created["token"]}).status_code == 401
    approval = {"enrollment_id": created["id"], "expected_revision": env.keys.read().revision}
    assert env.request("POST", "/api/auth/credentials", data=approval, token=owner).status_code == 409
    forged_package = {"version": 1, "enrollment_id": created["id"], "credential": credential,
                      "fingerprint": fingerprint(credential), "expires_at": row["expires_at"]}
    before = env.keys.path.read_bytes()
    with pytest.raises(AuthError) as error:
        approve_package(env.keys, env.service.state, forged_package)
    assert error.value.code == "enrollment_unavailable"
    assert env.keys.path.read_bytes() == before
    with pytest.raises(AuthError):
        env.service.state.finish_proof(created["id"], credential)
    assert env.request("POST", path + "/prove", data={"token": created["token"]}).status_code == 401
    assert env.service.state.enrollment(created["id"])["status"] == "registered"
    with env.service.state.connection() as conn:
        assert conn.execute("SELECT count(*) FROM authenticator_state").fetchone()[0] == 0


def test_webauthn_candidate_real_signature_finishes_package_and_cli_counter(env):
    private, created, registered, credential = registered_webauthn(env, count=3)
    path = f"/api/auth/enrollments/{created['id']}/assert"
    data = {"token": created["token"], "response": webauthn_assertion(
        private, credential, registered["publicKey"], count=4)}
    response = env.request("POST", path, data=data)
    assert response.status_code == 200, response.get_json()
    proof = response.get_json()
    assert proof["ok"] is True and proof["status"] == "proved"
    assert proof["package"]["credential"] == credential
    assert proof["qr_svg"].startswith("<svg") and proof["pairing_url"].startswith(ORIGIN + "/#enroll=")
    assert created["token"] not in json.dumps(proof)
    assert "session_id" not in proof and "Set-Cookie" not in response.headers
    row = env.service.state.enrollment(created["id"])
    assert row["proof_used"] == 2 and row["payload"]["authenticator"] == {"sign_count": 4, "multi_device": False}
    assert env.keys.read().find(credential["id"]) is None
    with env.service.state.connection() as conn:
        assert conn.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM authenticator_state").fetchone()[0] == 0
    assert env.request("POST", path, data=data).status_code == 401
    assert env.service.state.enrollment(created["id"])["status"] == "proved"
    approve_package(env.keys, env.service.state, proof["package"])
    assert env.service.state.counter(credential) == (4, False)
    assert assert_webauthn(env, private, credential, count=5).status_code == 200


@pytest.mark.parametrize('omitted', [False, True])
def test_selected_enrollment_assertion_allows_optional_handle_but_discovery_requires_it(env, omitted):
    # The standard assertion response has nullable userHandle when a specific
    # credential was selected by allowCredentials. Login remains discoverable.
    private, created, registered, credential = registered_webauthn(env)
    response = webauthn_assertion(private, credential, registered['publicKey'], count=1)
    if omitted:
        response['response'].pop('userHandle')
    else:
        response['response']['userHandle'] = None
    proved = env.request('POST', f"/api/auth/enrollments/{created['id']}/assert",
        data={'token': created['token'], 'response': response})
    assert proved.status_code == 200, proved.get_json()
    approve_package(env.keys, env.service.state, proved.get_json()['package'])

    def missing_handle(assertion):
        if omitted:
            assertion['response'].pop('userHandle')
        else:
            assertion['response']['userHandle'] = None

    assert assert_webauthn(env, private, credential, count=2, mutate=missing_handle).status_code == 401
    assert assert_webauthn(env, private, credential, count=2).status_code == 200


@pytest.mark.parametrize("fault", [
    "signature", "raw_id", "handle", "challenge", "registration_challenge",
    "origin", "rp_id", "uv", "backup", "counter", "cross_origin",
])
def test_webauthn_candidate_forgery_consumes_assertion_once(env, fault):
    private, created, registered, credential = registered_webauthn(env, count=3)
    options = dict(registered["publicKey"])
    signer = ec.generate_private_key(ec.SECP256R1()) if fault == "signature" else private
    if fault in ("challenge", "registration_challenge"):
        options["challenge"] = opaque() if fault == "challenge" else created["publicKey"]["challenge"]
    response = webauthn_assertion(signer, credential, options,
        origin="https://evil.example" if fault == "origin" else ORIGIN,
        rp_id="evil.example" if fault == "rp_id" else "auth.example",
        uv=fault != "uv", count=3 if fault == "counter" else 4, synced=fault == "backup")
    if fault == "raw_id":
        response["id"] = response["rawId"] = opaque()
    if fault == "handle":
        response["response"]["userHandle"] = opaque()
    if fault == "cross_origin":
        client_data = json.loads(unb64(response["response"]["clientDataJSON"]))
        client_data["crossOrigin"] = True
        response["response"]["clientDataJSON"] = b64(canonical(client_data))
    path = f"/api/auth/enrollments/{created['id']}/assert"
    assert env.request("POST", path, data={"token": created["token"], "response": response}).status_code == 401
    valid = webauthn_assertion(private, credential, registered["publicKey"], count=4)
    assert env.request("POST", path, data={"token": created["token"], "response": valid}).status_code == 401
    assert env.request("POST", f"/api/auth/enrollments/{created['id']}/status",
                       data={"token": created["token"]}).get_json() == {"status": "expired"}
    row = env.service.state.enrollment(created["id"])
    assert row["proof_used"] == 2 and row["payload"]["authenticator"]["sign_count"] == 3
    assert env.keys.read().find(credential["id"]) is None
    with env.service.state.connection() as conn:
        assert conn.execute("SELECT count(*) FROM authenticator_state").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM audit WHERE event='enrollment_proved'").fetchone()[0] == 0


def test_webauthn_assertion_token_and_candidate_isolation(env):
    private1, created1, registered1, credential1 = registered_webauthn(env)
    private2, created2, registered2, credential2 = registered_webauthn(env)
    path1 = f"/api/auth/enrollments/{created1['id']}/assert"
    data1 = webauthn_assertion(private1, credential1, registered1["publicKey"])
    for token in (None, opaque(), created2["token"]):
        assert env.request("POST", path1, data={"token": token, "response": data1}).status_code == 401
    assert env.service.state.enrollment(created1["id"])["proof_used"] == 1
    data2 = webauthn_assertion(private2, credential2, registered2["publicKey"])
    assert env.request("POST", path1, data={"token": created1["token"], "response": data2}).status_code == 401
    assert env.request("POST", path1, data={"token": created1["token"], "response": data1}).status_code == 401
    response = env.request("POST", f"/api/auth/enrollments/{created2['id']}/assert",
                           data={"token": created2["token"], "response": data2})
    assert response.status_code == 200 and response.get_json()["status"] == "proved"


@pytest.mark.parametrize("context", ["client", "origin"])
def test_webauthn_candidate_assertion_context_mismatch_is_one_shot(env, context):
    private, created, registered, credential = registered_webauthn(env)
    path = f"/api/auth/enrollments/{created['id']}/assert"
    data = {"token": created["token"], "response": webauthn_assertion(private, credential, registered["publicKey"])}
    if context == "origin":
        other_origin = ORIGIN + ":8443"
        env.service.config = AuthConfig(mode="authenticated", origins=(ORIGIN, other_origin), rp_id="auth.example",
                                        key_file=env.keys.path, state_file=env.service.state.path)
        response = env.request("POST", path, data=data, base_url=other_origin)
    else:
        browser = env.app.test_client()
        csrf = browser.get("/api/auth/status", base_url=ORIGIN).get_json()["csrf_token"]
        response = browser.post(path, json=data, base_url=ORIGIN, headers={"Origin": ORIGIN, "X-CSRF-Token": csrf})
    assert response.status_code == 401
    assert env.request("POST", path, data=data).status_code == 401
    assert env.service.state.enrollment(created["id"])["status"] == "expired"


@pytest.mark.parametrize("registration_delay", [0, 590])
def test_webauthn_assertion_expires_at_challenge_or_enrollment_deadline(env, registration_delay):
    private = ec.generate_private_key(ec.SECP256R1())
    created = env.request("POST", "/api/auth/enrollments", data={"type": "webauthn", "name": "expiry"}).get_json()
    expires_at = env.service.state.enrollment(created["id"])["expires_at"]
    env.now[0] += registration_delay
    registered_response = env.request("POST", f"/api/auth/enrollments/{created['id']}/prove", data={"token": created["token"],
        "response": webauthn_registration(private, created["publicKey"])})
    assert registered_response.status_code == 200, registered_response.get_json()
    options = registered_response.get_json()["publicKey"]
    row = env.service.state.enrollment(created["id"])
    deadline = min(expires_at, env.now[0] + 120)
    assert row["payload"]["assertion"]["expires_at"] == deadline
    assert options["timeout"] == (deadline - env.now[0]) * 1000
    assertion = webauthn_assertion(private, row["credential"], options)
    env.now[0] = deadline
    assert env.request("POST", f"/api/auth/enrollments/{created['id']}/assert",
                       data={"token": created["token"], "response": assertion}).status_code == 401
    assert env.request("POST", f"/api/auth/enrollments/{created['id']}/status",
                       data={"token": created["token"]}).get_json() == {"status": "expired"}


def test_webauthn_registration_and_assertion_each_have_one_concurrent_consumer(env):
    private = ec.generate_private_key(ec.SECP256R1())
    created = env.request("POST", "/api/auth/enrollments", data={"type": "webauthn", "name": "race"}).get_json()
    path = f"/api/auth/enrollments/{created['id']}"
    assert env.request("POST", path + "/assert", data={"token": created["token"], "response": {}}).status_code == 401
    assert env.service.state.enrollment(created["id"])["proof_used"] == 0
    registration = webauthn_registration(private, created["publicKey"])
    barrier = threading.Barrier(6)

    def race(suffix, response):
        client = env.app.test_client(use_cookies=False)
        barrier.wait()
        result = client.post(path + suffix, base_url=ORIGIN, headers=NATIVE,
                             json={"token": created["token"], "response": response})
        return result.status_code, result.get_json()

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: race("/prove", registration), range(6)))
    assert sorted(status for status, _ in results) == [200, 401, 401, 401, 401, 401]
    registered = next(result for status, result in results if status == 200)
    assert registered["status"] == "registered" and "package" not in registered
    credential = env.service.state.enrollment(created["id"])["credential"]
    assertion = webauthn_assertion(private, credential, registered["publicKey"])
    barrier = threading.Barrier(6)
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: race("/assert", assertion), range(6)))
    assert sorted(status for status, _ in results) == [200, 401, 401, 401, 401, 401]
    assert next(result for status, result in results if status == 200)["status"] == "proved"
    assert env.request("POST", path + "/assert", data={"token": created["token"], "response": assertion}).status_code == 401
    with env.service.state.connection() as conn:
        assert conn.execute("SELECT count(*) FROM audit WHERE event='enrollment_registered'").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM audit WHERE event='enrollment_proved'").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM authenticator_state").fetchone()[0] == 0


def test_registered_and_asserting_candidates_count_toward_capacity(env, monkeypatch):
    import server.auth.state as state_module
    monkeypatch.setattr(state_module, "MAX_ENROLLMENTS", 1)
    _, created, _, _ = registered_webauthn(env)
    state = env.service.state

    def create():
        state.create_enrollment(enrollment_id=opaque(24), token=opaque(), kind="p256", name="blocked", origin=ORIGIN,
                                client="native", payload={})

    with pytest.raises(AuthError) as error:
        create()
    assert error.value.code == "limited"
    state.claim_enrollment_assertion(created["id"], created["token"])
    with pytest.raises(AuthError) as error:
        create()
    assert error.value.code == "limited"
    state.fail_proof(created["id"])
    create()


def test_enrollment_assert_endpoint_does_not_change_p256_proof(env):
    private, credential = keypair("unchanged P-256")
    created = env.request("POST", "/api/auth/enrollments", data={"type": "p256", "name": credential["name"],
                          "public_key": credential["public_key"]}).get_json()
    path = f"/api/auth/enrollments/{created['id']}"
    assert env.request("POST", path + "/assert", data={"token": created["token"], "response": {}}).status_code == 401
    assert env.service.state.enrollment(created["id"])["proof_used"] == 0
    proof = env.request("POST", path + "/prove", data={"token": created["token"], "signature": sign(private, created["payload"])})
    assert proof.status_code == 200 and proof.get_json()["status"] == "proved"
    assert proof.get_json()["package"]["credential"]["id"] == credential["id"]
    assert env.request("POST", path + "/assert", data={"token": created["token"], "response": {}}).status_code == 401
    assert env.service.state.enrollment(created["id"])["status"] == "proved"


def test_legacy_registration_only_webauthn_candidates_cannot_be_approved(env):
    owner = login(env)["token"]
    _, created, _, credential = registered_webauthn(env)
    # Simulate an unapproved candidate persisted by the old fmt:none flow.
    with env.service.state.transaction() as conn:
        conn.execute("UPDATE enrollments SET status='proved',proof_used=1 WHERE id=?", (created["id"],))
    row = env.service.state.enrollment(created["id"])
    assert row["status"] == "expired"
    assert env.request("POST", f"/api/auth/enrollments/{created['id']}/status",
                       data={"token": created["token"]}).get_json() == {"status": "expired"}
    data = {"enrollment_id": created["id"], "expected_revision": env.keys.read().revision}
    assert env.request("POST", "/api/auth/credentials", token=owner, data=data).status_code == 409
    package = {"version": 1, "enrollment_id": created["id"], "credential": credential,
               "fingerprint": fingerprint(credential), "expires_at": row["expires_at"]}
    with pytest.raises(AuthError):
        approve_package(env.keys, env.service.state, package)


def test_browser_first_webauthn_candidate_requires_assertion_and_csrf(tmp_path):
    instance = make_env(tmp_path, seed=False)
    browser = instance.app.test_client()
    csrf = browser.get("/api/auth/status", base_url=ORIGIN).get_json()["csrf_token"]
    headers = {"Origin": ORIGIN, "X-CSRF-Token": csrf}
    created_response = browser.post("/api/auth/enrollments", base_url=ORIGIN, headers=headers,
                                    json={"type": "webauthn", "name": "first browser passkey"})
    assert created_response.status_code == 200, created_response.get_json()
    created = created_response.get_json()
    private = ec.generate_private_key(ec.SECP256R1())
    path = f"/api/auth/enrollments/{created['id']}"
    registered_response = browser.post(path + "/prove", base_url=ORIGIN, headers=headers,
        json={"token": created["token"], "response": webauthn_registration(private, created["publicKey"])})
    assert registered_response.status_code == 200, registered_response.get_json()
    registered = registered_response.get_json()
    assert registered["status"] == "registered" and "package" not in registered
    credential = instance.service.state.enrollment(created["id"])["credential"]
    data = {"token": created["token"], "response": webauthn_assertion(private, credential, registered["publicKey"])}
    denied_response = browser.post(path + "/assert", base_url=ORIGIN, headers={"Origin": ORIGIN}, json=data)
    assert denied_response.status_code == 403
    assert instance.service.state.enrollment(created["id"])["proof_used"] == 1
    proof = browser.post(path + "/assert", base_url=ORIGIN, headers=headers, json=data)
    assert proof.status_code == 200, proof.get_json()
    assert proof.get_json()["status"] == "proved" and proof.get_json()["package"]["credential"] == credential
    assert "Set-Cookie" not in proof.headers and "session_id" not in proof.get_json()
    assert not instance.keys.path.exists()
    assert browser.get("/api/business", base_url=ORIGIN).status_code == 503
