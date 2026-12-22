"""Tests for shared iOS/Web admin workspace services, RBAC, and Web /admin console asset."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from wechat_airflow.host_core import database as host_database
from wechat_airflow.ios_core import database as ios_database
from wechat_airflow.ios_core.admin_service import (
    approve_admin_request,
    get_ios_admin_overview,
    list_admin_ios_users,
    list_admin_reports,
    list_admin_requests,
    reject_admin_request,
    resolve_admin_report,
    set_admin_comp_pro,
    update_admin_request_status,
)
from wechat_airflow.ios_core.auth_service import is_ios_admin, load_user_profile, require_ios_admin
from wechat_airflow.ios_core.demand_service import (
    create_venue_request,
    report_content,
    submit_private_note,
)
from wechat_airflow.ios_core.schema import IOS_SCHEMA_STATEMENTS
from wechat_airflow.ios_core.subscriptions_service import create_subscription


def test_admin_table_and_web_admin_console_asset_exist() -> None:
    schema = "\n".join(IOS_SCHEMA_STATEMENTS)
    assert "CREATE TABLE IF NOT EXISTS zacks_ios.admin_users" in schema

    root = Path(__file__).resolve().parents[1]
    admin_html = (root / "webapp/public/admin/index.html").read_text(encoding="utf-8")
    assert "/api/admin/ios/overview" in admin_html
    assert "/api/admin/ios/requests" in admin_html
    assert "/api/admin/ios/reports" in admin_html
    assert "/api/admin/ios/users" in admin_html

    admin_src = (root / "src/wechat_airflow/ios_core/admin_service.py").read_text(encoding="utf-8")
    assert "clamp_subscriptions_for_free_tier" in admin_src


def test_admin_comp_revoke_invokes_free_tier_clamp(monkeypatch: pytest.MonkeyPatch) -> None:
    """Revoke must clamp like ASSN/verify downgrade so Pro-scale rules cannot keep matching."""
    uid = "00000000-0000-0000-0000-000000111111"
    now = datetime(2026, 12, 22, 11, 0, tzinfo=UTC)
    clamp_calls: list[tuple[str, datetime]] = []

    class _Result:
        def __init__(self, rows: list[dict] | None = None) -> None:
            self._rows = rows or []

        def mappings(self) -> "_Result":
            return self

        def all(self) -> list[dict]:
            return list(self._rows)

        def first(self) -> dict | None:
            return self._rows[0] if self._rows else None

    class _Conn:
        def execute(self, statement: object, params: dict | None = None) -> _Result:
            sql = str(statement)
            params = params or {}
            if "FROM zacks_ios.users" in sql and "RIGHT(UPPER(id), 6)" in sql:
                return _Result([{"id": uid}])
            if "FROM zacks_ios.entitlements" in sql and "SELECT tier, source" in sql:
                return _Result(
                    [
                        {
                            "tier": "pro",
                            "source": "owner_comp",
                            "expires_at": now + timedelta(days=30),
                            "grace_period_expires_at": None,
                        }
                    ]
                )
            if "UPDATE zacks_ios.entitlements" in sql and "tier = 'free'" in sql:
                return _Result()
            raise AssertionError(f"unexpected SQL in revoke clamp test: {sql}")

    monkeypatch.setattr(
        "wechat_airflow.ios_core.admin_service.clamp_subscriptions_for_free_tier",
        lambda connection, user_id, now: clamp_calls.append((user_id, now)) or 3,
    )

    result = set_admin_comp_pro(
        _Conn(),  # type: ignore[arg-type]
        target_user_id="111111",
        action="revoke",
        duration_days=0,
        now=now,
    )
    assert result["tier"] == "free"
    assert clamp_calls == [(uid, now)]


def test_admin_workspace_lifecycle_and_rbac_on_real_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url_raw = os.environ.get("ZACKS_TEST_DATABASE_URL", "")
    if not url_raw:
        pytest.skip("isolated PostgreSQL test URL not supplied")
    url = make_url(url_raw)
    if url.database != "zacks_test" or url.host not in {"localhost", "127.0.0.1", "postgres"}:
        pytest.fail("Refusing destructive test outside isolated zacks_test")

    monkeypatch.setenv("ZACKS_DATABASE_URL", url_raw)
    host_database.reset_engine_for_test()
    ios_database.reset_ios_schema_cache_for_test()
    engine = create_engine(url_raw)
    now = datetime(2026, 12, 12, 14, 0, tzinfo=UTC)

    try:
        with engine.begin() as conn:
            conn.execute(text("DROP SCHEMA IF EXISTS zacks_ios CASCADE"))
        ios_database.ensure_ios_schema(engine)

        with engine.begin() as conn:
            for uid, sub in (
                ("00000000-0000-0000-0000-0000007ec0dc", "sub-owner"),
                ("00000000-0000-0000-0000-000000111111", "sub-regular"),
                ("00000000-0000-0000-0000-000000222222", "sub-paid-iap"),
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

            # Give user 3 an active real Apple IAP subscription to test overwrite protection
            conn.execute(
                text(
                    """
                    UPDATE zacks_ios.entitlements
                    SET tier = 'pro', source = 'apple_iap', expires_at = :exp, updated_at = :now
                    WHERE user_id = '00000000-0000-0000-0000-000000222222'
                    """
                ),
                {"exp": now + timedelta(days=30), "now": now},
            )

            # Grant admin role ONLY to owner account
            conn.execute(
                text(
                    """
                    INSERT INTO zacks_ios.admin_users(user_id, role, granted_by, created_at)
                    VALUES ('00000000-0000-0000-0000-0000007ec0dc', 'owner', 'test', :now)
                    """
                ),
                {"now": now},
            )

            assert is_ios_admin(conn, user_id="00000000-0000-0000-0000-0000007ec0dc") is True
            assert is_ios_admin(conn, user_id="00000000-0000-0000-0000-000000111111") is False

            owner_profile = load_user_profile(
                conn, user_id="00000000-0000-0000-0000-0000007ec0dc", now=now
            )
            regular_profile = load_user_profile(
                conn, user_id="00000000-0000-0000-0000-000000111111", now=now
            )
            assert owner_profile is not None and owner_profile["isAdmin"] is True
            assert regular_profile is not None and regular_profile["isAdmin"] is False

            with pytest.raises(HTTPException) as forb:
                require_ios_admin(conn, user_id="00000000-0000-0000-0000-000000111111")
            assert forb.value.status_code == 403

            # Regular user creates a pending request + private booking notes + another private note
            created = create_venue_request(
                conn,
                user_id="00000000-0000-0000-0000-000000111111",
                payload={
                    "cityName": "苏州",
                    "sportType": "tennis",
                    "venueName": "苏州奥体网球馆",
                    "privateBookingNotes": "小程序：苏州奥体，09:00 放号",
                },
                now=now,
            )
            req_id = created["request"]["id"]
            submit_private_note(
                conn,
                request_id=req_id,
                user_id="00000000-0000-0000-0000-000000111111",
                note_text="补充：有室内场",
                now=now + timedelta(minutes=1),
            )

            # Overview & admin list expose private notes + pending count
            ov = get_ios_admin_overview(conn, now=now)
            assert ov["totalActiveUsers"] == 3
            assert ov["proUsers"] == 1
            assert ov["pendingRequests"] == 1

            pending = list_admin_requests(conn, moderation_filter="pending_review")["items"]
            assert len(pending) == 1
            assert pending[0]["privateBookingNotes"] == "小程序：苏州奥体，09:00 放号"
            assert len(pending[0]["privateNotes"]) == 1

            # Approve + status broadcast
            approve_admin_request(
                conn,
                request_id=req_id,
                normalized_title="苏州奥体中心网球馆",
                status="evaluating",
                update_text="已审核通过",
                now=now + timedelta(minutes=2),
            )
            update_admin_request_status(
                conn,
                request_id=req_id,
                status="developing",
                update_text="正在对接接口",
                now=now + timedelta(minutes=3),
            )

            # File a Guideline 1.2 report and resolve with content removal
            rep = report_content(
                conn,
                target_type="venue_request",
                target_id=req_id,
                reporter_user_id="00000000-0000-0000-0000-000000222222",
                reason="spam_ad",
                detail="ad test",
                now=now + timedelta(minutes=4),
            )
            open_reps = list_admin_reports(conn, status_filter="open")["items"]
            assert len(open_reps) == 1
            assert "苏州奥体中心网球馆" in open_reps[0]["targetTitle"]

            resolve_admin_report(
                conn,
                report_id=rep["id"],
                action="remove_content",
                note="违规已下架",
                now=now + timedelta(minutes=5),
            )
            assert list_admin_reports(conn, status_filter="open")["items"] == []
            rejected = list_admin_requests(conn, moderation_filter="rejected")["items"]
            assert any(r["id"] == req_id for r in rejected)

            # Direct reject helper also works cleanly on another request
            created2 = create_venue_request(
                conn,
                user_id="00000000-0000-0000-0000-000000111111",
                payload={
                    "cityName": "珠海",
                    "sportType": "tennis",
                    "venueName": "横琴国际网球中心",
                },
                now=now + timedelta(minutes=6),
            )
            reject_admin_request(
                conn,
                request_id=created2["request"]["id"],
                reason="测试驳回",
                now=now + timedelta(minutes=7),
            )

            # Comp Pro grant/revoke on regular user + 409 guard on active Apple IAP user
            users = list_admin_ios_users(conn, query="111111", now=now)["users"]
            assert len(users) == 1 and users[0]["tier"] == "free"

            granted = set_admin_comp_pro(
                conn,
                target_user_id="111111",
                action="grant",
                duration_days=30,
                now=now + timedelta(minutes=8),
            )
            assert granted["tier"] == "pro" and granted["source"] == "owner_comp"

            grant_at = now + timedelta(minutes=8)
            regular_uid = "00000000-0000-0000-0000-000000111111"
            # While Pro, seed more free-eligible rules than Free allows plus a Pro-only
            # auto_renew rule. Revoke must clamp these the same way ASSN/verify downgrade does.
            for vid, term in (
                ("szw", "7d"),
                ("tops", "7d"),
                ("dsh", "7d"),
                ("sysh", "pro_ongoing"),
            ):
                create_subscription(
                    conn,
                    user_id=regular_uid,
                    payload={
                        "venueIds": [vid],
                        "startTime": "18:00",
                        "endTime": "21:00",
                        "weekdays": [1, 2, 3, 4, 5, 6, 7],
                        "termCode": term,
                    },
                    now=grant_at,
                )

            revoked = set_admin_comp_pro(
                conn,
                target_user_id="111111",
                action="revoke",
                duration_days=0,
                now=now + timedelta(minutes=9),
            )
            assert revoked["tier"] == "free"
            paused = list(
                conn.execute(
                    text(
                        """
                        SELECT auto_renew
                        FROM zacks_ios.subscriptions
                        WHERE user_id = :uid AND active = true AND paused_by_downgrade = true
                        ORDER BY created_at DESC
                        """
                    ),
                    {"uid": regular_uid},
                ).mappings()
            )
            assert len(paused) == 2
            assert any(bool(row["auto_renew"]) for row in paused)
            assert any(not bool(row["auto_renew"]) for row in paused)
            still_active = int(
                conn.execute(
                    text(
                        """
                        SELECT count(*)
                        FROM zacks_ios.subscriptions
                        WHERE user_id = :uid
                          AND active = true
                          AND paused_by_downgrade = false
                          AND active_until > :now
                        """
                    ),
                    {"uid": regular_uid, "now": now + timedelta(minutes=9)},
                ).scalar_one()
            )
            assert still_active == 2

            with pytest.raises(HTTPException) as iap_guard:
                set_admin_comp_pro(
                    conn,
                    target_user_id="222222",
                    action="revoke",
                    duration_days=0,
                    now=now + timedelta(minutes=10),
                )
            assert iap_guard.value.status_code == 409
    finally:
        engine.dispose()
        host_database.reset_engine_for_test()
        ios_database.reset_ios_schema_cache_for_test()
