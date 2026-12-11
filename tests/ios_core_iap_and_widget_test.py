"""Tests for Apple x5c JWS verification, StoreKit 2 IAP, Server Notifications V2, and WidgetKit API."""

from __future__ import annotations

import base64
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from cryptography import x509
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils
from cryptography.x509.oid import NameOID
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from wechat_airflow.host_core import database as host_database
from wechat_airflow.host_core.domain import SHANGHAI, utc_now
from wechat_airflow.ios_core import database as ios_database
from wechat_airflow.ios_core.apple_auth import VerifiedAppleIdentity
from wechat_airflow.ios_core.apple_jws import APPLE_ROOT_CA_G3_SHA256, verify_apple_x5c_jws
from wechat_airflow.ios_core.auth_service import sign_in_with_apple
from wechat_airflow.ios_core.domain import IOS_PRODUCT_YEARLY
from wechat_airflow.ios_core.iap_service import (
    process_apple_notification_v2,
    verify_and_record_transaction,
)
from wechat_airflow.ios_core.jwt_crypto import JwtError, b64url_encode
from wechat_airflow.ios_core.settings import IosSettings
from wechat_airflow.ios_core.subscriptions_service import create_subscription
from wechat_airflow.ios_core.widget_service import build_widget_summary


class _TestApplePKI:
    """Ephemeral 3-tier EC certificate chain (Root -> Intermediate -> Leaf) for x5c JWS tests."""

    def __init__(self, now: datetime) -> None:
        self.root_key = ec.generate_private_key(ec.SECP384R1())
        root_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test Apple Root CA")])
        self.root_cert = (
            x509.CertificateBuilder()
            .subject_name(root_name)
            .issuer_name(root_name)
            .public_key(self.root_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=365))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(self.root_key, hashes.SHA384())
        )

        self.inter_key = ec.generate_private_key(ec.SECP256R1())
        inter_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test Apple WWDR")])
        self.inter_cert = (
            x509.CertificateBuilder()
            .subject_name(inter_name)
            .issuer_name(root_name)
            .public_key(self.inter_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=365))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .sign(self.root_key, hashes.SHA384())
        )

        self.leaf_key = ec.generate_private_key(ec.SECP256R1())
        leaf_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test StoreKit Leaf")])
        self.leaf_cert = (
            x509.CertificateBuilder()
            .subject_name(leaf_name)
            .issuer_name(inter_name)
            .public_key(self.leaf_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=365))
            .sign(self.inter_key, hashes.SHA256())
        )
        self.root_fingerprint = self.root_cert.fingerprint(hashes.SHA256()).hex().lower()

    def sign_jws(self, payload: dict[str, Any]) -> str:
        x5c = [
            base64.b64encode(cert.public_bytes(serialization.Encoding.DER)).decode("ascii")
            for cert in (self.leaf_cert, self.inter_cert, self.root_cert)
        ]
        header_b64 = b64url_encode(
            json.dumps({"alg": "ES256", "x5c": x5c}, separators=(",", ":")).encode()
        )
        payload_b64 = b64url_encode(
            json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
        )
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        der_sig = self.leaf_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
        r_val, s_val = utils.decode_dss_signature(der_sig)
        raw_sig = r_val.to_bytes(32, "big") + s_val.to_bytes(32, "big")
        return f"{header_b64}.{payload_b64}.{b64url_encode(raw_sig)}"


def test_apple_x5c_jws_verifies_pinned_chain_and_rejects_untrusted_or_tampered() -> None:
    now = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
    pki = _TestApplePKI(now)
    token = pki.sign_jws(
        {
            "transactionId": "1000001",
            "originalTransactionId": "1000001",
            "bundleId": "com.zacks.tennisalerts",
            "productId": IOS_PRODUCT_YEARLY,
        }
    )

    verified = verify_apple_x5c_jws(
        token,
        now=now,
        trusted_root_fingerprints={pki.root_fingerprint},
    )
    assert verified["transactionId"] == "1000001"

    # Untrusted root (pinned to production Apple Root CA - G3) must reject ephemeral test CA.
    with pytest.raises(JwtError, match="pinned Apple Root CA"):
        verify_apple_x5c_jws(token, now=now, trusted_root_fingerprints={APPLE_ROOT_CA_G3_SHA256})

    # Outside certificate validity window must be rejected.
    with pytest.raises(JwtError, match="validity window"):
        verify_apple_x5c_jws(
            token,
            now=now + timedelta(days=500),
            trusted_root_fingerprints={pki.root_fingerprint},
        )

    # Tampering payload breaks ES256 signature.
    header_b64, _, sig_b64 = token.split(".")
    forged_payload = b64url_encode(json.dumps({"transactionId": "9999999"}).encode())
    with pytest.raises(JwtError, match="signature"):
        verify_apple_x5c_jws(
            f"{header_b64}.{forged_payload}.{sig_b64}",
            now=now,
            trusted_root_fingerprints={pki.root_fingerprint},
        )


