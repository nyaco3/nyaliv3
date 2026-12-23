"""Trusted server-side public-key administration, never client private keys.

Examples (executed only when the operator invokes this module):
    python -m server.auth_keys --file PATH list
    python -m server.auth_keys --file PATH --state STATE add --package PACKAGE
    python -m server.auth_keys --file PATH add --public-key PUBLIC.pem --name laptop

Candidate packages must match a proved, unexpired enrollment in the originating
instance's state DB. Merely constructing a JSON package does not prove possession.
Plain P-256 public-key import is an explicit trusted file-access operation.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from .auth.credentials import KeyStore, fingerprint, normalize_credential, normalize_jwk, p256_id
from .auth.errors import AuthError, auth_event, invalid, log_rejection
from .auth.state import StateStore
from .auth.util import b64, canonical, identifier, name, strict_json


def read_public_file(path: str | Path) -> bytes:
    try:
        with Path(path).open("rb") as stream:
            raw = stream.read(65537)
    except OSError:
        raise invalid("无法读取公钥文件") from None
    private_pem = b"-----BEGIN " in raw and b"PRIVATE KEY-----" in raw
    if not raw or len(raw) > 65536 or private_pem:
        raise invalid("只允许大小受限的公钥文件；不要向服务器提供私钥")
    return raw


def import_p256(raw: bytes, label: str) -> dict:
    if not isinstance(raw, bytes) or not 1 <= len(raw) <= 65536 or b"PRIVATE KEY" in raw:
        raise invalid("仅允许大小受限的 P-256 公钥，禁止提供私钥")
    if raw.lstrip().startswith(b"{"):
        jwk = normalize_jwk(strict_json(raw))
    else:
        import re
        if not re.fullmatch(rb"-----BEGIN PUBLIC KEY-----[A-Za-z0-9+/=\r\n]+-----END PUBLIC KEY-----", raw.strip()):
            raise invalid("仅支持单个 P-256 公钥 JWK 或 SPKI PUBLIC KEY PEM")
        try:
            key = serialization.load_pem_public_key(raw)
        except (ValueError, TypeError):
            raise invalid("无法解析公钥 PEM") from None
        if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
            raise invalid("仅支持 P-256 公钥")
        numbers = key.public_numbers()
        jwk = normalize_jwk({"kty": "EC", "crv": "P-256", "x": b64(numbers.x.to_bytes(32, "big")),
                             "y": b64(numbers.y.to_bytes(32, "big"))})
    return normalize_credential({"id": p256_id(jwk), "name": name(label), "type": "p256",
                                 "public_key": jwk, "created_at": int(time.time())})


def approve_package(store: KeyStore, state: StateStore, package: object, *,
                    label: str | None = None, expected_revision: str | None = None):
    if (not isinstance(package, dict) or set(package) != {"version", "enrollment_id", "credential", "fingerprint", "expires_at"}
            or type(package.get("version")) is not int or package["version"] != 1):
        raise invalid("登记包格式无效")
    eid = identifier(package["enrollment_id"])
    credential = normalize_credential(package["credential"])
    with store.locked():
        before = store.read_locked(allow_missing=True)
        with state.approval(eid) as (conn, row):
            if (canonical(credential) != canonical(row["credential"])
                    or package["fingerprint"] != fingerprint(row["credential"])
                    or type(package["expires_at"]) is not int
                    or package["expires_at"] != row["expires_at"]):
                raise invalid("登记包与服务器已验证候选不一致")
            revision = before.revision if expected_revision is None else expected_revision
            after = store.mutate_locked(revision,
                lambda entries: KeyStore.add(entries, row["credential"], label), allow_missing=True)
            state.sync_trust(after, conn=conn)
            if credential["type"] == "webauthn":
                verified_state = row["payload"]["authenticator"]
                state.update_counter(credential, verified_state["sign_count"], verified_state["multi_device"], conn=conn)
            state.audit("cli_package_approved", credential_id=credential["id"], conn=conn)
    return after


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="nyaliv3 受信公钥管理（仅限服务器文件权限操作者）")
    result.add_argument("--file", default=".nyaliv3/authorized_keys.json", help="唯一受信公钥 JSON 文件")
    result.add_argument("--state", help="候选所在认证状态库；默认与 --file 同目录下 auth.sqlite3")
    commands = result.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="检查并列出公钥及 revision")
    add = commands.add_parser("add", help="授信已证明候选包或显式导入 P-256 公钥")
    source = add.add_mutually_exclusive_group(required=True)
    source.add_argument("--package", help="本实例已验证、未过期的候选 JSON 包")
    source.add_argument("--public-key", help="P-256 公钥 JWK 或 SPKI PUBLIC KEY PEM，禁止私钥")
    add.add_argument("--name", help="凭据名称；裸公钥导入时必填")
    add.add_argument("--expected-revision", help="可选乐观锁，防止覆盖已变化的名单")
    rename = commands.add_parser("rename")
    rename.add_argument("id")
    rename.add_argument("--name", required=True)
    rename.add_argument("--expected-revision")
    remove = commands.add_parser("remove")
    remove.add_argument("id")
    remove.add_argument("--expected-revision")
    return result


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    store = KeyStore(Path(args.file).absolute())
    try:
        if args.command == "list":
            result = store.read(allow_missing=True)
        elif args.command == "add" and args.package:
            package = strict_json(read_public_file(args.package))
            state_path = Path(args.state) if args.state else store.path.with_name("auth.sqlite3")
            state = StateStore(state_path, require_existing=True)
            result = approve_package(store, state, package, label=args.name, expected_revision=args.expected_revision)
        else:
            with store.locked():
                before = store.read_locked(allow_missing=True)
                revision = before.revision if args.expected_revision is None else args.expected_revision
                if args.command == "add":
                    if not args.name:
                        raise invalid("裸公钥导入必须提供 --name")
                    credential = import_p256(read_public_file(args.public_key), args.name)
                    change = lambda entries: KeyStore.add(entries, credential)
                elif args.command == "remove":
                    cid = identifier(args.id)
                    change = lambda entries: KeyStore.remove(entries, cid)
                else:
                    cid, label = identifier(args.id), name(args.name)

                    def change(entries):
                        record = next((c for c in entries if c["id"] == cid), None)
                        if record is None:
                            raise AuthError("not_found", "凭据不存在", 404)
                        record["name"] = label
                result = store.mutate_locked(revision, change, allow_missing=True)
        auth_event('auth.keys.completed', operation=args.command, count=len(result.credentials))
        print(json.dumps({"revision": result.revision, "credentials": result.public()}, ensure_ascii=False, indent=2))
        return 0
    except AuthError as exc:
        log_rejection(exc, 'cli')
        print(f"{exc.code}: {exc.message}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    from observability.config import configure_cli, shutdown
    configure_cli('auth-cli')
    try:
        raise SystemExit(main())
    finally:
        shutdown()
