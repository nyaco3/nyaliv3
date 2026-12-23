"""Independent SQLite/WAL state. No ORM imports and no production chat DB access.

Each mutation uses a short BEGIN IMMEDIATE transaction. Challenges, candidate
proofs and approvals have one atomic consumer, including across worker processes.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import secrets
import sqlite3
import time
from typing import Callable

from .credentials import Snapshot, fingerprint, trust_ref
from .errors import AuthError, auth_event, denied, unavailable
from .util import canonical, digest, opaque

ABSOLUTE_TTL = 30 * 86400
IDLE_TTL = 7 * 86400
RECENT_TTL = 300
CHALLENGE_TTL = 120
ENROLLMENT_TTL = 600
MAX_ACTIVE_SESSIONS = 2048
MAX_SESSION_RECORDS = 8192
MAX_CHALLENGES = 2000
MAX_CHALLENGE_RECORDS = 4000
MAX_ENROLLMENTS = 200
MAX_ENROLLMENT_RECORDS = 2000

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS trust_observations (
 credential_id TEXT PRIMARY KEY, trust_ref TEXT NOT NULL, fingerprint TEXT NOT NULL,
 epoch TEXT NOT NULL, active INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
 id TEXT PRIMARY KEY, token_hash TEXT UNIQUE NOT NULL, credential_id TEXT NOT NULL,
 trust_ref TEXT NOT NULL, epoch TEXT NOT NULL, client TEXT NOT NULL,
 created_at INTEGER NOT NULL, last_active_at INTEGER NOT NULL,
 expires_at INTEGER NOT NULL, reauth_at INTEGER NOT NULL,
 revoked_at INTEGER, revoke_reason TEXT
);
CREATE INDEX IF NOT EXISTS sessions_credential ON sessions(credential_id);
CREATE INDEX IF NOT EXISTS sessions_expiry ON sessions(expires_at);
CREATE TABLE IF NOT EXISTS challenges (
 id TEXT PRIMARY KEY, kind TEXT NOT NULL, purpose TEXT NOT NULL,
 origin TEXT NOT NULL, client TEXT NOT NULL, binding TEXT NOT NULL,
 credential_id TEXT, session_id TEXT, payload TEXT NOT NULL,
 expires_at INTEGER NOT NULL, used INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS challenges_expiry ON challenges(expires_at);
CREATE TABLE IF NOT EXISTS enrollments (
 id TEXT PRIMARY KEY, token_hash TEXT NOT NULL, kind TEXT NOT NULL,
 name TEXT NOT NULL, origin TEXT NOT NULL, client TEXT NOT NULL,
 payload TEXT NOT NULL, credential TEXT, status TEXT NOT NULL DEFAULT 'pending',
 proof_used INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL,
 expires_at INTEGER NOT NULL, approved_at INTEGER
);
CREATE INDEX IF NOT EXISTS enrollments_expiry ON enrollments(expires_at);
CREATE TABLE IF NOT EXISTS authenticator_state (
 fingerprint TEXT PRIMARY KEY, sign_count INTEGER NOT NULL, multi_device INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS rate_limits (
 scope TEXT NOT NULL, subject TEXT NOT NULL, window INTEGER NOT NULL,
 count INTEGER NOT NULL, PRIMARY KEY(scope, subject, window)
);
CREATE TABLE IF NOT EXISTS audit (
 id INTEGER PRIMARY KEY AUTOINCREMENT, created_at INTEGER NOT NULL,
 event TEXT NOT NULL, credential_id TEXT, session_id TEXT, detail TEXT NOT NULL
);
"""


