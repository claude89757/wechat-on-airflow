"""Unit and optional PostgreSQL integration tests for APNs push worker and M2 lifecycle."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from wechat_airflow.host_core import database as host_database
from wechat_airflow.host_core.domain import SHANGHAI, SlotObservation, VenueObservation, utc_now
from wechat_airflow.host_core.settings import HostCoreSettings
from wechat_airflow.ios_core import database as ios_database
from wechat_airflow.ios_core.apns import (
    ApnsDeliveryResult,
    ApnsTokenProvider,
    _parse_curl_http_output,
    build_apns_headers,
    build_apns_payload,
    classify_apns_http_response,
)
from wechat_airflow.ios_core.apple_auth import VerifiedAppleIdentity
from wechat_airflow.ios_core.auth_service import (
    delete_account,
    logout_device,
    rotate_refresh_token,
    sign_in_with_apple,
)
from wechat_airflow.ios_core.matching import enqueue_ios_pushes
from wechat_airflow.ios_core.push_worker import (
    aggregate_court_alert_rows,
    is_indoor_court_row,
    is_within_quiet_hours,
    next_quiet_hours_end,
    run_push_cycle,
)
from wechat_airflow.ios_core.settings import IosSettings
from wechat_airflow.ios_core.subscriptions_service import (
    _format_alert_history_entry,
    create_subscription,
    enqueue_self_test_push,
    register_push_device,
    update_date_pauses,
)


def _ephemeral_p8_pem() -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def test_quiet_hours_handles_overnight_and_same_day_windows() -> None:
    assert is_within_quiet_hours(23, 23, 7) is True
    assert is_within_quiet_hours(0, 23, 7) is True
    assert is_within_quiet_hours(6, 23, 7) is True
    assert is_within_quiet_hours(7, 23, 7) is False
    assert is_within_quiet_hours(14, 23, 7) is False

    assert is_within_quiet_hours(13, 13, 15) is True
    assert is_within_quiet_hours(15, 13, 15) is False
    assert is_within_quiet_hours(12, None, None) is False

    late_night = datetime(2026, 12, 11, 23, 30, tzinfo=SHANGHAI)
    assert next_quiet_hours_end(late_night, 7) == datetime(2026, 12, 12, 7, 0, tzinfo=SHANGHAI)
    early_morning = datetime(2026, 12, 12, 2, 15, tzinfo=SHANGHAI)
    assert next_quiet_hours_end(early_morning, 7) == datetime(2026, 12, 12, 7, 0, tzinfo=SHANGHAI)


def test_aggregate_court_alert_rows_merges_single_and_multi_venue_slots() -> None:
    single_rows = [
        {
            "venue_id": "szw",
            "booking_date": date(2026, 12, 12),
            "payload_json": {
                "venueId": "szw",
                "venueName": "深圳湾",
                "courtName": "1号场",
                "bookingDate": "2026-12-12",
                "startTime": "19:00",
                "endTime": "20:00",
                "miniProgramName": "未来荟",
                "miniProgramLink": "#小程序://未来荟/XL8wsbG5boBuZSl",
            },
        },
        {
            "venue_id": "szw",
            "booking_date": date(2026, 12, 12),
            "payload_json": {
                "venueId": "szw",
                "venueName": "深圳湾",
                "courtName": "3号场",
                "bookingDate": "2026-12-12",
                "startTime": "20:00",
                "endTime": "21:00",
                "miniProgramName": "未来荟",
                "miniProgramLink": "#小程序://未来荟/XL8wsbG5boBuZSl",
            },
        },
    ]
    title, body, collapse_id, venue_id, mini_name, mini_link = aggregate_court_alert_rows(
        single_rows
    )
    assert title == "深圳湾 · 12-12 周六 有空场"
    assert body == "19:00-20:00 1号场、20:00-21:00 3号场"
    assert "复制" not in body
    assert collapse_id == "court:2026-12-12:szw"
    assert venue_id == "szw"
    assert mini_name == "未来荟"
    assert mini_link == "#小程序://未来荟/XL8wsbG5boBuZSl"

    multi_rows = single_rows + [
        {
            "venue_id": "tops",
            "booking_date": date(2026, 12, 12),
            "payload_json": {
                "venueId": "tops",
                "venueName": "TOPS 科技园",
                "courtName": "2号场",
                "bookingDate": "2026-12-12",
                "startTime": "18:00",
                "endTime": "19:00",
            },
        },
        {
            "venue_id": "tops",
            "booking_date": date(2026, 12, 12),
            "payload_json": {
                "venueId": "tops",
                "venueName": "TOPS 科技园",
                "courtName": "4号场",
                "bookingDate": "2026-12-12",
                "startTime": "21:00",
                "endTime": "22:00",
            },
        },
    ]
    title2, body2, collapse_id2, _, _, _ = aggregate_court_alert_rows(multi_rows)
    assert title2 == "深圳湾等 2 家球场 · 12-12 周六 有空场"
    assert "等共 4 个空位" in body2
    assert "复制" not in body2
    assert collapse_id2 == "court:2026-12-12:multi"

    # Overlapping subscriptions matching the same event_key must deduplicate in push body.
    dup_rows = [
        {**single_rows[0], "event_key": "szw:2026-12-12:1号场:19:00-20:00"},
        {**single_rows[0], "event_key": "szw:2026-12-12:1号场:19:00-20:00"},
    ]
    _, dup_body, _, _, _, _ = aggregate_court_alert_rows(dup_rows)
    assert dup_body.count("19:00-20:00 1号场") == 1

    # Indoor / covered courts bypass rain suppression; outdoor courts (even at multi-surface clubs) do not.
    assert (
        is_indoor_court_row({"venue_id": "dsh", "payload_json": {"courtName": "2号风雨场"}}) is True
    )
    assert (
        is_indoor_court_row({"venue_id": "fsb", "payload_json": {"courtName": "1号气膜室内场"}})
        is True
    )
    assert (
        is_indoor_court_row({"venue_id": "fsb", "payload_json": {"courtName": "1号室外场"}})
        is False
    )
    assert (
        is_indoor_court_row({"venue_id": "dsh", "payload_json": {"courtName": "网球场4"}}) is False
    )

    # Alert history synthesizes readable title/body for both single-venue and multi-venue batches.
    hist_title, hist_body = _format_alert_history_entry(
        "dsh",
        "2026-12-12",
        [
            {
                "venueId": "dsh",
                "venueName": "大沙河国际网球中心",
                "courtName": "2号风雨场",
                "startTime": "19:00",
                "endTime": "20:00",
            }
        ],
    )
    assert hist_title == "大沙河国际网球中心 · 12-12 周六 有空场"
    assert "19:00-20:00 2号风雨场" in hist_body

    multi_title, multi_body = _format_alert_history_entry(
        "dsh",
        "2026-12-12",
        [
            {
                "venueId": "dsh",
                "venueName": "大沙河",
                "courtName": "2号风雨场",
                "startTime": "19:00",
                "endTime": "20:00",
            },
            {
                "venueId": "szw",
                "venueName": "深圳湾",
                "courtName": "1号场",
                "startTime": "20:00",
                "endTime": "21:00",
            },
        ],
    )
    assert multi_title == "大沙河等 2 家球场 · 12-12 周六 有空场"
    assert "大沙河 19:00-20:00 2号风雨场" in multi_body
    assert "深圳湾 20:00-21:00 1号场" in multi_body


def test_apns_payload_headers_response_classification_and_token_cache() -> None:
    pro_payload = build_apns_payload(
        title="深圳湾 · 12-12 有空场",
        body="19:00-20:00 1号场",
        booking_date="2026-12-12",
        venue_id="szw",
        sound_preference="tennis_pop",
        time_sensitive=True,
        mini_program_name="未来荟",
        mini_program_link="#小程序://未来荟/abc",
    )
    assert pro_payload["aps"]["sound"] == "tennis_pop.caf"
    assert pro_payload["aps"]["interruption-level"] == "time-sensitive"
    assert pro_payload["aps"]["category"] == "COURT_ALERT"
    assert pro_payload["aps"]["thread-id"] == "day:2026-12-12"

    free_payload = build_apns_payload(
        title="深圳湾 · 12-12 有空场",
        body="19:00-20:00 1号场",
        booking_date="2026-12-12",
        venue_id="szw",
        sound_preference="default",
        time_sensitive=False,
    )
    assert free_payload["aps"]["sound"] == "default"
    assert free_payload["aps"]["interruption-level"] == "active"

    headers = build_apns_headers(
        bundle_id="com.zacks.tennisalerts",
        bearer_jwt="jwt.token.here",
        collapse_id="court:2026-12-12:szw",
        expiration_epoch=1797000000,
    )
    assert headers["apns-topic"] == "com.zacks.tennisalerts"
    assert headers["apns-push-type"] == "alert"
    assert headers["apns-priority"] == "10"

    ok = _parse_curl_http_output("HTTP/2 200 \r\napns-id: 1111-2222\r\n\r\n")
    assert ok.status_code == 200 and ok.apns_id == "1111-2222" and not ok.uncertain

    # Proxy CONNECT and HTTP 100 interim headers must not shadow the real APNs status.
    proxy_gone = _parse_curl_http_output(
        'HTTP/1.1 200 Connection established\r\n\r\nHTTP/2 410 \r\n\r\n{"reason":"Unregistered"}'
    )
    assert proxy_gone.status_code == 410 and proxy_gone.invalid_token is True

    continue_ok = _parse_curl_http_output(
        "HTTP/2 100 \r\n\r\nHTTP/2 200 \r\napns-id: 3333-4444\r\n\r\n"
    )
    assert continue_ok.status_code == 200 and continue_ok.apns_id == "3333-4444"

    # Collapse IDs must respect Apple's 64-byte UTF-8 ceiling and strip CRLF control chars.
    sanitized_headers = build_apns_headers(
        bundle_id="com.zacks.tennisalerts\r\nInjected: bad",
        bearer_jwt="jwt.token\nline2",
        collapse_id="深圳网球" * 20,
        expiration_epoch=1797000000,
    )
    assert (
        "\r" not in sanitized_headers["apns-topic"] and "\n" not in sanitized_headers["apns-topic"]
    )
    assert "\n" not in sanitized_headers["authorization"]
    assert len(sanitized_headers["apns-collapse-id"].encode("utf-8")) <= 64

    gone = classify_apns_http_response(410, None, '{"reason":"Unregistered"}')
    assert gone.invalid_token is True and gone.retryable is False

    throttled = classify_apns_http_response(429, None, '{"reason":"TooManyRequests"}')
    assert throttled.retryable is True and throttled.invalid_token is False

    malformed = _parse_curl_http_output("not-http")
    assert malformed.uncertain is True

    # APNs ES256 provider JWT caches for 45 minutes and rotates after.
    now = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
    settings = IosSettings(
        bundle_id="com.zacks.tennisalerts",
        apple_team_id="TEAM123456",
        apple_siwa_key_id=None,
        apple_siwa_private_key_pem=None,
        apple_apns_key_id="APNSKEY123",
        apple_apns_private_key_pem=_ephemeral_p8_pem(),
        access_jwt_secret="s",
        refresh_token_pepper="p",
        apple_refresh_fernet_key=Fernet.generate_key().decode(),
        access_token_ttl_seconds=900,
        refresh_token_ttl_days=90,
        refresh_grace_seconds=30,
        deployment_commit="a" * 40,
    )
    provider = ApnsTokenProvider(settings)
    t1 = provider.token(now)
    t2 = provider.token(now + timedelta(minutes=20))
    t3 = provider.token(now + timedelta(minutes=50))
    assert t1 == t2
    assert t3 != t1


class _FakeAppleAuthClient:
    def __init__(self, subject: str = "apple-sub-pg-test") -> None:
        self.subject = subject
        self.revoked_tokens: list[str] = []

    def verify_identity_token(
        self,
        identity_token: str,
        *,
        raw_nonce: str | None,
        now: datetime,
    ) -> VerifiedAppleIdentity:
        return VerifiedAppleIdentity(subject=self.subject, is_private_email=True)

    def exchange_authorization_code(self, authorization_code: str, *, now: datetime) -> str | None:
        return f"apple-refresh:{authorization_code}"

    def revoke_refresh_token(self, refresh_token: str, *, now: datetime) -> None:
        self.revoked_tokens.append(refresh_token)


class _RecordingApnsTransport:
    def __init__(self, response: ApnsDeliveryResult) -> None:
        self.response = response
        self.sent: list[dict[str, Any]] = []

    def send(
        self,
        *,
        device_token: str,
        environment: str,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> ApnsDeliveryResult:
        self.sent.append(
            {
                "device_token": device_token,
                "environment": environment,
                "headers": headers,
                "payload": payload,
            }
        )
        return self.response


def test_outbox_rematch_reopens_terminal_unsubmitted_statuses() -> None:
    """Stale scrape / weather / quota cancels must rematch when the slot returns."""
    from pathlib import Path

    matching_src = (
        Path(__file__).resolve().parents[1] / "src/wechat_airflow/ios_core/matching.py"
    ).read_text(encoding="utf-8")
    assert "submitted_at IS NULL" in matching_src
    for status in (
        "cancelled_paused",
        "expired",
        "cancelled_weather",
        "cancelled_quota",
        "cancelled_quiet_hours",
        "cancelled_downgrade",
        "cancelled_device_revoked",
        "failed_permanent",
    ):
        assert f"'{status}'" in matching_src
    # Never reopen a successfully submitted alert via ON CONFLICT rematch.
    assert (
        "status = 'submitted'" not in matching_src.split("ON CONFLICT")[1].split("RETURNING id")[0]
    )


def test_register_push_device_revokes_stale_rows_sharing_apns_token() -> None:
    """Same APNs token under a new device_id must not keep the old row active."""
    from pathlib import Path

    service_src = (
        Path(__file__).resolve().parents[1] / "src/wechat_airflow/ios_core/subscriptions_service.py"
    ).read_text(encoding="utf-8")
    assert "WHERE apns_token = :apns_token" in service_src
    assert "AND device_id <> :device_id" in service_src
    assert "AND revoked_at IS NULL" in service_src
    register_fn = service_src.split("def register_push_device(", 1)[1].split(
        "\ndef update_preferences(", 1
    )[0]
    assert "UPDATE zacks_ios.push_devices" in register_fn
    assert "revoked_at = COALESCE(revoked_at, :now)" in register_fn


def test_m2_end_to_end_lifecycle_on_real_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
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
        p8 = _ephemeral_p8_pem()
        settings = IosSettings(
            bundle_id="com.zacks.tennisalerts",
            apple_team_id="TEAM123456",
            apple_siwa_key_id="SIWAKEY123",
            apple_siwa_private_key_pem=p8,
            apple_apns_key_id="APNSKEY123",
            apple_apns_private_key_pem=p8,
            access_jwt_secret="test-access-secret",
            refresh_token_pepper="test-refresh-pepper",
            apple_refresh_fernet_key=Fernet.generate_key().decode(),
            access_token_ttl_seconds=900,
            refresh_token_ttl_days=90,
            refresh_grace_seconds=30,
            deployment_commit="a" * 40,
        )
        host_settings = HostCoreSettings(
            deployment_commit="a" * 40,
            observation_mode="host",
            delivery_owner="airflow_host",
            wechat_gate_source="airflow_host",
            edge_token="e",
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
        )
        apple_client = _FakeAppleAuthClient()
        device_id = str(uuid.uuid4())

        # 1. Sign in with Apple + refresh rotation grace window.
        with host_database.transaction(engine) as conn:
            auth = sign_in_with_apple(
                conn,
                identity_token="stub.id.token",
                raw_nonce="nonce-1",
                authorization_code="code-1",
                device_id=device_id,
                settings=settings,
                apple_client=apple_client,
                now=now,
            )
            user_id = auth["user"]["userId"]
            r1 = auth["refreshToken"]
            rotated = rotate_refresh_token(
                conn,
                refresh_token=r1,
                device_id=device_id,
                settings=settings,
                now=now + timedelta(seconds=5),
            )
            # Reusing r1 within 30s grace window succeeds (App + Widget race safe).
            grace_ok = rotate_refresh_token(
                conn,
                refresh_token=r1,
                device_id=device_id,
                settings=settings,
                now=now + timedelta(seconds=15),
            )
            assert grace_ok["accessToken"]

            # Cross-device hijacking attempt must fail with 403.
            other_device = str(uuid.uuid4())
            with pytest.raises(Exception) as hijack_err:
                register_push_device(
                    conn,
                    user_id=user_id,
                    device_id=device_id,
                    payload={
                        "deviceId": other_device,
                        "apnsToken": "b" * 64,
                        "apnsEnvironment": "sandbox",
                    },
                    now=now,
                )
            assert "不匹配" in str(hijack_err.value)

            # 2. Register APNs device + create 2 Free subscriptions + reject 3rd.
            register_push_device(
                conn,
                user_id=user_id,
                device_id=device_id,
                payload={"apnsToken": "a" * 64, "apnsEnvironment": "sandbox"},
                now=now,
            )
            create_subscription(
                conn,
                user_id=user_id,
                payload={
                    "venueIds": ["szw"],
                    "startTime": "18:00",
                    "endTime": "21:00",
                    "weekdays": [1, 2, 3, 4, 5, 6, 7],
                    "termCode": "7d",
                },
                now=now,
            )
            create_subscription(
                conn,
                user_id=user_id,
                payload={
                    "venueIds": ["tops"],
                    "startTime": "18:00",
                    "endTime": "21:00",
                    "weekdays": [1, 2, 3, 4, 5, 6, 7],
                    "termCode": "14d",
                },
                now=now,
            )
            with pytest.raises(Exception) as exc_info:
                create_subscription(
                    conn,
                    user_id=user_id,
                    payload={
                        "venueIds": ["dsh"],
                        "startTime": "18:00",
                        "endTime": "21:00",
                        "weekdays": [1, 2, 3, 4, 5, 6, 7],
                        "termCode": "7d",
                    },
                    now=now,
                )
            assert "最多同时启用 2 条" in str(exc_info.value)

            # 3. Enqueue self-test push and verify 30s cooldown.
            test_push = enqueue_self_test_push(conn, user_id=user_id, device_id=device_id, now=now)
            assert test_push["queued"] is True
            with pytest.raises(Exception) as rate_err:
                enqueue_self_test_push(
                    conn, user_id=user_id, device_id=device_id, now=now + timedelta(seconds=10)
                )
            assert "30 秒" in str(rate_err.value)

            # 4. Simulate natural observation matching & enable push switch.
            tomorrow = now.astimezone(SHANGHAI).date() + timedelta(days=1)
            obs = VenueObservation(
                venue_id="szw",
                venue_name="深圳湾",
                observation_scope="day-1",
                healthy=True,
                checked_at=now,
                error=None,
                slots=(SlotObservation(tomorrow, "1号场", "19:00", "20:00"),),
            )
            slot_key = f"szw:{tomorrow.isoformat()}:1号场:19:00-20:00"
            conn.execute(
                text(
                    """
                    INSERT INTO zacks.observed_slots(
                        event_key, venue_id, court_name, booking_date, start_time, end_time,
                        first_observed_at, last_observed_at
                    )
                    VALUES (:k, 'szw', '1号场', :d, '19:00', '20:00', :now, :now)
                    """
                ),
                {"k": slot_key, "d": tomorrow, "now": now},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO zacks.current_availability(observation_key, event_key, last_seen_at)
                    VALUES ('szw:day-1', :k, :now)
                    """
                ),
                {"k": slot_key, "now": now},
            )
            enqueued = enqueue_ios_pushes(conn, obs, now)
            assert enqueued == 1
            conn.execute(
                text(
                    "UPDATE zacks_ios.runtime_control SET push_enabled = true WHERE singleton = true"
                )
            )
            # Pause tomorrow, verify pending court_alert cancelled; then resume and re-enqueue!
            pause_res = update_date_pauses(
                conn, user_id=user_id, action="pause", raw_dates=[tomorrow.isoformat()], now=now
            )
            assert tomorrow.isoformat() in pause_res["changedDates"]
            resume_res = update_date_pauses(
                conn, user_id=user_id, action="resume", raw_dates=[tomorrow.isoformat()], now=now
            )
            assert tomorrow.isoformat() in resume_res["changedDates"]
            re_enqueued = enqueue_ios_pushes(conn, obs, now + timedelta(seconds=2))
            assert re_enqueued == 1

            # Temporary freshness miss marks the outbox expired; a later healthy
            # observation for the same event_key must rematch (not silently drop).
            conn.execute(
                text(
                    """
                    UPDATE zacks_ios.push_outbox
                    SET status = 'expired', updated_at = :now
                    WHERE event_key = :event_key
                    """
                ),
                {"now": now, "event_key": slot_key},
            )
            expired_rematch = enqueue_ios_pushes(conn, obs, now + timedelta(seconds=4))
            assert expired_rematch == 1
            rematch_status = conn.execute(
                text(
                    """
                    SELECT status FROM zacks_ios.push_outbox
                    WHERE event_key = :event_key
                    """
                ),
                {"event_key": slot_key},
            ).scalar_one()
            assert rematch_status == "pending"

            # Re-pause so step 5 still tests self-test push cleanly.
            update_date_pauses(
                conn, user_id=user_id, action="pause", raw_dates=[tomorrow.isoformat()], now=now
            )
            _ = rotated

        # 5. Push worker delivers self-test push cleanly via mock transport.
        transport = _RecordingApnsTransport(
            ApnsDeliveryResult(
                status_code=200,
                apns_id="apns-test-id-1",
                reason=None,
                retryable=False,
                invalid_token=False,
                uncertain=False,
            )
        )
        counts = run_push_cycle(
            "test-push-worker",
            settings,
            host_settings,
            transport=transport,
            now=now + timedelta(seconds=1),
        )
        assert counts["submitted"] == 1
        assert len(transport.sent) == 1
        assert transport.sent[0]["environment"] == "sandbox"

        # 6. Reinstall under a new device_id with the same APNs token must revoke
        # the previous device row so stale matching cannot keep sending.
        reinstall_device = str(uuid.uuid4())
        with host_database.transaction(engine) as conn:
            register_push_device(
                conn,
                user_id=user_id,
                device_id=reinstall_device,
                payload={"apnsToken": "a" * 64, "apnsEnvironment": "sandbox"},
                now=now + timedelta(seconds=5),
            )
            stale = conn.execute(
                text(
                    """
                    SELECT revoked_at IS NOT NULL AS revoked
                    FROM zacks_ios.push_devices
                    WHERE device_id = :device_id
                    """
                ),
                {"device_id": device_id},
            ).scalar_one()
            assert stale is True

        # 7. Logout device + delete account revokes Apple refresh token & anonymizes user.
        with host_database.transaction(engine) as conn:
            logout_device(conn, user_id=user_id, device_id=reinstall_device, now=now)
            deleted = delete_account(
                conn,
                user_id=user_id,
                authorization_code=None,
                settings=settings,
                apple_client=apple_client,
                now=now + timedelta(seconds=2),
            )
            assert deleted["appleTokenRevoked"] is True
            assert apple_client.revoked_tokens == ["apple-refresh:code-1"]
    finally:
        engine.dispose()
        host_database.reset_engine_for_test()
        ios_database.reset_ios_schema_cache_for_test()
