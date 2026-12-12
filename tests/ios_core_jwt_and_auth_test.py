"""Unit and FastAPI contract tests for iOS JWT crypto, SIWA auth, and account deletion."""

from __future__ import annotations

import hashlib
import importlib
import json
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from fastapi.testclient import TestClient

from wechat_airflow.host_core import api
from wechat_airflow.host_core.settings import HostCoreSettings
from wechat_airflow.ios_core.apple_auth import APPLE_ISSUER, VerifiedAppleIdentity
from wechat_airflow.ios_core.jwt_crypto import (
    JwtError,
    b64url_encode,
    decrypt_secret,
    encrypt_secret,
    sign_es256,
    sign_hs256,
    verify_es256,
    verify_hs256,
    verify_rs256_jwk,
)
from wechat_airflow.ios_core.settings import IosSettings

ios_router_module = importlib.import_module("wechat_airflow.ios_core.router")
EDGE_HEADERS = {"X-Zacks-Edge-Token": "test-ios-edge-token"}


def _int_to_b64url(value: int) -> str:
    length = (value.bit_length() + 7) // 8
    return b64url_encode(value.to_bytes(length, "big"))


def _make_rs256_token(
    private_key: rsa.RSAPrivateKey,
    payload: dict[str, Any],
    *,
    kid: str = "apple-key-1",
) -> str:
    header = b64url_encode(
        json.dumps({"alg": "RS256", "kid": kid, "typ": "JWT"}, separators=(",", ":")).encode()
    )
    body = b64url_encode(json.dumps(payload, separators=(",", ":")).encode())
    signing_input = f"{header}.{body}".encode("ascii")
    sig = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{header}.{body}.{b64url_encode(sig)}"


def test_hs256_access_jwt_round_trip_and_tamper_or_expiry_rejection() -> None:
    now = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
    token = sign_hs256(
        {"sub": "user-1", "did": "dev-1", "typ": "ios_access", "exp": int(now.timestamp()) + 900},
        "secret-key",
    )
    claims = verify_hs256(token, "secret-key", now=now)
    assert claims["sub"] == "user-1"

    with pytest.raises(JwtError, match="signature"):
        verify_hs256(token, "wrong-secret", now=now)

    with pytest.raises(JwtError, match="expired"):
        verify_hs256(token, "secret-key", now=now + timedelta(minutes=20))


def test_es256_apple_p8_jwt_sign_and_verify() -> None:
    now = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
    private_key = ec.generate_private_key(ec.SECP256R1())
    private_pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    public_pem = (
        private_key.public_key()
        .public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )

    token = sign_es256(
        {"iss": "TEAM123456", "iat": int(now.timestamp()), "exp": int(now.timestamp()) + 300},
        private_pem,
        key_id="KEYID12345",
    )
    verified = verify_es256(token, public_pem, now=now)
    assert verified["iss"] == "TEAM123456"

    with pytest.raises(JwtError, match="expired"):
        verify_es256(token, public_pem, now=now + timedelta(minutes=10))


def test_rs256_apple_jwk_verifies_valid_token_and_rejects_nonce_or_audience_mismatch() -> None:
    now = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_numbers = private_key.public_key().public_numbers()
    jwk = {
        "kty": "RSA",
        "kid": "apple-key-1",
        "alg": "RS256",
        "n": _int_to_b64url(pub_numbers.n),
        "e": _int_to_b64url(pub_numbers.e),
    }
    raw_nonce = "random-nonce-xyz"
    nonce_hash = hashlib.sha256(raw_nonce.encode()).hexdigest()
    token = _make_rs256_token(
        private_key,
        {
            "iss": APPLE_ISSUER,
            "aud": "com.zacks.tennisalerts",
            "sub": "001234.abcdef.9999",
            "nonce": nonce_hash,
            "exp": int(now.timestamp()) + 600,
        },
    )

    claims = verify_rs256_jwk(
        token,
        jwk,
        now=now,
        expected_issuer=APPLE_ISSUER,
        expected_audience="com.zacks.tennisalerts",
        expected_raw_nonce=raw_nonce,
    )
    assert claims["sub"] == "001234.abcdef.9999"

    with pytest.raises(JwtError, match="nonce"):
        verify_rs256_jwk(
            token,
            jwk,
            now=now,
            expected_issuer=APPLE_ISSUER,
            expected_audience="com.zacks.tennisalerts",
            expected_raw_nonce="wrong-nonce",
        )

    with pytest.raises(JwtError, match="audience"):
        verify_rs256_jwk(
            token,
            jwk,
            now=now,
            expected_issuer=APPLE_ISSUER,
            expected_audience="com.other.app",
            expected_raw_nonce=raw_nonce,
        )

    # Omitting rawNonce when the identity token carries a nonce claim must be rejected.
    with pytest.raises(JwtError, match="rawNonce"):
        verify_rs256_jwk(
            token,
            jwk,
            now=now,
            expected_issuer=APPLE_ISSUER,
            expected_audience="com.zacks.tennisalerts",
            expected_raw_nonce=None,
        )

    # Non-ASCII JWT segments must raise JwtError rather than UnicodeEncodeError.
    with pytest.raises(JwtError):
        verify_hs256("e30é.e30.YQ", "secret-key", now=now)


