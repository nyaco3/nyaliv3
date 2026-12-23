"""The sole trust root: a bounded JSON file with cross-process atomic updates.

The SQLite database only observes grant generations and revokes sessions; it never
adds a credential to this whitelist. Every protected request reloads this file.
"""
from __future__ import annotations

import copy
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import Callable

from cryptography.hazmat.primitives.asymmetric import ec
from filelock import FileLock, Timeout

from .config import dns_name
from .errors import AuthError, auth_event, invalid, unavailable
from .util import b64, canonical, digest, identifier, name, opaque, strict_json, timestamp, unb64

MAX_FILE = 1024 * 1024
MAX_CREDENTIALS = 256


def normalize_jwk(value: object) -> dict:
    if not isinstance(value, dict) or set(value) != {"kty", "crv", "x", "y"}:
        raise invalid("仅接受不含私钥字段的 P-256 公钥 JWK")
    if value["kty"] != "EC" or value["crv"] != "P-256":
        raise invalid("仅支持 P-256 公钥")
    x, y = unb64(value["x"], minimum=32, maximum=32), unb64(value["y"], minimum=32, maximum=32)
    try:
        ec.EllipticCurvePublicNumbers(int.from_bytes(x, "big"), int.from_bytes(y, "big"), ec.SECP256R1()).public_key()
    except ValueError:
        raise invalid("P-256 公钥点无效") from None
    # This order is the v1 browser/PKCS#8 stable-ID contract. Never change it.
    return {"crv": "P-256", "kty": "EC", "x": b64(x), "y": b64(y)}


