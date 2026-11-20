"""P-256/P1363 verification and standard WebAuthn verification only.

No server-side private key generation, import, encryption or storage belongs here.
"""
from __future__ import annotations

import json

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from .credentials import normalize_credential, normalize_jwk
from .errors import AuthError, denied, invalid
from .util import b64, canonical, opaque, strict_json, unb64

P256_ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


def signed_payload(*, instance: str, origin: str, purpose: str, request_id: str,
                   credential_id: str | None, session_id: str | None = None) -> str:
    body = {"instance": instance, "origin": origin, "purpose": purpose, "id": request_id,
            "credential_id": credential_id, "session_id": session_id, "nonce": opaque()}
    return b64(b"nyaliv3.auth.v1\n" + canonical(body))


def verify_p256(jwk: dict, payload: str, signature: object) -> None:
    try:
        normalized = normalize_jwk(jwk)
        raw = unb64(signature, minimum=64, maximum=64)
        r, s = int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")
        if not 0 < r < P256_ORDER or not 0 < s < P256_ORDER:
            raise denied()
        public_key = ec.EllipticCurvePublicNumbers(
            int.from_bytes(unb64(normalized["x"]), "big"),
            int.from_bytes(unb64(normalized["y"]), "big"), ec.SECP256R1()).public_key()
        public_key.verify(encode_dss_signature(r, s), unb64(payload, maximum=8192), ec.ECDSA(hashes.SHA256()))
    except (AuthError, ValueError, TypeError, InvalidSignature):
        raise denied() from None


def authentication_options(rp_id: str, challenge: bytes, *, credential_id: str | None = None) -> dict:
    from webauthn import generate_authentication_options, options_to_json
    from webauthn.helpers.structs import PublicKeyCredentialDescriptor, UserVerificationRequirement
    # Login remains discoverable; candidate PoP allows exactly the newly
    # registered raw ID, never a caller-supplied or trusted-credential list.
    allowed = [] if credential_id is None else [PublicKeyCredentialDescriptor(
        id=unb64(credential_id, maximum=1024))]
    options = generate_authentication_options(rp_id=rp_id, challenge=challenge, timeout=120000,
                                             user_verification=UserVerificationRequirement.REQUIRED,
                                             allow_credentials=allowed)
    return json.loads(options_to_json(options))


def registration_options(rp_id: str, challenge: bytes, user_handle: bytes) -> dict:
    from webauthn import generate_registration_options, options_to_json
    from webauthn.helpers.structs import (AuthenticatorSelectionCriteria, COSEAlgorithmIdentifier,
                                        ResidentKeyRequirement, UserVerificationRequirement)
    options = generate_registration_options(
        rp_id=rp_id, rp_name="nyaliv3", user_id=user_handle, user_name="owner", user_display_name="所有者",
        challenge=challenge, timeout=120000,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED, require_resident_key=True,
            user_verification=UserVerificationRequirement.REQUIRED),
        supported_pub_key_algs=[COSEAlgorithmIdentifier.ECDSA_SHA_256,
                               COSEAlgorithmIdentifier.RSASSA_PKCS1_v1_5_SHA_256,
                               COSEAlgorithmIdentifier.EDDSA])
    result = json.loads(options_to_json(options))
    result["extensions"] = {"credProps": True}
    return result


def check_response(value: object, *, origin: str, registration: bool) -> tuple[dict, bytes]:
    if not isinstance(value, dict) or len(canonical(value)) > 49152:
        raise denied()
    if value.get("type") != "public-key" or not isinstance(value.get("response"), dict):
        raise denied()
    raw_id = unb64(value.get("rawId"), maximum=1024)
    if unb64(value.get("id"), maximum=1024) != raw_id:
        raise denied()
    response = value["response"]
    client = strict_json(unb64(response.get("clientDataJSON"), maximum=8192))
    if (not isinstance(client, dict) or client.get("origin") != origin
            or client.get("type") != ("webauthn.create" if registration else "webauthn.get")
            or client.get("crossOrigin", False) is not False or "topOrigin" in client):
        raise denied()
    if registration:
        unb64(response.get("attestationObject"), maximum=24576)
        extensions = value.get("clientExtensionResults", {})
        if not isinstance(extensions, dict):
            raise denied()
        properties = extensions.get("credProps", {})
        if not isinstance(properties, dict) or properties.get("rk") is False:
            raise denied()
    else:
        unb64(response.get("authenticatorData"), minimum=37, maximum=4096)
        unb64(response.get("signature"), maximum=2048)
    return value, raw_id


def verify_registration(response: object, *, challenge: str, origin: str, rp_id: str,
                        user_handle: str, credential_name: str, now: int) -> tuple[dict, int, bool]:
    from webauthn import verify_registration_response
    from webauthn.helpers.structs import COSEAlgorithmIdentifier
    try:
        value, raw_id = check_response(response, origin=origin, registration=True)
        verified = verify_registration_response(
            credential=value, expected_challenge=unb64(challenge, minimum=32, maximum=32),
            expected_rp_id=rp_id, expected_origin=origin, require_user_verification=True,
            supported_pub_key_algs=[COSEAlgorithmIdentifier.ECDSA_SHA_256,
                                   COSEAlgorithmIdentifier.RSASSA_PKCS1_v1_5_SHA_256,
                                   COSEAlgorithmIdentifier.EDDSA])
        if verified.credential_id != raw_id:
            raise denied()
        credential = normalize_credential({
            "id": "webauthn-" + opaque(18), "type": "webauthn", "name": credential_name,
            "created_at": now, "credential_id": b64(verified.credential_id),
            "public_key": b64(verified.credential_public_key), "rp_id": rp_id, "user_handle": user_handle})
        device_type = getattr(verified.credential_device_type, "value", verified.credential_device_type)
        return credential, verified.sign_count, device_type == "multi_device"
    except Exception:
        # The mature verifier has several specific exception subclasses. Never
        # expose their messages (or user-supplied clientDataJSON) to a caller.
        raise denied() from None


def verify_assertion(response: object, credential: dict, *, challenge: str, origin: str,
                     rp_id: str, sign_count: int, multi_device: bool | None,
                     require_user_handle: bool = True) -> tuple[int, bool]:
    from webauthn import verify_authentication_response
    try:
        value, raw_id = check_response(response, origin=origin, registration=False)
        if credential["rp_id"] != rp_id or b64(raw_id) != credential["credential_id"]:
            raise denied()
        # Discoverable login/reauth must bind the registration handle. The
        # enrollment PoP explicitly selects one credential via allowCredentials;
        # WebAuthn permits null/omitted userHandle in that selected-ID ceremony.
        handle = value["response"].get("userHandle")
        if handle is None:
            if require_user_handle:
                raise denied()
        elif unb64(handle, maximum=64) != unb64(credential["user_handle"], maximum=64):
            raise denied()
        verified = verify_authentication_response(
            credential=value, expected_challenge=unb64(challenge, minimum=32, maximum=32),
            expected_rp_id=rp_id, expected_origin=origin,
            credential_public_key=unb64(credential["public_key"], maximum=4096),
            credential_current_sign_count=0 if multi_device else sign_count,
            require_user_verification=True)
        device_type = getattr(verified.credential_device_type, "value", verified.credential_device_type)
        verified_multi = device_type == "multi_device"
        # Backup eligibility is fixed at registration, unlike backup state.
        # A single-device key cannot disable clone detection by changing BE.
        if multi_device is not None and verified_multi != multi_device:
            raise denied()
        return verified.new_sign_count, verified_multi
    except Exception:
        raise denied() from None
