"""Minimal, auditable RFC 7515/7519 JWT and secret encryption helpers built on `cryptography`."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa, utils


class JwtError(ValueError):
    """Raised when a JWT is malformed, expired, or fails signature/claim checks."""


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def b64url_decode(segment: str) -> bytes:
    pad = "=" * ((4 - len(segment) % 4) % 4)
    try:
        return base64.urlsafe_b64decode(segment + pad)
    except Exception as exc:
        raise JwtError("invalid base64url segment") from exc


def decode_unverified_jwt(token: str) -> tuple[dict[str, Any], dict[str, Any], bytes, bytes]:
    parts = token.strip().split(".")
    if len(parts) != 3:
        raise JwtError("malformed JWT structure")
    header_raw = b64url_decode(parts[0])
    payload_raw = b64url_decode(parts[1])
    signature = b64url_decode(parts[2])
    try:
        header = json.loads(header_raw.decode("utf-8"))
        payload = json.loads(payload_raw.decode("utf-8"))
    except Exception as exc:
        raise JwtError("invalid JWT JSON encoding") from exc
    if not isinstance(header, dict) or not isinstance(payload, dict):
        raise JwtError("JWT header and payload must be JSON objects")
    try:
        signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")
    except UnicodeEncodeError as exc:
        raise JwtError("malformed JWT structure") from exc
    return header, payload, signature, signing_input


def sign_hs256(payload: Mapping[str, Any], secret: str) -> str:
    header_b64 = b64url_encode(
        json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8")
    )
    payload_b64 = b64url_encode(
        json.dumps(dict(payload), separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    )
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    signature = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{header_b64}.{payload_b64}.{b64url_encode(signature)}"


def verify_hs256(
    token: str,
    secret: str,
    *,
    now: datetime,
    leeway_seconds: int = 10,
) -> dict[str, Any]:
    header, payload, signature, signing_input = decode_unverified_jwt(token)
    if header.get("alg") != "HS256":
        raise JwtError("unexpected JWT algorithm")
    expected = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    if not hmac.compare_digest(signature, expected):
        raise JwtError("invalid JWT signature")
    _check_exp(payload, now=now, leeway_seconds=leeway_seconds)
    return payload


def sign_es256(
    payload: Mapping[str, Any],
    private_key_pem: str,
    *,
    key_id: str,
) -> str:
    loaded = serialization.load_pem_private_key(private_key_pem.encode("utf-8"), password=None)
    if not isinstance(loaded, ec.EllipticCurvePrivateKey):
        raise JwtError("ES256 requires an EC P-256 private key")
    header_b64 = b64url_encode(
        json.dumps({"alg": "ES256", "kid": key_id, "typ": "JWT"}, separators=(",", ":")).encode(
            "utf-8"
        )
    )
    payload_b64 = b64url_encode(
        json.dumps(dict(payload), separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    )
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    der_sig = loaded.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r_val, s_val = utils.decode_dss_signature(der_sig)
    raw_sig = r_val.to_bytes(32, "big") + s_val.to_bytes(32, "big")
    return f"{header_b64}.{payload_b64}.{b64url_encode(raw_sig)}"


def verify_es256(
    token: str,
    public_key_pem: str,
    *,
    now: datetime,
    leeway_seconds: int = 10,
) -> dict[str, Any]:
    header, payload, signature, signing_input = decode_unverified_jwt(token)
    if header.get("alg") != "ES256" or len(signature) != 64:
        raise JwtError("invalid ES256 token")
    loaded = serialization.load_pem_public_key(public_key_pem.encode("utf-8"))
    if not isinstance(loaded, ec.EllipticCurvePublicKey):
        raise JwtError("invalid EC public key")
    r_val = int.from_bytes(signature[:32], "big")
    s_val = int.from_bytes(signature[32:], "big")
    der_sig = utils.encode_dss_signature(r_val, s_val)
    try:
        loaded.verify(der_sig, signing_input, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature as exc:
        raise JwtError("invalid ES256 signature") from exc
    _check_exp(payload, now=now, leeway_seconds=leeway_seconds)
    return payload


def rsa_public_key_from_jwk(jwk: Mapping[str, Any]) -> rsa.RSAPublicKey:
    if jwk.get("kty") != "RSA":
        raise JwtError("JWK is not an RSA key")
    n_bytes = b64url_decode(str(jwk.get("n", "")))
    e_bytes = b64url_decode(str(jwk.get("e", "")))
    if not n_bytes or not e_bytes:
        raise JwtError("RSA JWK missing modulus or exponent")
    numbers = rsa.RSAPublicNumbers(
        e=int.from_bytes(e_bytes, "big"),
        n=int.from_bytes(n_bytes, "big"),
    )
    return numbers.public_key()


def verify_rs256_jwk(
    token: str,
    jwk: Mapping[str, Any],
    *,
    now: datetime,
    expected_issuer: str,
    expected_audience: str,
    expected_raw_nonce: str | None = None,
    leeway_seconds: int = 30,
) -> dict[str, Any]:
    header, payload, signature, signing_input = decode_unverified_jwt(token)
    if header.get("alg") != "RS256":
        raise JwtError("unexpected identity token algorithm")
    public_key = rsa_public_key_from_jwk(jwk)
    try:
        public_key.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature as exc:
        raise JwtError("invalid Apple identity token signature") from exc
    _check_exp(payload, now=now, leeway_seconds=leeway_seconds)
    if payload.get("iss") != expected_issuer:
        raise JwtError("invalid Apple identity token issuer")
    aud = payload.get("aud")
    if isinstance(aud, list):
        if expected_audience not in aud:
            raise JwtError("invalid Apple identity token audience")
    elif aud != expected_audience:
        raise JwtError("invalid Apple identity token audience")
    if not payload.get("sub") or not isinstance(payload["sub"], str):
        raise JwtError("missing Apple subject claim")
    token_nonce = payload.get("nonce")
    if expected_raw_nonce is not None:
        expected_hash = hashlib.sha256(expected_raw_nonce.encode("utf-8")).hexdigest()
        actual_nonce = str(token_nonce or "")
        if not hmac.compare_digest(actual_nonce, expected_hash):
            raise JwtError("Apple identity token nonce mismatch")
    elif isinstance(token_nonce, str) and token_nonce.strip():
        raise JwtError("Apple identity token requires rawNonce")
    return payload


def _check_exp(payload: Mapping[str, Any], *, now: datetime, leeway_seconds: int) -> None:
    exp = payload.get("exp")
    if not isinstance(exp, int | float):
        raise JwtError("JWT missing exp claim")
    if float(exp) + leeway_seconds < now.timestamp():
        raise JwtError("JWT has expired")


def encrypt_secret(plaintext: str, fernet_key: str) -> str:
    return Fernet(fernet_key.encode("utf-8")).encrypt(plaintext.encode("utf-8")).decode("utf-8")


def decrypt_secret(ciphertext: str, fernet_key: str) -> str:
    try:
        return (
            Fernet(fernet_key.encode("utf-8")).decrypt(ciphertext.encode("utf-8")).decode("utf-8")
        )
    except InvalidToken as exc:
        raise JwtError("unable to decrypt stored Apple token") from exc


def hash_refresh_token(token: str, pepper: str) -> str:
    return hashlib.sha256(f"{pepper}:{token}".encode()).hexdigest()
