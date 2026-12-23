"""Postgres: owner_comp clock expiry must clamp free-tier excess rules."""

from __future__ import annotations

import os
import uuid
from datetime import timedelta

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from wechat_airflow.host_core import database as host_database
from wechat_airflow.host_core.domain import SlotObservation, VenueObservation, utc_now
from wechat_airflow.ios_core import database as ios_database
from wechat_airflow.ios_core.admin_service import set_admin_comp_pro
from wechat_airflow.ios_core.auth_service import sign_in_with_apple
from wechat_airflow.ios_core.matching import enqueue_ios_pushes
from wechat_airflow.ios_core.settings import IosSettings
from wechat_airflow.ios_core.subscriptions_service import (
    create_subscription,
    effective_tier,
    register_push_device,
)


class _StubAppleAuth:
    def verify_identity_token(
        self,
        identity_token: str,
        *,
        raw_nonce: str | None,
        now,
    ):
        from wechat_airflow.ios_core.apple_auth import VerifiedAppleIdentity

        return VerifiedAppleIdentity(subject="clock-expiry-sub", is_private_email=True)

    def exchange_authorization_code(self, authorization_code: str, *, now) -> str | None:
        return None

    def revoke_refresh_token(self, refresh_token: str, *, now) -> None:
        return None


def test_owner_comp_clock_expiry_clamps_excess_before_matching(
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
        device_id = str(uuid.uuid4())

        with host_database.transaction(engine) as conn:
            auth = sign_in_with_apple(
                conn,
                identity_token="stub",
                raw_nonce=None,
                authorization_code=None,
                device_id=device_id,
                settings=settings,
                apple_client=_StubAppleAuth(),
                now=now,
            )
            user_id = auth["user"]["userId"]
            register_push_device(
                conn,
                user_id=user_id,
                device_id=device_id,
                payload={"apnsToken": "a" * 64, "apnsEnvironment": "sandbox"},
                now=now,
            )

            # Short comp window; longer free-eligible rules so rules outlive the grant.
            set_admin_comp_pro(
                conn,
                target_user_id=user_id,
                action="grant",
                duration_days=1,
                now=now,
            )

            for vid in ("szw", "tops", "dsh"):
                create_subscription(
                    conn,
                    user_id=user_id,
                    payload={
                        "venueIds": [vid],
                        "startTime": "18:00",
                        "endTime": "21:00",
                        "weekdays": [1, 2, 3, 4, 5, 6, 7],
                        "termCode": "14d",
                    },
                    now=now,
                )

            active_before = int(
                conn.execute(
                    text(
                        """
                        SELECT count(*) FROM zacks_ios.subscriptions
                        WHERE user_id=:u AND active=true AND paused_by_downgrade=false
                        """
                    ),
                    {"u": user_id},
                ).scalar_one()
            )
            assert active_before == 3

            # Finite owner_comp window ends with no admin revoke and no ASSN.
            after = now + timedelta(days=2)
            assert effective_tier(conn, user_id, after) == "free"
            paused = int(
                conn.execute(
                    text(
                        """
                        SELECT count(*) FROM zacks_ios.subscriptions
                        WHERE user_id=:u AND paused_by_downgrade=true
                        """
                    ),
                    {"u": user_id},
                ).scalar_one()
            )
            assert paused == 1  # FREE_MAX=2 keeps two free-eligible rules

            ent = (
                conn.execute(
                    text(
                        "SELECT tier, source FROM zacks_ios.entitlements WHERE user_id=:u"
                    ),
                    {"u": user_id},
                )
                .mappings()
                .one()
            )
            assert ent["tier"] == "free" and ent["source"] == "none"

            from wechat_airflow.host_core.domain import SHANGHAI

            tomorrow = after.astimezone(SHANGHAI).date() + timedelta(days=1)
            for vid, court in (("szw", "1号场"), ("tops", "1号场"), ("dsh", "1号场")):
                obs = VenueObservation(
                    venue_id=vid,
                    venue_name=vid,
                    observation_scope="day-1",
                    healthy=True,
                    checked_at=after,
                    error=None,
                    slots=(SlotObservation(tomorrow, court, "19:00", "20:00"),),
                )
                conn.execute(
                    text(
                        """
                        INSERT INTO zacks.observed_slots(
                            event_key, venue_id, court_name, booking_date, start_time, end_time,
                            first_observed_at, last_observed_at
                        )
                        VALUES (:k, :vid, :court, :d, '19:00', '20:00', :now, :now)
                        ON CONFLICT DO NOTHING
                        """
                    ),
                    {
                        "k": f"{vid}:{tomorrow.isoformat()}:{court}:19:00-20:00",
                        "vid": vid,
                        "court": court,
                        "d": tomorrow,
                        "now": after,
                    },
                )
                enqueue_ios_pushes(conn, obs, after)

            pending = int(
                conn.execute(
                    text(
                        """
                        SELECT count(*) FROM zacks_ios.push_outbox
                        WHERE user_id=:u AND status='pending' AND kind='court_alert'
                        """
                    ),
                    {"u": user_id},
                ).scalar_one()
            )
            # Two kept free rules × one device; excess paused → exactly 2 pending.
            assert pending == 2
    finally:
        engine.dispose()
        host_database.reset_engine_for_test()
        ios_database.reset_ios_schema_cache_for_test()