class StateStore:
    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time,
                 require_existing: bool = False):
        started = time.monotonic_ns()
        self.path = Path(path)
        self.clock = clock
        if require_existing and not self.path.is_file():
            auth_event('auth.state.init.failed', level='ERROR', reason='missing')
            raise AuthError("state_not_found", "找不到登记状态库，请指定生成该候选的 --state", 400)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.connection() as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.executescript(SCHEMA)
                conn.execute("INSERT OR IGNORE INTO meta(key,value) VALUES('instance_id',?)", (opaque(),))
                conn.execute("INSERT OR IGNORE INTO meta(key,value) VALUES('schema_version','1')")
                version = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
                if version != "1":
                    raise unavailable()
        except AuthError as exc:
            auth_event('auth.state.init.failed', level='ERROR', exc=exc)
            raise
        except (OSError, sqlite3.Error) as exc:
            auth_event('auth.state.init.failed', level='ERROR', exc=exc)
            raise unavailable() from None
        auth_event('auth.state.initialized', elapsed_ms=(time.monotonic_ns() - started) // 1_000_000)

    def now(self) -> int:
        return int(self.clock())

    @contextmanager
    def connection(self):
        conn = None
        try:
            conn = sqlite3.connect(str(self.path), timeout=5, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA foreign_keys=ON")
            yield conn
        except sqlite3.Error as exc:
            auth_event('auth.state.failed', level='ERROR', exc=exc)
            raise unavailable() from None
        finally:
            if conn is not None:
                conn.close()

    @contextmanager
    def transaction(self):
        with self.connection() as conn:
            started = time.monotonic_ns()
            conn.execute("BEGIN IMMEDIATE")
            wait_ms = (time.monotonic_ns() - started) // 1_000_000
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                # A failed COMMIT can already have ended the transaction. Never
                # mask the original failure with a second ROLLBACK exception.
                if conn.in_transaction:
                    conn.rollback()
                raise
        elapsed_ms = (time.monotonic_ns() - started) // 1_000_000
        if wait_ms >= 250 or elapsed_ms >= 1000:
            auth_event('auth.transaction.slow', level='WARNING', wait_ms=wait_ms, elapsed_ms=elapsed_ms)

    @property
    def instance_id(self) -> str:
        with self.connection() as conn:
            return conn.execute("SELECT value FROM meta WHERE key='instance_id'").fetchone()[0]

    def cleanup(self, conn) -> None:
        """Bounded work per operation; never unbounded bulk deletion on a request."""
        now = self.now()
        conn.execute("DELETE FROM challenges WHERE id IN (SELECT id FROM challenges WHERE expires_at<? LIMIT 200)", (now,))
        conn.execute("DELETE FROM enrollments WHERE id IN (SELECT id FROM enrollments WHERE expires_at<? LIMIT 100)", (now - 86400,))
        conn.execute("DELETE FROM sessions WHERE id IN (SELECT id FROM sessions WHERE expires_at<? LIMIT 100)", (now - 86400,))
        conn.execute("DELETE FROM rate_limits WHERE rowid IN (SELECT rowid FROM rate_limits WHERE window<? LIMIT 200)", (now // 60 - 2,))
        conn.execute("DELETE FROM audit WHERE id IN (SELECT id FROM audit WHERE id <= (SELECT COALESCE(MAX(id),0)-10000 FROM audit) LIMIT 512)")

    def audit(self, event: str, *, credential_id: str | None = None,
              session_id: str | None = None, detail: dict | None = None, conn=None) -> None:
        # 同一写入只在这里报一次审计故障；独立事务还覆盖清理和 COMMIT 失败。
        try:
            if conn is None:
                with self.transaction() as tx:
                    self._write_audit(tx, event, credential_id, session_id, detail)
                    self.cleanup(tx)
            else:
                self._write_audit(conn, event, credential_id, session_id, detail)
        except Exception as exc:
            auth_event('auth.audit.failed', level='ERROR', exc=exc)
            raise

    def _write_audit(self, conn, event, credential_id, session_id, detail):
        value = canonical(detail or {}).decode("utf-8")
        if len(value) > 2048:
            value = '{}'
        conn.execute("INSERT INTO audit(created_at,event,credential_id,session_id,detail) VALUES(?,?,?,?,?)",
                     (self.now(), event[:80], credential_id, session_id, value))

    def limit(self, scope: str, subject: str, *, per_minute: int, global_limit: int = 1000) -> None:
        exceeded = False
        with self.transaction() as conn:
            window = self.now() // 60
            for key, maximum in (("global", global_limit), (digest(subject), per_minute)):
                conn.execute("INSERT INTO rate_limits(scope,subject,window,count) VALUES(?,?,?,1) "
                             "ON CONFLICT(scope,subject,window) DO UPDATE SET count=count+1", (scope, key, window))
                count = conn.execute("SELECT count FROM rate_limits WHERE scope=? AND subject=? AND window=?",
                                     (scope, key, window)).fetchone()[0]
                if count > maximum:
                    exceeded = True
                    # Once globally limited, do not allocate a row per fresh IP.
                    # Distributed public callers cannot grow this table without bound.
                    break
            self.cleanup(conn)
        if exceeded:
            raise AuthError("limited", "认证请求过于频繁，请稍后重试", 429)

    def sync_trust(self, snapshot: Snapshot, *, conn=None) -> None:
        """Caller holds KeyStore.lock, so workers cannot synchronize stale snapshots."""
        if conn is None:
            # The caller has already reread and validated the actual JSON file.
            # An unchanged digest avoids a WAL writer transaction per NDJSON item;
            # this is not a cached whitelist and never bypasses file validation.
            with self.connection() as reader:
                observed = reader.execute("SELECT value FROM meta WHERE key='trust_revision'").fetchone()
                if observed is not None and observed[0] == snapshot.revision:
                    return
            with self.transaction() as tx:
                self.sync_trust(snapshot, conn=tx)
            return
        observed = conn.execute("SELECT value FROM meta WHERE key='trust_revision'").fetchone()
        if observed is not None and observed[0] == snapshot.revision:
            return
        current = {c["id"]: c for c in snapshot.credentials}
        previous = {r["credential_id"]: dict(r) for r in conn.execute("SELECT * FROM trust_observations")}
        now = self.now()
        for cid, row in previous.items():
            credential = current.get(cid)
            if row["active"] and (credential is None or trust_ref(credential) != row["trust_ref"]):
                conn.execute("UPDATE sessions SET revoked_at=?,revoke_reason='credential_changed' "
                             "WHERE credential_id=? AND revoked_at IS NULL", (now, cid))
                conn.execute("UPDATE trust_observations SET active=0 WHERE credential_id=?", (cid,))
                self.audit("credential_invalidated", credential_id=cid, conn=conn)
        for cid, credential in current.items():
            old = previous.get(cid)
            ref = trust_ref(credential)
            if old is None or not old["active"] or old["trust_ref"] != ref:
                conn.execute("INSERT INTO trust_observations(credential_id,trust_ref,fingerprint,epoch,active) VALUES(?,?,?,?,1) "
                             "ON CONFLICT(credential_id) DO UPDATE SET trust_ref=excluded.trust_ref, "
                             "fingerprint=excluded.fingerprint,epoch=excluded.epoch,active=1",
                             (cid, ref, fingerprint(credential), opaque(16)))
        # Inactive observations need not grow forever. Session revocation is durable.
        conn.execute("DELETE FROM trust_observations WHERE credential_id IN "
                     "(SELECT credential_id FROM trust_observations WHERE active=0 LIMIT 256)")
        conn.execute("DELETE FROM authenticator_state WHERE fingerprint IN "
                     "(SELECT fingerprint FROM authenticator_state WHERE fingerprint NOT IN "
                     "(SELECT fingerprint FROM trust_observations WHERE active=1) LIMIT 256)")
        conn.execute("INSERT INTO meta(key,value) VALUES('trust_revision',?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (snapshot.revision,))
        self.cleanup(conn)

    def create_session(self, credential: dict, client: str) -> tuple[dict, str]:
        now, token, sid = self.now(), opaque(), opaque(18)
        with self.transaction() as conn:
            self.cleanup(conn)
            observation = conn.execute("SELECT * FROM trust_observations WHERE credential_id=? AND active=1", (credential["id"],)).fetchone()
            if observation is None or observation["trust_ref"] != trust_ref(credential):
                raise denied()
            count = conn.execute("SELECT count(*) FROM sessions WHERE revoked_at IS NULL AND expires_at>? AND last_active_at>?",
                                 (now, now - IDLE_TTL)).fetchone()[0]
            if count >= MAX_ACTIVE_SESSIONS:
                raise AuthError("limited", "活跃会话达到容量限制，请撤销不再使用的会话", 429)
            total = conn.execute("SELECT count(*) FROM sessions").fetchone()[0]
            if total >= MAX_SESSION_RECORDS:
                # Revoked sessions must not accumulate for the whole 30-day TTL
                # under repeated login/logout. Missing old tokens remain denied.
                conn.execute("DELETE FROM sessions WHERE id IN (SELECT id FROM sessions "
                             "WHERE revoked_at IS NOT NULL OR expires_at<=? OR last_active_at<=? "
                             "ORDER BY created_at LIMIT 200)", (now, now - IDLE_TTL))
                if conn.execute("SELECT count(*) FROM sessions").fetchone()[0] >= MAX_SESSION_RECORDS:
                    raise AuthError("limited", "会话状态存储已达容量限制", 429)
            conn.execute("INSERT INTO sessions(id,token_hash,credential_id,trust_ref,epoch,client,created_at,last_active_at,expires_at,reauth_at) "
                         "VALUES(?,?,?,?,?,?,?,?,?,?)", (sid, digest(token), credential["id"], observation["trust_ref"],
                         observation["epoch"], client, now, now, now + ABSOLUTE_TTL, now))
            self.audit("login", credential_id=credential["id"], session_id=sid, conn=conn)
            row = dict(conn.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone())
        auth_event('auth.session.created')
        return row, token

    def validate_session(self, token: str, client: str) -> dict:
        # Read-only validation is used on every stream emission; no idle extension.
        with self.connection() as conn:
            row = conn.execute("SELECT s.*, t.active AS trust_active, t.epoch AS current_epoch, t.trust_ref AS current_ref "
                               "FROM sessions s LEFT JOIN trust_observations t ON t.credential_id=s.credential_id "
                               "WHERE s.token_hash=?", (digest(token),)).fetchone()
        if row is None or row["client"] != client:
            raise AuthError("auth_required", "请先登录", 401)
        if row["revoked_at"] is not None or not row["trust_active"] or row["epoch"] != row["current_epoch"] or row["trust_ref"] != row["current_ref"]:
            raise AuthError("session_revoked", "登录会话已撤销", 401)
        now = self.now()
        if now >= row["expires_at"] or now - row["last_active_at"] >= IDLE_TTL:
            self.revoke(row["id"], reason="expired")
            raise AuthError("session_expired", "登录会话已过期", 401)
        return dict(row)

    def revoke(self, session_id: str, *, reason: str = "manual") -> None:
        with self.transaction() as conn:
            cursor = conn.execute("UPDATE sessions SET revoked_at=?,revoke_reason=? WHERE id=? AND revoked_at IS NULL",
                                  (self.now(), reason, session_id))
            changed = bool(cursor.rowcount)
            if changed:
                self.audit("session_revoked", session_id=session_id, detail={"reason": reason}, conn=conn)
        if changed:
            category = reason if reason in ('manual', 'expired', 'logout', 'credential_changed') else 'other'
            auth_event('auth.session.revoked', reason=category)

    def activity(self, session_id: str) -> None:
        now = self.now()
        with self.transaction() as conn:
            conn.execute("UPDATE sessions SET last_active_at=? WHERE id=? AND revoked_at IS NULL "
                         "AND last_active_at<=? AND last_active_at>? AND expires_at>?",
                         (now, session_id, now - 30, now - IDLE_TTL, now))

    def reauthenticate(self, session_id: str, credential_id: str) -> None:
        now = self.now()
        with self.transaction() as conn:
            cursor = conn.execute("UPDATE sessions SET reauth_at=? WHERE id=? AND credential_id=? "
                                  "AND revoked_at IS NULL AND expires_at>? AND last_active_at>?",
                                  (now, session_id, credential_id, now, now - IDLE_TTL))
            if cursor.rowcount != 1:
                raise denied()
            self.audit("reauth", credential_id=credential_id, session_id=session_id, conn=conn)
        auth_event('auth.session.reauthenticated')

    def sessions(self) -> list[dict]:
        now = self.now()
        with self.connection() as conn:
            return [dict(r) for r in conn.execute("SELECT id,credential_id,created_at,last_active_at,expires_at FROM sessions "
                    "WHERE revoked_at IS NULL AND expires_at>? AND last_active_at>? ORDER BY created_at DESC LIMIT 2048", (now, now - IDLE_TTL))]

    def create_challenge(self, *, kind: str, purpose: str, origin: str, client: str,
                         binding: str, credential_id: str | None, session_id: str | None,
                         payload: dict, challenge_id: str | None = None) -> str:
        cid = challenge_id or opaque(24)
        with self.transaction() as conn:
            self.cleanup(conn)
            count = conn.execute("SELECT count(*) FROM challenges WHERE expires_at>? AND used=0", (self.now(),)).fetchone()[0]
            if count >= MAX_CHALLENGES:
                raise AuthError("limited", "待验证挑战已达容量限制", 429)
            if conn.execute("SELECT count(*) FROM challenges").fetchone()[0] >= MAX_CHALLENGE_RECORDS:
                conn.execute("DELETE FROM challenges WHERE id IN (SELECT id FROM challenges "
                             "WHERE used=1 OR expires_at<=? ORDER BY expires_at LIMIT 200)", (self.now(),))
                if conn.execute("SELECT count(*) FROM challenges").fetchone()[0] >= MAX_CHALLENGE_RECORDS:
                    raise AuthError("limited", "挑战状态存储已达容量限制", 429)
            conn.execute("INSERT INTO challenges(id,kind,purpose,origin,client,binding,credential_id,session_id,payload,expires_at) "
                         "VALUES(?,?,?,?,?,?,?,?,?,?)", (cid, kind, purpose, origin, client, binding, credential_id,
                         session_id, canonical(payload).decode(), self.now() + CHALLENGE_TTL))
        return cid

    def claim_challenge(self, challenge_id: str) -> dict:
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM challenges WHERE id=?", (challenge_id,)).fetchone()
            if row is None or row["used"] or row["expires_at"] <= self.now():
                raise denied()
            conn.execute("UPDATE challenges SET used=1 WHERE id=? AND used=0", (challenge_id,))
            result = dict(row)
            result["payload"] = json.loads(result["payload"])
            return result

    def create_enrollment(self, *, enrollment_id: str, token: str, kind: str, name: str,
                          origin: str, client: str, payload: dict) -> None:
        with self.transaction() as conn:
            self.cleanup(conn)
            count = conn.execute("SELECT count(*) FROM enrollments WHERE expires_at>? "
                                 "AND status IN ('pending','registered','proved')", (self.now(),)).fetchone()[0]
            if count >= MAX_ENROLLMENTS:
                raise AuthError("limited", "候选登记已达容量限制", 429)
            total = conn.execute("SELECT count(*) FROM enrollments").fetchone()[0]
            if total >= MAX_ENROLLMENT_RECORDS:
                # Failed proofs cannot turn one-day status retention into an
                # unbounded anonymous write sink. Evict only dead candidates.
                conn.execute("DELETE FROM enrollments WHERE id IN (SELECT id FROM enrollments "
                             "WHERE status='expired' OR expires_at<=? ORDER BY created_at LIMIT 200)", (self.now(),))
                if conn.execute("SELECT count(*) FROM enrollments").fetchone()[0] >= MAX_ENROLLMENT_RECORDS:
                    raise AuthError("limited", "候选状态存储已达容量限制", 429)
            conn.execute("INSERT INTO enrollments(id,token_hash,kind,name,origin,client,payload,created_at,expires_at) "
                         "VALUES(?,?,?,?,?,?,?,?,?)", (enrollment_id, digest(token), kind, name, origin, client,
                         canonical(payload).decode(), self.now(), self.now() + ENROLLMENT_TTL))

    @staticmethod
    def decode_enrollment(row) -> dict:
        result = dict(row)
        result["payload"] = json.loads(result["payload"])
        result["credential"] = json.loads(result["credential"]) if result["credential"] else None
        return result

    def enrollment(self, enrollment_id: str, token: str | None = None, *, conn=None) -> dict:
        if conn is None:
            with self.connection() as tx:
                return self.enrollment(enrollment_id, token, conn=tx)
        row = conn.execute("SELECT * FROM enrollments WHERE id=?", (enrollment_id,)).fetchone()
        if row is None or (token is not None and not secrets.compare_digest(row["token_hash"], digest(token))):
            raise denied()
        result = self.decode_enrollment(row)
        assertion_expired = (result["status"] == "registered"
                             and result["payload"].get("assertion", {}).get("expires_at", 0) <= self.now())
        # Fail closed for unapproved WebAuthn candidates created before the
        # two-stage PoP flow. Existing approved credentials remain unchanged.
        legacy_proof = (result["kind"] == "webauthn" and result["status"] == "proved"
                        and result["proof_used"] != 2)
        if result["status"] != "approved" and (result["expires_at"] <= self.now()
                                                  or assertion_expired or legacy_proof):
            result["status"] = "expired"
        return result

    def claim_enrollment(self, enrollment_id: str, token: str) -> dict:
        with self.transaction() as conn:
            row = self.enrollment(enrollment_id, token, conn=conn)
            if row["status"] != "pending" or row["proof_used"]:
                raise denied()
            conn.execute("UPDATE enrollments SET proof_used=1 WHERE id=? AND proof_used=0", (enrollment_id,))
            return row

    def finish_registration(self, enrollment_id: str, credential: dict, *, challenge: str,
                            sign_count: int, multi_device: bool) -> dict:
        with self.transaction() as conn:
            row = self.enrollment(enrollment_id, conn=conn)
            if (row["status"] != "pending" or row["proof_used"] != 1
                    or row["kind"] != "webauthn" or credential["type"] != "webauthn"):
                raise denied()
            payload = row["payload"]
            payload["authenticator"] = {"sign_count": sign_count, "multi_device": multi_device}
            payload["assertion"] = {"challenge": challenge,
                                    "expires_at": min(row["expires_at"], self.now() + CHALLENGE_TTL)}
            conn.execute("UPDATE enrollments SET credential=?,payload=?,status='registered' WHERE id=?",
                         (canonical(credential).decode(), canonical(payload).decode(), enrollment_id))
            self.audit("enrollment_registered", credential_id=credential["id"], conn=conn)
            return self.enrollment(enrollment_id, conn=conn)

    def claim_enrollment_assertion(self, enrollment_id: str, token: str) -> dict:
        with self.transaction() as conn:
            row = self.enrollment(enrollment_id, token, conn=conn)
            if (row["kind"] != "webauthn" or row["status"] != "registered"
                    or row["proof_used"] != 1 or row["credential"] is None):
                raise denied()
            # proof_used is monotonic: 0=fresh, 1=registration consumed,
            # 2=assertion consumed. Commit before any signature verification;
            # even a forged assertion or a crashed verifier cannot be retried.
            conn.execute("UPDATE enrollments SET proof_used=2 WHERE id=? AND status='registered' AND proof_used=1",
                         (enrollment_id,))
            return row

    def finish_proof(self, enrollment_id: str, credential: dict, *, sign_count: int = 0,
                     multi_device: bool = False) -> dict:
        with self.transaction() as conn:
            row = self.enrollment(enrollment_id, conn=conn)
            if credential["type"] != row["kind"]:
                raise denied()
            if row["kind"] == "webauthn":
                if (row["status"] != "registered" or row["proof_used"] != 2
                        or credential != row["credential"]):
                    raise denied()
            elif row["status"] != "pending" or row["proof_used"] != 1:
                raise denied()
            payload = row["payload"]
            if credential["type"] == "webauthn":
                payload["authenticator"] = {"sign_count": sign_count, "multi_device": multi_device}
            conn.execute("UPDATE enrollments SET credential=?,payload=?,status='proved' WHERE id=?",
                         (canonical(credential).decode(), canonical(payload).decode(), enrollment_id))
            self.audit("enrollment_proved", credential_id=credential["id"], conn=conn)
            return self.enrollment(enrollment_id, conn=conn)

    def fail_proof(self, enrollment_id: str) -> None:
        with self.transaction() as conn:
            conn.execute("UPDATE enrollments SET status='expired' WHERE id=? AND status IN ('pending','registered')",
                         (enrollment_id,))
            self.audit("enrollment_proof_failed", conn=conn)

    @contextmanager
    def approval(self, enrollment_id: str):
        with self.transaction() as conn:
            row = self.enrollment(enrollment_id, conn=conn)
            if row["status"] != "proved" or row["credential"] is None:
                raise AuthError("enrollment_unavailable", "候选未证明、已过期或已被批准", 409)
            yield conn, row
            conn.execute("UPDATE enrollments SET status='approved',approved_at=? WHERE id=? AND status='proved'",
                         (self.now(), enrollment_id))
            self.audit("credential_approved", credential_id=row["credential"]["id"], conn=conn)

    def counter(self, credential: dict) -> tuple[int, bool | None]:
        with self.connection() as conn:
            row = conn.execute("SELECT sign_count,multi_device FROM authenticator_state WHERE fingerprint=?", (fingerprint(credential),)).fetchone()
            # Hand-preloaded v1 public records have no registration BE state.
            # Learn it only from the first verified assertion, not a default False.
            return (int(row[0]), bool(row[1])) if row else (0, None)

    def update_counter(self, credential: dict, count: int, multi_device: bool, *, conn=None) -> None:
        if conn is None:
            with self.transaction() as tx:
                self.update_counter(credential, count, multi_device, conn=tx)
            return
        conn.execute("INSERT INTO authenticator_state(fingerprint,sign_count,multi_device) VALUES(?,?,?) "
                     "ON CONFLICT(fingerprint) DO UPDATE SET sign_count=MAX(sign_count,excluded.sign_count), "
                     "multi_device=MAX(multi_device,excluded.multi_device)", (fingerprint(credential), count, int(multi_device)))