def p256_id(jwk: dict) -> str:
    ordered = normalize_jwk(jwk)
    encoded = json.dumps(ordered, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return "p256-" + b64(hashlib.sha256(encoded).digest())


def validate_cose(raw: bytes) -> None:
    # Use the same mature decoder and key conversion as the WebAuthn verifier.
    from webauthn.helpers.decode_credential_public_key import decode_credential_public_key
    from webauthn.helpers.decoded_public_key_to_cryptography import decoded_public_key_to_cryptography
    try:
        from io import BytesIO
        import cbor2
        stream = BytesIO(raw)
        fields = cbor2.CBORDecoder(stream).decode()
        if not isinstance(fields, dict) or stream.read(1):
            raise ValueError("invalid COSE map")
        allowed = {1: {1, 2, 3, -1, -2}, 2: {1, 2, 3, -1, -2, -3}, 3: {1, 2, 3, -1, -2}}
        if type(fields.get(1)) is not int or fields[1] not in allowed or set(fields) - allowed[fields[1]]:
            raise ValueError("private or unsupported COSE parameters")
        expected_algorithm = {1: -8, 2: -7, 3: -257}[fields[1]]
        if type(fields.get(3)) is not int or fields[3] != expected_algorithm:
            raise ValueError("algorithm/key type mismatch")
        if fields[1] in (1, 2) and (type(fields.get(-1)) is not int
                                          or fields[-1] != {1: 6, 2: 1}[fields[1]]):
            raise ValueError("unsupported curve")
        if 2 in fields and (not isinstance(fields[2], bytes) or len(fields[2]) > 64):
            raise ValueError("invalid COSE key id")
        decoded = decode_credential_public_key(raw)
        public_key = decoded_public_key_to_cryptography(decoded)
        if fields[1] == 3:
            exponent = public_key.public_numbers().e
            if not 2048 <= public_key.key_size <= 8192 or not 3 <= exponent < 2 ** 32 or exponent % 2 == 0:
                raise ValueError("unsupported RSA parameters")
    except Exception:
        raise invalid("WebAuthn COSE 公钥无效或算法不支持") from None


def normalize_credential(value: object) -> dict:
    if not isinstance(value, dict):
        raise invalid()
    kind = value.get("type")
    common = {"id", "name", "type", "public_key", "created_at", "grant_id"}
    fields = common if kind == "p256" else common | {"credential_id", "rp_id", "user_handle"}
    if kind not in ("p256", "webauthn") or set(value) - fields:
        raise invalid("凭据字段无效，禁止保存私钥或未知字段")
    result = {"id": identifier(value.get("id")), "name": name(value.get("name")),
              "type": kind, "created_at": timestamp(value.get("created_at"))}
    if "grant_id" in value:
        result["grant_id"] = b64(unb64(value["grant_id"], minimum=16, maximum=32))
    if kind == "p256":
        result["public_key"] = normalize_jwk(value.get("public_key"))
        if result["id"] != p256_id(result["public_key"]):
            raise invalid("P-256 凭据 ID 与公钥不一致")
    else:
        credential_id = unb64(value.get("credential_id"), maximum=1024)
        public_key = unb64(value.get("public_key"), maximum=4096)
        validate_cose(public_key)
        rp_id = value.get("rp_id")
        if not dns_name(rp_id):
            raise invalid("WebAuthn RP ID 无效")
        result.update(credential_id=b64(credential_id), public_key=b64(public_key), rp_id=rp_id,
                      user_handle=b64(unb64(value.get("user_handle"), maximum=64)))
    return result


def identity(credential: dict) -> dict:
    result = {"id": credential["id"], "type": credential["type"], "public_key": credential["public_key"]}
    if credential["type"] == "webauthn":
        result.update({key: credential[key] for key in ("credential_id", "rp_id", "user_handle")})
    return result


def fingerprint(credential: dict) -> str:
    return "sha256:" + b64(hashlib.sha256(canonical(identity(credential))).digest())


def trust_ref(credential: dict) -> str:
    # New grants receive random epochs; delete/re-add never inherits sessions.
    # Hand-authored legacy entries still get an identity+creation-time epoch.
    return digest(canonical({"identity": identity(credential),
                             "grant": credential.get("grant_id", credential["created_at"])}))


@dataclass(frozen=True)
class Snapshot:
    revision: str
    credentials: tuple[dict, ...]

    def find(self, credential_id: str) -> dict | None:
        return next((c for c in self.credentials if c["id"] == credential_id), None)

    def public(self) -> list[dict]:
        return [dict(copy.deepcopy(c), fingerprint=fingerprint(c)) for c in self.credentials]


class KeyStore:
    def __init__(self, path: str | Path):
        self.path = Path(path).resolve()
        self.lock = FileLock(str(self.path) + ".lock", timeout=5)

    @contextmanager
    def locked(self):
        operation = 'mkdir'
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            operation = 'acquire'
            with self.lock:
                operation = 'locked_io'
                yield
                operation = 'release'
        except (OSError, Timeout) as exc:
            auth_event('auth.keys.lock.failed', level='ERROR', operation=operation,
                       reason='timeout' if isinstance(exc, Timeout) else 'io_error', exc=exc)
            raise unavailable() from None

    def _raw(self, allow_missing: bool) -> bytes | None:
        try:
            with self.path.open("rb") as stream:
                data = stream.read(MAX_FILE + 1)
            if len(data) > MAX_FILE:
                auth_event('auth.keys.read.failed', level='ERROR', reason='oversize')
                raise unavailable()
            return data
        except FileNotFoundError:
            if allow_missing:
                return None
            auth_event('auth.keys.read.failed', level='ERROR', reason='missing')
            raise unavailable() from None
        except OSError as exc:
            auth_event('auth.keys.read.failed', level='ERROR', reason='io_error', exc=exc)
            raise unavailable() from None

    def read_locked(self, *, allow_missing: bool = False) -> Snapshot:
        raw = self._raw(allow_missing)
        if raw is None:
            return Snapshot(digest(b""), ())
        try:
            root = strict_json(raw, maximum=MAX_FILE)
            if (not isinstance(root, dict) or set(root) != {"version", "credentials"}
                    or type(root["version"]) is not int or root["version"] != 1
                    or not isinstance(root["credentials"], list)
                    or len(root["credentials"]) > MAX_CREDENTIALS):
                raise invalid()
            credentials = tuple(normalize_credential(c) for c in root["credentials"])
            ids = [c["id"] for c in credentials]
            raw_ids = [c["credential_id"] for c in credentials if c["type"] == "webauthn"]
            if len(set(ids)) != len(ids) or len(set(raw_ids)) != len(raw_ids):
                raise invalid()
            return Snapshot(digest(raw), credentials)
        except (AuthError, KeyError, TypeError, ValueError, RecursionError) as exc:
            auth_event('auth.keys.read.failed', level='ERROR', reason='invalid_file', exc=exc)
            raise unavailable() from None

    def read(self, *, allow_missing: bool = False) -> Snapshot:
        with self.locked():
            return self.read_locked(allow_missing=allow_missing)

    def mutate_locked(self, expected_revision: str, change: Callable[[list[dict]], None],
                      *, allow_missing: bool = False) -> Snapshot:
        snapshot = self.read_locked(allow_missing=allow_missing)
        if not isinstance(expected_revision, str) or snapshot.revision != expected_revision:
            raise AuthError("revision_conflict", "凭据文件已变化，请刷新后重试", 409)
        entries = copy.deepcopy(list(snapshot.credentials))
        change(entries)
        if len(entries) > MAX_CREDENTIALS:
            raise AuthError("limited", "受信凭据已达容量限制", 429)
        entries = [normalize_credential(c) for c in entries]
        ids = [c["id"] for c in entries]
        raw_ids = [c["credential_id"] for c in entries if c["type"] == "webauthn"]
        if len(set(ids)) != len(ids) or len(set(raw_ids)) != len(raw_ids):
            raise AuthError("credential_exists", "该凭据已经受信", 409)
        encoded = json.dumps({"version": 1, "credentials": entries}, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
        if len(encoded) > MAX_FILE:
            raise AuthError("limited", "凭据文件超过大小限制", 429)
        # Catch external editors that do not take our advisory lock.
        current = self._raw(allow_missing)
        if digest(current if current is not None else b"") != snapshot.revision:
            raise AuthError("revision_conflict", "凭据文件已被外部修改，请重试", 409)
        tmp_path = None
        try:
            fd, tmp_path = tempfile.mkstemp(prefix=self.path.name + ".", suffix=".tmp", dir=self.path.parent)
            with os.fdopen(fd, "wb") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp_path, self.path)
            tmp_path = None
            if os.name == "posix":
                fd = os.open(self.path.parent, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        except OSError as exc:
            auth_event('auth.keys.write.failed', level='ERROR', exc=exc)
            raise unavailable() from None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError as exc:
                    auth_event('auth.keys.cleanup.failed', level='WARNING', exc=exc)
        return Snapshot(digest(encoded), tuple(entries))

    def mutate(self, expected_revision: str, change: Callable[[list[dict]], None],
               *, allow_missing: bool = False) -> Snapshot:
        with self.locked():
            return self.mutate_locked(expected_revision, change, allow_missing=allow_missing)

    @staticmethod
    def add(entries: list[dict], credential: dict, new_name: str | None = None) -> None:
        record = normalize_credential(credential)
        if any(c["id"] == record["id"] or (record["type"] == "webauthn"
               and c.get("credential_id") == record["credential_id"]) for c in entries):
            raise AuthError("credential_exists", "该凭据已经受信", 409)
        record["grant_id"] = opaque(16)
        if new_name is not None:
            record["name"] = name(new_name)
        entries.append(record)

    @staticmethod
    def remove(entries: list[dict], credential_id: str) -> None:
        if not any(c["id"] == credential_id for c in entries):
            raise AuthError("not_found", "凭据不存在", 404)
        if len(entries) <= 1:
            raise AuthError("last_credential", "不能删除最后一条受信凭据", 409)
        entries[:] = [c for c in entries if c["id"] != credential_id]