def test_fernet_round_trip_for_stored_apple_refresh_token() -> None:
    from cryptography.fernet import Fernet

    key = Fernet.generate_key().decode()
    enc = encrypt_secret("apple-refresh-secret", key)
    assert enc != "apple-refresh-secret"
    assert decrypt_secret(enc, key) == "apple-refresh-secret"
    with pytest.raises(JwtError):
        decrypt_secret(enc, Fernet.generate_key().decode())
    flipped = "A" if enc[10] != "A" else "B"
    with pytest.raises(JwtError):
        decrypt_secret(enc[:10] + flipped + enc[11:], key)


def test_account_deletion_endpoint_requires_explicit_confirm_and_bearer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cryptography.fernet import Fernet

    now = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
    test_ios_settings = IosSettings(
        bundle_id="com.zacks.tennisalerts",
        apple_team_id="TEAM123456",
        apple_siwa_key_id="SIWAKEY123",
        apple_siwa_private_key_pem=None,
        apple_apns_key_id=None,
        apple_apns_private_key_pem=None,
        access_jwt_secret="test-access-secret",
        refresh_token_pepper="test-refresh-pepper",
        apple_refresh_fernet_key=Fernet.generate_key().decode(),
        access_token_ttl_seconds=900,
        refresh_token_ttl_days=90,
        refresh_grace_seconds=30,
        deployment_commit="a" * 40,
    )
    monkeypatch.setattr(
        api,
        "_settings",
        lambda: HostCoreSettings(
            deployment_commit="a" * 40,
            observation_mode="host",
            delivery_owner="airflow_host",
            wechat_gate_source="airflow_host",
            edge_token="test-ios-edge-token",
            verification_pepper="p",
            invite_pepper="i",
            standard_daily_email_limit=10,
            priority_daily_email_limit=100,
            standard_active_subscription_limit=5,
            priority_active_subscription_limit=10,
            notification_daily_send_limit=500,
            weather_gate_enabled=False,
            weather_threshold_mm=0.2,
            weather_latitude=22.5431,
            weather_longitude=114.0579,
            redis_url=None,
        ),
    )
    monkeypatch.setattr(ios_router_module, "ensure_ios_schema", lambda: None)
    monkeypatch.setattr(ios_router_module, "_ios_settings", lambda: test_ios_settings)
    monkeypatch.setattr(ios_router_module, "utc_now", lambda: now)

    client = TestClient(api.app, raise_server_exceptions=True)

    # Confirm=false must fail with 400 before touching database.
    unconfirmed = client.request(
        "DELETE",
        "/zacks-api/api/ios/account",
        headers=EDGE_HEADERS,
        json={"confirm": False},
    )
    assert unconfirmed.status_code == 400

    # Missing Bearer returns 401.
    no_auth = client.request(
        "DELETE",
        "/zacks-api/api/ios/account",
        headers=EDGE_HEADERS,
        json={"confirm": True},
    )
    assert no_auth.status_code == 401

    # Valid Bearer + confirm=true delegates cleanly to delete_account.
    device_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    access = sign_hs256(
        {"sub": user_id, "did": device_id, "typ": "ios_access", "exp": int(now.timestamp()) + 900},
        test_ios_settings.access_jwt_secret,
    )
    captured: dict[str, Any] = {}

    @contextmanager
    def fake_tx():  # type: ignore[no-untyped-def]
        yield object()

    def fake_delete(connection: Any, **kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"success": True, "deletedAt": now.isoformat(), "appleTokenRevoked": True}

    monkeypatch.setattr(ios_router_module, "transaction", fake_tx)
    monkeypatch.setattr(ios_router_module, "delete_account", fake_delete)

    res = client.request(
        "DELETE",
        "/zacks-api/api/ios/account",
        headers={**EDGE_HEADERS, "Authorization": f"Bearer {access}"},
        json={"confirm": True, "authorizationCode": "fresh-code"},
    )
    assert res.status_code == 200
    assert res.json()["appleTokenRevoked"] is True
    assert captured["user_id"] == user_id
    assert captured["authorization_code"] == "fresh-code"


class _StubAppleClient:
    def __init__(self, subject: str = "apple-sub-1") -> None:
        self.subject = subject
        self.revoked: list[str] = []

    def verify_identity_token(
        self,
        identity_token: str,
        *,
        raw_nonce: str | None,
        now: datetime,
    ) -> VerifiedAppleIdentity:
        return VerifiedAppleIdentity(subject=self.subject, is_private_email=True)

    def exchange_authorization_code(self, authorization_code: str, *, now: datetime) -> str | None:
        return f"apple-refresh-for-{authorization_code}"

    def revoke_refresh_token(self, refresh_token: str, *, now: datetime) -> None:
        self.revoked.append(refresh_token)
