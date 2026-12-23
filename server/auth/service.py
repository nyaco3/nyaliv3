"""Authentication policy independent of business APIs and runtime cancellation."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from io import BytesIO
import secrets
from urllib.parse import urlencode

from . import crypto
from .config import AuthConfig
from .credentials import KeyStore, fingerprint, normalize_credential, normalize_jwk, p256_id, trust_ref
from .errors import AuthError, denied, invalid, log_rejection, unavailable
from .state import CHALLENGE_TTL, ENROLLMENT_TTL, RECENT_TTL, StateStore
from .util import b64, digest, identifier, name, opaque, unb64


class AuthService:
    def __init__(self, config: AuthConfig):
        self.config = config
        self.keys = KeyStore(config.key_file)
        self.state = StateStore(config.state_file)

    @property
    def local(self) -> bool:
        return self.config.mode == "local"

    @contextmanager
    def trusted(self, *, allow_missing: bool = False):
        # Do not retain a last-good list. Reload under the process-shared lock on
        # every authorization, including every stream access_check invocation.
        # Observe a missing root as an empty trust set before rejecting access:
        # restoring the old file must not revive sessions that saw its deletion.
        # Only bootstrap/local callers may actually proceed with that snapshot.
        # Malformed/unreadable files remain errors, never a last-good fallback.
        with self.keys.locked():
            snapshot = self.keys.read_locked(allow_missing=True)
            self.state.sync_trust(snapshot)
            if snapshot.revision == digest(b'') and not (self.local or allow_missing):
                raise unavailable()
            yield snapshot

    def validate_token(self, token: str | None, client: str) -> dict:
        with self.trusted() as snapshot:
            if not token:
                raise AuthError("auth_required", "请先登录", 401)
            try:
                unb64(token, minimum=32, maximum=32)
            except AuthError:
                raise AuthError("auth_required", "请先登录", 401) from None
            session = self.state.validate_session(token, client)
            credential = snapshot.find(session["credential_id"])
            if credential is None or trust_ref(credential) != session["trust_ref"]:
                self.state.revoke(session["id"], reason="credential_changed")
                raise AuthError("session_revoked", "登录会话已撤销", 401)
            return session

    def current(self, *, required: bool = True) -> dict | None:
        """Request-only helper; stream closures never call this method."""
        from flask import g
        if self.local:
            return None
        try:
            session = self.validate_token(g.auth_token, g.auth_client)
            g.auth_session = session
            return session
        except AuthError as exc:
            if not required and exc.status == 401:
                return None
            raise

    def recent(self, session: dict | None = None) -> None:
        if self.local:
            return
        if session is None:
            session = self.current()
        if self.state.now() - session["reauth_at"] >= RECENT_TTL:
            raise AuthError("reauth_required", "此操作需要在最近 5 分钟内重新认证", 403)

    def capture_stream_check(self) -> Callable[[], dict | None]:
        """Capture request credentials; returned callable has no Flask dependency.

        The caller invokes this immediately before output and at least once per
        second while waiting. A failure terminates only that subscription.
        """
        if self.local:
            return lambda: None
        from flask import g
        token, client = g.auth_token, g.auth_client

        def check():
            try:
                self.validate_token(token, client)
                return None
            except AuthError as exc:
                log_rejection(exc, 'stream')
                return {"type": "auth_required", "code": exc.code,
                        "status": exc.status, "content": exc.message}
        return check

    @staticmethod
    def request_context() -> tuple[str, str, str]:
        from flask import g
        return g.auth_origin, g.auth_client, g.auth_binding

    def challenge(self, data: dict) -> dict:
        kind, purpose = data.get("type"), data.get("purpose", "login")
        if kind not in ("p256", "webauthn") or purpose not in ("login", "reauth"):
            raise invalid()
        cid = data.get("credential_id")
        if cid is not None:
            cid = identifier(cid)
        origin, client, binding = self.request_context()
        session = None
        # Also verify config availability before issuing a login challenge.
        with self.trusted() as snapshot:
            if purpose == "reauth":
                if self.local:
                    raise invalid("本地免认证模式无需再次认证")
                session = self.current()
                credential = snapshot.find(session["credential_id"])
                if (credential is None or credential["type"] != kind
                        or (cid is not None and cid != credential["id"])):
                    raise denied()
                cid = credential["id"]
        challenge_id = opaque(24)
        if kind == "p256":
            payload = {"payload": crypto.signed_payload(instance=self.state.instance_id, origin=origin,
                       purpose=purpose, request_id=challenge_id, credential_id=cid,
                       session_id=session["id"] if session else None)}
            response = dict(payload)
        else:
            if not self.config.webauthn_available(origin):
                raise AuthError("webauthn_unavailable", "此站点来源不支持配置的 Passkey RP ID", 400)
            challenge = secrets.token_bytes(32)
            payload = {"challenge": b64(challenge), "rp_id": self.config.rp_id}
            response = {"publicKey": crypto.authentication_options(self.config.rp_id, challenge)}
        self.state.create_challenge(kind=kind, purpose=purpose, origin=origin, client=client,
                                    binding=binding, credential_id=cid, session_id=session["id"] if session else None,
                                    payload=payload, challenge_id=challenge_id)
        return dict(response, id=challenge_id, expires_in=CHALLENGE_TTL)

    def verify(self, data: dict) -> tuple[dict, str | None]:
        try:
            challenge_id = identifier(data.get("challenge_id"))
        except AuthError:
            raise denied() from None
        row = self.state.claim_challenge(challenge_id)
        origin, client, binding = self.request_context()
        if row["origin"] != origin or row["client"] != client or not secrets.compare_digest(row["binding"], binding):
            raise denied()
        with self.trusted() as snapshot:
            session = None
            if row["purpose"] == "reauth":
                session = self.current()
                if session is None or row["session_id"] != session["id"]:
                    raise denied()
            try:
                if row["kind"] == "p256":
                    cid = identifier(data.get("credential_id"))
                    credential = snapshot.find(cid)
                else:
                    response = data.get("response")
                    if not isinstance(response, dict):
                        raise denied()
                    raw_id = b64(unb64(response.get("rawId"), maximum=1024))
                    credential = next((c for c in snapshot.credentials if c["type"] == "webauthn"
                                       and c["credential_id"] == raw_id), None)
                if (credential is None or credential["type"] != row["kind"]
                        or (row["credential_id"] is not None and credential["id"] != row["credential_id"])
                        or (session is not None and session["credential_id"] != credential["id"])):
                    raise denied()
                if row["kind"] == "p256":
                    crypto.verify_p256(credential["public_key"], row["payload"]["payload"], data.get("signature"))
                else:
                    count, multi = self.state.counter(credential)
                    count, multi = crypto.verify_assertion(data.get("response"), credential,
                        challenge=row["payload"]["challenge"], origin=origin, rp_id=row["payload"]["rp_id"],
                        sign_count=count, multi_device=multi)
                    self.state.update_counter(credential, count, multi)
            except AuthError as exc:
                if exc.status >= 500:
                    raise
                self.state.audit("proof_failed")
                raise denied() from None
            if session is not None:
                self.state.reauthenticate(session["id"], credential["id"])
                # Reauthentication neither replaces the token nor renews absolute expiry.
                return {"ok": True, "authenticated": True, "session_id": session["id"]}, None
            session, token = self.state.create_session(credential, client)
            result = {"ok": True, "authenticated": True, "session_id": session["id"]}
            if client == "native":
                result["token"] = token
            return result, token

    def enrollment_create(self, data: dict) -> dict:
        kind, label = data.get("type"), name(data.get("name"))
        if kind not in ("p256", "webauthn"):
            raise invalid()
        origin, client, _ = self.request_context()
        eid, token = opaque(24), opaque()
        if kind == "p256":
            jwk = normalize_jwk(data.get("public_key"))
            credential = normalize_credential({"id": p256_id(jwk), "name": label, "type": kind,
                                               "public_key": jwk, "created_at": self.state.now()})
            signature_payload = crypto.signed_payload(instance=self.state.instance_id, origin=origin,
                                                      purpose="enrollment", request_id=eid,
                                                      credential_id=credential["id"])
            payload = {"credential": credential, "payload": signature_payload}
            result = {"payload": signature_payload}
        else:
            if not self.config.webauthn_available(origin):
                raise AuthError("webauthn_unavailable", "此站点来源不支持配置的 Passkey RP ID", 400)
            if "public_key" in data:
                raise invalid("Passkey 必须执行标准登记流程")
            challenge, handle = secrets.token_bytes(32), secrets.token_bytes(32)
            payload = {"challenge": b64(challenge), "user_handle": b64(handle), "rp_id": self.config.rp_id}
            result = {"publicKey": crypto.registration_options(self.config.rp_id, challenge, handle)}
        self.state.create_enrollment(enrollment_id=eid, token=token, kind=kind, name=label,
                                     origin=origin, client=client, payload=payload)
        return dict(result, id=eid, token=token, expires_in=ENROLLMENT_TTL)

    def enrollment_prove(self, eid: str, data: dict) -> dict:
        try:
            eid = identifier(eid)
            token = b64(unb64(data.get("token"), minimum=32, maximum=32))
        except AuthError:
            raise denied() from None
        row = self.state.claim_enrollment(eid, token)
        origin, client, _ = self.request_context()
        count, multi = 0, False
        try:
            if row["origin"] != origin or row["client"] != client:
                raise denied()
            if row["kind"] == "p256":
                credential = row["payload"]["credential"]
                crypto.verify_p256(credential["public_key"], row["payload"]["payload"], data.get("signature"))
            else:
                credential, count, multi = crypto.verify_registration(data.get("response"),
                    challenge=row["payload"]["challenge"], origin=origin, rp_id=row["payload"]["rp_id"],
                    user_handle=row["payload"]["user_handle"], credential_name=row["name"], now=row["created_at"])
                # Registration (especially fmt:none) is not private-key PoP.
                # Mint a separate assertion challenge bound to this candidate's
                # token/origin/client and the one newly registered raw ID.
                challenge = secrets.token_bytes(32)
                options = crypto.authentication_options(row["payload"]["rp_id"], challenge,
                                                        credential_id=credential["credential_id"])
                registered = self.state.finish_registration(eid, credential, challenge=b64(challenge),
                                                             sign_count=count, multi_device=multi)
                remaining = registered["payload"]["assertion"]["expires_at"] - self.state.now()
                options["timeout"] = min(options["timeout"], max(0, remaining) * 1000)
                return {"status": "registered", "publicKey": options}
            # P-256 retains its existing one-proof flow. Untrusted candidates
            # never allocate permanent authenticator counter rows.
            row = self.state.finish_proof(eid, credential, sign_count=count, multi_device=multi)
        except AuthError as exc:
            if exc.status >= 500:
                raise
            self.state.fail_proof(eid)
            raise denied() from None
        return dict(self.enrollment_view(row), ok=True)

    def enrollment_assert(self, eid: str, data: dict) -> dict:
        try:
            eid = identifier(eid)
            token = b64(unb64(data.get("token"), minimum=32, maximum=32))
        except AuthError:
            raise denied() from None
        # Wrong tokens and already claimed phases never invalidate an in-flight
        # valid proof. Only the single consumer may fail/finish this candidate.
        row = self.state.claim_enrollment_assertion(eid, token)
        origin, client, _ = self.request_context()
        try:
            if row["origin"] != origin or row["client"] != client:
                raise denied()
            state = row["payload"]["authenticator"]
            count, multi = crypto.verify_assertion(data.get("response"), row["credential"],
                challenge=row["payload"]["assertion"]["challenge"], origin=origin,
                rp_id=row["payload"]["rp_id"], sign_count=state["sign_count"],
                multi_device=state["multi_device"], require_user_handle=False)
            row = self.state.finish_proof(eid, row["credential"], sign_count=count, multi_device=multi)
        except AuthError as exc:
            if exc.status >= 500:
                raise
            self.state.fail_proof(eid)
            raise denied() from None
        return dict(self.enrollment_view(row), ok=True)

    def enrollment_status(self, eid: str, data: dict) -> dict:
        try:
            eid = identifier(eid)
            token = b64(unb64(data.get("token"), minimum=32, maximum=32))
        except AuthError:
            raise denied() from None
        row = self.state.enrollment(eid, token)
        origin, client, _ = self.request_context()
        if row["origin"] != origin or row["client"] != client:
            raise denied()
        return self.enrollment_view(row)

    def enrollment_view(self, row: dict) -> dict:
        result = {"status": row["status"]}
        if row["credential"] is None or row["status"] not in ("proved", "approved"):
            return result
        credential = row["credential"]
        fp = fingerprint(credential)
        package = {"version": 1, "enrollment_id": row["id"], "credential": credential,
                   "fingerprint": fp, "expires_at": row["expires_at"]}
        # Only server-configured origin + non-secret ID/fingerprint in the QR.
        pairing_url = row["origin"] + "/#" + urlencode({"enroll": row["id"], "fingerprint": fp})
        import qrcode
        from qrcode.image.svg import SvgPathImage
        image = qrcode.make(pairing_url, image_factory=SvgPathImage, box_size=4, border=4)
        output = BytesIO()
        image.save(output)
        svg = output.getvalue().decode("utf-8")
        # XML declaration is unnecessary when inserted as a fragment.
        start = svg.find("<svg")
        result.update(package=package, fingerprint=fp, pairing_url=pairing_url, qr_svg=svg[start:] if start >= 0 else svg)
        return result

    def approve(self, data: dict) -> dict:
        eid = identifier(data.get("enrollment_id"))
        label = name(data["name"]) if "name" in data else None
        with self.trusted():
            # Revalidate while holding the same lock used for the trust mutation.
            self.recent()
            with self.state.approval(eid) as (conn, row):
                snapshot = self.keys.mutate_locked(data.get("expected_revision"),
                    lambda entries: KeyStore.add(entries, row["credential"], label), allow_missing=self.local)
                self.state.sync_trust(snapshot, conn=conn)
                if row["credential"]["type"] == "webauthn":
                    verified_state = row["payload"]["authenticator"]
                    self.state.update_counter(row["credential"], verified_state["sign_count"],
                                              verified_state["multi_device"], conn=conn)
        return {"ok": True, "revision": snapshot.revision, "credentials": snapshot.public()}

    def rename_or_remove(self, cid: str, data: dict, *, remove: bool) -> dict:
        identifier(cid)
        label = None if remove else name(data.get("name"))

        def change(entries):
            if remove:
                KeyStore.remove(entries, cid)
            else:
                record = next((c for c in entries if c["id"] == cid), None)
                if record is None:
                    raise AuthError("not_found", "凭据不存在", 404)
                record["name"] = label

        with self.trusted():
            self.recent()
            snapshot = self.keys.mutate_locked(data.get("expected_revision"), change, allow_missing=self.local)
            self.state.sync_trust(snapshot)
            self.state.audit("credential_removed" if remove else "credential_renamed", credential_id=cid)
        return {"ok": True, "revision": snapshot.revision, "credentials": snapshot.public()}
