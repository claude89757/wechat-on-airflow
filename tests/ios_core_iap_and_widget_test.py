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
from wechat_airflow.ios_core.apple_jws import (
    APPLE_APP_STORE_LEAF_OID,
    APPLE_ROOT_CA_G3_SHA256,
    APPLE_WWDR_INTERMEDIATE_OID,
    verify_apple_x5c_jws,
)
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
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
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
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(
                x509.UnrecognizedExtension(APPLE_WWDR_INTERMEDIATE_OID, b"\x05\x00"),
                critical=False,
            )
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
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(
                x509.UnrecognizedExtension(APPLE_APP_STORE_LEAF_OID, b"\x05\x00"),
                critical=False,
            )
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

    # Historical signedDate verifies even after leaf cert has rotated/expired at wall-clock `now`.
    historical_jws = pki.sign_jws(
        {
            "transactionId": "1000002",
            "signedDate": int(now.timestamp() * 1000),
        }
    )
    verified_hist = verify_apple_x5c_jws(
        historical_jws,
        now=now + timedelta(days=500),
        trusted_root_fingerprints={pki.root_fingerprint},
    )
    assert verified_hist["transactionId"] == "1000002"

    # Future signedDate beyond skew must be rejected.
    future_jws = pki.sign_jws(
        {
            "transactionId": "1000003",
            "signedDate": int((now + timedelta(hours=1)).timestamp() * 1000),
        }
    )
    with pytest.raises(JwtError, match="future"):
        verify_apple_x5c_jws(future_jws, now=now, trusted_root_fingerprints={pki.root_fingerprint})

    # Forged 4-cert chain via non-CA end-entity developer cert must be rejected.
    rogue_leaf_key = ec.generate_private_key(ec.SECP256R1())
    rogue_leaf = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Rogue Leaf")]))
        .issuer_name(pki.leaf_cert.subject)
        .public_key(rogue_leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.UnrecognizedExtension(APPLE_APP_STORE_LEAF_OID, b"\x05\x00"), critical=False
        )
        .sign(pki.leaf_key, hashes.SHA256())
    )
    forged_x5c = [
        base64.b64encode(c.public_bytes(serialization.Encoding.DER)).decode("ascii")
        for c in (rogue_leaf, pki.leaf_cert, pki.inter_cert, pki.root_cert)
    ]
    fh = b64url_encode(
        json.dumps({"alg": "ES256", "x5c": forged_x5c}, separators=(",", ":")).encode()
    )
    fp = b64url_encode(json.dumps({"transactionId": "forged"}, separators=(",", ":")).encode())
    fsig = rogue_leaf_key.sign(f"{fh}.{fp}".encode("ascii"), ec.ECDSA(hashes.SHA256()))
    r_v, s_v = utils.decode_dss_signature(fsig)
    forged_jws = f"{fh}.{fp}.{b64url_encode(r_v.to_bytes(32, 'big') + s_v.to_bytes(32, 'big'))}"
    with pytest.raises(JwtError, match="3-certificate"):
        verify_apple_x5c_jws(forged_jws, now=now, trusted_root_fingerprints={pki.root_fingerprint})

    # Extreme or boolean signedDate must fail cleanly as JwtError (not OverflowError / HTTP 500).
    overflow_jws = pki.sign_jws({"transactionId": "overflow", "signedDate": 10**20})
    with pytest.raises(JwtError, match="signedDate"):
        verify_apple_x5c_jws(
            overflow_jws, now=now, trusted_root_fingerprints={pki.root_fingerprint}
        )
    bool_jws = pki.sign_jws({"transactionId": "bool-date", "signedDate": True})
    with pytest.raises(JwtError, match="signedDate"):
        verify_apple_x5c_jws(bool_jws, now=now, trusted_root_fingerprints={pki.root_fingerprint})

    # Leaf missing Apple App Store OID must be rejected.
    no_oid_leaf = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "No OID Leaf")]))
        .issuer_name(pki.inter_cert.subject)
        .public_key(rogue_leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(pki.inter_key, hashes.SHA256())
    )
    no_oid_x5c = [
        base64.b64encode(c.public_bytes(serialization.Encoding.DER)).decode("ascii")
        for c in (no_oid_leaf, pki.inter_cert, pki.root_cert)
    ]
    nh = b64url_encode(
        json.dumps({"alg": "ES256", "x5c": no_oid_x5c}, separators=(",", ":")).encode()
    )
    nsig = rogue_leaf_key.sign(f"{nh}.{fp}".encode("ascii"), ec.ECDSA(hashes.SHA256()))
    nr, ns = utils.decode_dss_signature(nsig)
    no_oid_jws = f"{nh}.{fp}.{b64url_encode(nr.to_bytes(32, 'big') + ns.to_bytes(32, 'big'))}"
    with pytest.raises(JwtError, match="Apple App Store OID"):
        verify_apple_x5c_jws(no_oid_jws, now=now, trusted_root_fingerprints={pki.root_fingerprint})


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

            # Pro user creates 2 7d rules + 2 pro_ongoing rules (> Free max of 2).
            for vid, term in (
                ("szw", "7d"),
                ("tops", "7d"),
                ("dsh", "pro_ongoing"),
                ("sysh", "pro_ongoing"),
            ):
                create_subscription(
                    conn,
                    user_id=user_id,
                    payload={
                        "venueIds": [vid],
                        "startTime": "18:00",
                        "endTime": "21:00",
                        "weekdays": [1, 2, 3, 4, 5, 6, 7],
                        "termCode": term,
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

            # REFUND webhook on the SAME transactionId updates revocation_date & blocks JWS replay.
            refund_tx = pki.sign_jws(
                {
                    "transactionId": "tx-1001",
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

            # Replaying the original pre-refund JWS must NOT re-grant Pro.
            replay_res = verify_and_record_transaction(
                conn,
                user_id=user_id,
                signed_transaction_jws=tx_jws,
                settings=settings,
                now=now + timedelta(seconds=5),
                trusted_root_fingerprints={pki.root_fingerprint},
            )
            assert replay_res["entitlement"]["tier"] == "free"
            assert replay_res["entitlement"]["active"] is False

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


def test_assn_token_only_cannot_rebind_or_downgrade_active_pro(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Foreign appAccountToken webhooks must not steal/refund another user's Pro.

    Demand-board responses expose raw submitter UUIDs; an attacker can purchase
    with that UUID as StoreKit appAccountToken. ASSN must refuse to rebind a
    different originalTransactionId onto an already-active Pro, and must refuse
    token-only REFUND against owner_comp / unbound entitlements.
    """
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
            paid = sign_in_with_apple(
                conn,
                identity_token="stub-paid",
                raw_nonce=None,
                authorization_code=None,
                device_id=str(uuid.uuid4()),
                settings=settings,
                apple_client=_StubAppleAuth(),
                now=now,
            )
            # Override stub subject uniqueness by inserting a second user directly.
            victim_paid = paid["user"]["userId"]
            victim_comp = str(uuid.uuid4())
            free_user = str(uuid.uuid4())
            for uid, sub in (
                (victim_comp, "apple-sub-comp-victim"),
                (free_user, "apple-sub-free-user"),
            ):
                conn.execute(
                    text(
                        """
                        INSERT INTO zacks_ios.users(
                            id, apple_sub, status, weather_gate_enabled,
                            sound_preference, time_sensitive_enabled,
                            created_at, last_active_at, updated_at
                        )
                        VALUES (:id, :sub, 'active', true, 'pure_rally', true, :now, :now, :now)
                        """
                    ),
                    {"id": uid, "sub": sub, "now": now},
                )
                conn.execute(
                    text(
                        """
                        INSERT INTO zacks_ios.entitlements(
                            user_id, tier, source, auto_renew_status, updated_at
                        )
                        VALUES (:uid, 'free', 'none', false, :now)
                        """
                    ),
                    {"uid": uid, "now": now},
                )

            # Victim A: real Apple IAP Pro (orig-victim).
            verify_and_record_transaction(
                conn,
                user_id=victim_paid,
                signed_transaction_jws=pki.sign_jws(
                    {
                        "transactionId": "tx-victim-1",
                        "originalTransactionId": "orig-victim",
                        "bundleId": "com.zacks.tennisalerts",
                        "productId": IOS_PRODUCT_YEARLY,
                        "appAccountToken": victim_paid,
                        "purchaseDate": int(now.timestamp() * 1000),
                        "expiresDate": int((now + timedelta(days=200)).timestamp() * 1000),
                        "environment": "Sandbox",
                    }
                ),
                settings=settings,
                now=now,
                trusted_root_fingerprints={pki.root_fingerprint},
            )

            # Victim B: owner_comp Pro with no originalTransactionId.
            conn.execute(
                text(
                    """
                    UPDATE zacks_ios.entitlements
                    SET tier = 'pro', source = 'owner_comp',
                        expires_at = :exp, original_transaction_id = NULL, updated_at = :now
                    WHERE user_id = :uid
                    """
                ),
                {"uid": victim_comp, "exp": now + timedelta(days=365), "now": now},
            )

            # Attack: longer foreign SUBSCRIBED correlated only via appAccountToken.
            foreign_sub = pki.sign_jws(
                {
                    "notificationUUID": "notif-foreign-sub",
                    "notificationType": "SUBSCRIBED",
                    "signedDate": int(now.timestamp() * 1000),
                    "data": {
                        "bundleId": "com.zacks.tennisalerts",
                        "environment": "Sandbox",
                        "signedTransactionInfo": pki.sign_jws(
                            {
                                "transactionId": "tx-attacker-1",
                                "originalTransactionId": "orig-attacker",
                                "bundleId": "com.zacks.tennisalerts",
                                "productId": IOS_PRODUCT_YEARLY,
                                "appAccountToken": victim_paid,
                                "expiresDate": int(
                                    (now + timedelta(days=400)).timestamp() * 1000
                                ),
                                "environment": "Sandbox",
                            }
                        ),
                    },
                }
            )
            res_rebind = process_apple_notification_v2(
                conn,
                signed_payload=foreign_sub,
                settings=settings,
                now=now,
                trusted_root_fingerprints={pki.root_fingerprint},
            )
            assert res_rebind["appliedTier"] is None
            paid_ent = (
                conn.execute(
                    text(
                        """
                        SELECT original_transaction_id, tier, source
                        FROM zacks_ios.entitlements WHERE user_id = :uid
                        """
                    ),
                    {"uid": victim_paid},
                )
                .mappings()
                .one()
            )
            assert paid_ent["original_transaction_id"] == "orig-victim"
            assert paid_ent["tier"] == "pro"

            # Attack: token-only REFUND against owner_comp must not wipe Pro.
            comp_refund = pki.sign_jws(
                {
                    "notificationUUID": "notif-comp-refund",
                    "notificationType": "REFUND",
                    "signedDate": int(now.timestamp() * 1000),
                    "data": {
                        "bundleId": "com.zacks.tennisalerts",
                        "environment": "Sandbox",
                        "signedTransactionInfo": pki.sign_jws(
                            {
                                "transactionId": "tx-attacker-2",
                                "originalTransactionId": "orig-attacker-2",
                                "bundleId": "com.zacks.tennisalerts",
                                "productId": IOS_PRODUCT_YEARLY,
                                "appAccountToken": victim_comp,
                                "revocationDate": int(now.timestamp() * 1000),
                                "expiresDate": int(
                                    (now + timedelta(days=30)).timestamp() * 1000
                                ),
                                "environment": "Sandbox",
                            }
                        ),
                    },
                }
            )
            res_comp = process_apple_notification_v2(
                conn,
                signed_payload=comp_refund,
                settings=settings,
                now=now,
                trusted_root_fingerprints={pki.root_fingerprint},
            )
            assert res_comp["appliedTier"] is None
            comp_ent = (
                conn.execute(
                    text(
                        "SELECT tier, source FROM zacks_ios.entitlements WHERE user_id = :uid"
                    ),
                    {"uid": victim_comp},
                )
                .mappings()
                .one()
            )
            assert comp_ent["tier"] == "pro" and comp_ent["source"] == "owner_comp"

            # Legitimate: token-only SUBSCRIBED may still grant Pro to unbound free users.
            free_grant = pki.sign_jws(
                {
                    "notificationUUID": "notif-free-grant",
                    "notificationType": "SUBSCRIBED",
                    "signedDate": int(now.timestamp() * 1000),
                    "data": {
                        "bundleId": "com.zacks.tennisalerts",
                        "environment": "Sandbox",
                        "signedTransactionInfo": pki.sign_jws(
                            {
                                "transactionId": "tx-free-1",
                                "originalTransactionId": "orig-free-1",
                                "bundleId": "com.zacks.tennisalerts",
                                "productId": IOS_PRODUCT_YEARLY,
                                "appAccountToken": free_user,
                                "expiresDate": int(
                                    (now + timedelta(days=30)).timestamp() * 1000
                                ),
                                "environment": "Sandbox",
                            }
                        ),
                    },
                }
            )
            res_free = process_apple_notification_v2(
                conn,
                signed_payload=free_grant,
                settings=settings,
                now=now,
                trusted_root_fingerprints={pki.root_fingerprint},
            )
            assert res_free["appliedTier"] == "pro"
            free_ent = (
                conn.execute(
                    text(
                        """
                        SELECT tier, original_transaction_id
                        FROM zacks_ios.entitlements WHERE user_id = :uid
                        """
                    ),
                    {"uid": free_user},
                )
                .mappings()
                .one()
            )
            assert free_ent["tier"] == "pro"
            assert free_ent["original_transaction_id"] == "orig-free-1"
    finally:
        engine.dispose()
        host_database.reset_engine_for_test()
        ios_database.reset_ios_schema_cache_for_test()