class _StubAppleAuth:
    def verify_identity_token(
        self,
        identity_token: str,
        *,
        raw_nonce: str | None,
        now: datetime,
    ) -> VerifiedAppleIdentity:
        return VerifiedAppleIdentity(subject="apple-sub-iap-test", is_private_email=True)

    def exchange_authorization_code(self, authorization_code: str, *, now: datetime) -> str | None:
        return None

    def revoke_refresh_token(self, refresh_token: str, *, now: datetime) -> None:
        return None


def test_m3_iap_lifecycle_downgrade_clamp_restore_and_widget_on_real_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url_raw = os.environ.get("ZACKS_TEST_DATABASE_URL", "")
    if not url_raw:
        pytest.skip("isolated PostgreSQL test URL not supplied")
    url = make_url(url_raw)
    if url.database != "zacks_test" or url.host not in {"localhost", "127.0.0.1", "postgres"}:
        pytest.fail("Refusing destructive integration fixture outside zacks_test")

    monkeypatch.setenv("ZACKS_DATABASE_URL", url_raw)
    host_database.reset_engine_for_test()
    ios_database.reset_ios_schema_cache_for_test()
    engine = create_engine(url_raw)
    try:
        with engine.begin() as conn:
            conn.execute(text("DROP SCHEMA IF EXISTS zacks_ios CASCADE"))
            conn.execute(text("DROP SCHEMA IF EXISTS zacks CASCADE"))
        host_database.ensure_schema(engine)
        ios_database.ensure_ios_schema(engine)

        now = utc_now()
        pki = _TestApplePKI(now)
        settings = IosSettings(
            bundle_id="com.zacks.tennisalerts",
            apple_team_id="TEAM123456",
            apple_siwa_key_id=None,
            apple_siwa_private_key_pem=None,
            apple_apns_key_id=None,
            apple_apns_private_key_pem=None,
            access_jwt_secret="s",
            refresh_token_pepper="p",
            apple_refresh_fernet_key=Fernet.generate_key().decode(),
            access_token_ttl_seconds=900,
            refresh_token_ttl_days=90,
            refresh_grace_seconds=30,
            deployment_commit="a" * 40,
        )

        with host_database.transaction(engine) as conn:
            auth = sign_in_with_apple(
                conn,
                identity_token="stub",
                raw_nonce=None,
                authorization_code=None,
                device_id=str(uuid.uuid4()),
                settings=settings,
                apple_client=_StubAppleAuth(),
                now=now,
            )
            user_id = auth["user"]["userId"]

            # Free user widget summary returns proActive=False.
            free_widget = build_widget_summary(conn, user_id=user_id, now=now)
            assert free_widget["proActive"] is False

            # Upgrade via verified StoreKit 2 JWS transaction.
            tx_jws = pki.sign_jws(
                {
                    "transactionId": "tx-1001",
                    "originalTransactionId": "orig-1001",
                    "bundleId": "com.zacks.tennisalerts",
                    "productId": IOS_PRODUCT_YEARLY,
                    "appAccountToken": user_id,
                    "purchaseDate": int(now.timestamp() * 1000),
                    "expiresDate": int((now + timedelta(days=365)).timestamp() * 1000),
                    "environment": "Sandbox",
                }
            )
            verify_res = verify_and_record_transaction(
                conn,
                user_id=user_id,
                signed_transaction_jws=tx_jws,
                settings=settings,
                now=now,
                trusted_root_fingerprints={pki.root_fingerprint},
            )
            assert verify_res["entitlement"]["tier"] == "pro"
            assert verify_res["entitlement"]["active"] is True

            # Pro user creates 4 subscriptions (> Free max of 2).
            for vid in ("szw", "tops", "dsh", "sysh"):
                create_subscription(
                    conn,
                    user_id=user_id,
                    payload={
                        "venueIds": [vid],
                        "startTime": "18:00",
                        "endTime": "21:00",
                        "weekdays": [1, 2, 3, 4, 5, 6, 7],
                        "termCode": "pro_ongoing",
                    },
                    now=now,
                )

            # Seed an open slot on szw and confirm Pro widget summary returns live slot.
            tomorrow = now.astimezone(SHANGHAI).date() + timedelta(days=1)
            conn.execute(
                text(
                    """
                    UPDATE zacks.venue_status
                    SET healthy = true, last_inspection_at = :now
                    WHERE venue_id IN ('szw', 'tops', 'dsh', 'sysh')
                    """
                ),
                {"now": now},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO zacks.observed_slots(
                        event_key, venue_id, court_name, booking_date, start_time, end_time,
                        first_observed_at, last_observed_at
                    )
                    VALUES
                        ('szw:w1', 'szw', '1号场', :d, '19:00', '20:00', :now, :now),
                        ('szw:stale', 'szw', '2号场', :d, '20:00', '21:00', :now, :now)
                    """
                ),
                {"d": tomorrow, "now": now},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO zacks.current_availability(observation_key, event_key, last_seen_at)
                    VALUES ('szw:day-1', 'szw:w1', :now)
                    """
                ),
                {"now": now},
            )
            pro_widget = build_widget_summary(conn, user_id=user_id, now=now)
            assert pro_widget["proActive"] is True
            assert pro_widget["totalOpenSlots"] == 1
            assert pro_widget["venues"][0]["id"] == "szw"

            # REFUND webhook downgrades user & pauses 2 excess subscriptions gracefully.
            refund_tx = pki.sign_jws(
                {
                    "transactionId": "tx-1002",
                    "originalTransactionId": "orig-1001",
                    "bundleId": "com.zacks.tennisalerts",
                    "productId": IOS_PRODUCT_YEARLY,
                    "revocationDate": int(now.timestamp() * 1000),
                    "expiresDate": int((now + timedelta(days=365)).timestamp() * 1000),
                }
            )
            refund_notif = pki.sign_jws(
                {
                    "notificationUUID": "notif-refund-1",
                    "notificationType": "REFUND",
                    "signedDate": int(now.timestamp() * 1000),
                    "data": {
                        "bundleId": "com.zacks.tennisalerts",
                        "environment": "Sandbox",
                        "signedTransactionInfo": refund_tx,
                    },
                }
            )
            res1 = process_apple_notification_v2(
                conn,
                signed_payload=refund_notif,
                settings=settings,
                now=now,
                trusted_root_fingerprints={pki.root_fingerprint},
            )
            assert res1["appliedTier"] == "free"
            assert res1["deduplicated"] is False

            # Duplicate webhook is idempotently deduplicated.
            res_dup = process_apple_notification_v2(
                conn,
                signed_payload=refund_notif,
                settings=settings,
                now=now,
                trusted_root_fingerprints={pki.root_fingerprint},
            )
            assert res_dup["deduplicated"] is True

            paused_count = int(
                conn.execute(
                    text(
                        "SELECT count(*) FROM zacks_ios.subscriptions WHERE user_id=:u AND paused_by_downgrade=true"
                    ),
                    {"u": user_id},
                ).scalar_one()
            )
            assert paused_count == 2

            # DID_RENEW webhook restores Pro & unpauses all 2 excess rules!
            renew_tx = pki.sign_jws(
                {
                    "transactionId": "tx-1003",
                    "originalTransactionId": "orig-1001",
                    "bundleId": "com.zacks.tennisalerts",
                    "productId": IOS_PRODUCT_YEARLY,
                    "expiresDate": int((now + timedelta(days=365)).timestamp() * 1000),
                }
            )
            renew_notif = pki.sign_jws(
                {
                    "notificationUUID": "notif-renew-1",
                    "notificationType": "DID_RENEW",
                    "signedDate": int(now.timestamp() * 1000),
                    "data": {
                        "bundleId": "com.zacks.tennisalerts",
                        "environment": "Sandbox",
                        "signedTransactionInfo": renew_tx,
                    },
                }
            )
            res2 = process_apple_notification_v2(
                conn,
                signed_payload=renew_notif,
                settings=settings,
                now=now,
                trusted_root_fingerprints={pki.root_fingerprint},
            )
            assert res2["appliedTier"] == "pro"
            still_paused = int(
                conn.execute(
                    text(
                        "SELECT count(*) FROM zacks_ios.subscriptions WHERE user_id=:u AND paused_by_downgrade=true"
                    ),
                    {"u": user_id},
                ).scalar_one()
            )
            assert still_paused == 0
    finally:
        engine.dispose()
        host_database.reset_engine_for_test()
        ios_database.reset_ios_schema_cache_for_test()
