"""Unit and PostgreSQL integration tests for extended tennis sounds and multi-city demand board."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from wechat_airflow.host_core import database as host_database
from wechat_airflow.ios_core import database as ios_database
from wechat_airflow.ios_core.apns import (
    DEFAULT_SOUND_PREFERENCE,
    VALID_SOUND_PREFERENCES,
    build_apns_payload,
    device_supports_extended_sounds,
    resolve_apns_sound,
)
from wechat_airflow.ios_core.auth_service import delete_account
from wechat_airflow.ios_core.demand_service import (
    INITIAL_SEED_REQUESTS,
    admin_approve_request,
    admin_merge_request,
    admin_update_request_status,
    block_user,
    build_catalog_payload,
    create_venue_request,
    find_similar_requests,
    get_venue_request_detail,
    list_venue_requests,
    normalize_city,
    normalize_sport,
    report_content,
    resolve_active_catalog_entry,
    submit_private_note,
    toggle_request_tag,
    toggle_request_vote,
)
from wechat_airflow.ios_core.schema import IOS_SCHEMA_STATEMENTS
from wechat_airflow.ios_core.settings import IosSettings


def test_extended_sound_catalog_and_build3_fallback() -> None:
    assert DEFAULT_SOUND_PREFERENCE == "pure_rally"
    expected_custom = {
        "pure_rally",
        "wimbledon_strike",
        "court_bounce",
        "ace_chime",
        "clay_marimba",
        "usopen_pulse",
        "tennis_pop",
    }
    assert expected_custom.issubset(VALID_SOUND_PREFERENCES)
    assert "default" in VALID_SOUND_PREFERENCES

    # Build 4+ and 1.1+ devices receive the exact chosen .caf file.
    assert device_supports_extended_sounds("1.0.0 (4)") is True
    assert device_supports_extended_sounds("1.0.0+5") is True
    assert device_supports_extended_sounds("1.1.0") is True
    assert device_supports_extended_sounds(None) is True
    for key in expected_custom:
        payload = build_apns_payload(
            title="t",
            body="b",
            booking_date="2026-12-13",
            venue_id="dsh",
            sound_preference=key,
            time_sensitive=False,
            device_app_version="1.0.0 (4)",
        )
        assert payload["aps"]["sound"] == f"{key}.caf"

    # Build 1–3 binaries (e.g. Build 3 in App Store Review) only bundled `tennis_pop.caf`.
    assert device_supports_extended_sounds("1.0.0") is False
    assert device_supports_extended_sounds("1.0.0 (3)") is False
    assert resolve_apns_sound("pure_rally", device_app_version="1.0.0") == "tennis_pop.caf"
    assert (
        resolve_apns_sound("wimbledon_strike", device_app_version="1.0.0 (3)") == "tennis_pop.caf"
    )
    assert resolve_apns_sound("default", device_app_version="1.0.0") == "default"
    assert resolve_apns_sound("unknown_sound", device_app_version="1.0.0 (4)") == "default"


def test_catalog_and_normalization_rules() -> None:
    sz = resolve_active_catalog_entry(None, None)
    assert sz.city_code == "shenzhen"
    assert sz.sport_type == "tennis"
    assert len(sz.venue_ids()) >= 16

    with pytest.raises(HTTPException) as exc:
        resolve_active_catalog_entry("guangzhou", "tennis")
    assert exc.value.status_code == 400

    assert normalize_city("广州市") == ("guangzhou", "广州")
    assert normalize_city("上海") == ("shanghai", "上海")
    custom_code, custom_name = normalize_city("三亚市")
    assert custom_code.startswith("city_")
    assert custom_name == "三亚"

    assert normalize_sport("pickleball") == ("pickleball", "匹克球")
    with pytest.raises(HTTPException) as sport_exc:
        normalize_sport("curling")
    assert sport_exc.value.status_code == 400


def test_demand_tables_exist_in_isolated_ios_schema() -> None:
    schema = "\n".join(IOS_SCHEMA_STATEMENTS)
    for table in (
        "zacks_ios.venue_requests",
        "zacks_ios.venue_request_votes",
        "zacks_ios.venue_request_tags",
        "zacks_ios.venue_request_notes",
        "zacks_ios.venue_request_comments",
        "zacks_ios.content_reports",
        "zacks_ios.user_blocks",
    ):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in schema
    assert "CREATE TABLE IF NOT EXISTS zacks." not in schema


def _dummy_settings() -> IosSettings:
    return IosSettings(
        bundle_id="com.zacks.tennisalerts",
        apple_team_id=None,
        apple_siwa_key_id=None,
        apple_siwa_private_key_pem=None,
        apple_apns_key_id=None,
        apple_apns_private_key_pem=None,
        access_jwt_secret="test-secret",
        refresh_token_pepper="test-pepper",
        apple_refresh_fernet_key="dGVzdC1mZXJuZXQta2V5LTAxMjM0NTY3ODkwMTIzNDU=",
        access_token_ttl_seconds=900,
        refresh_token_ttl_days=90,
        refresh_grace_seconds=30,
        deployment_commit="a" * 40,
        demand_comments_mode="disabled",
    )


class _NoopAppleClient:
    def verify_identity_token(self, *args: object, **kwargs: object) -> object:
        raise AssertionError("not used")

    def exchange_authorization_code(self, *args: object, **kwargs: object) -> str | None:
        return None

    def revoke_refresh_token(self, *args: object, **kwargs: object) -> None:
        return None


def test_demand_board_full_lifecycle_on_real_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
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
    now = datetime(2026, 12, 12, 13, 0, tzinfo=UTC)

    try:
        with engine.begin() as conn:
            conn.execute(text("DROP SCHEMA IF EXISTS zacks_ios CASCADE"))
        ios_database.ensure_ios_schema(engine)

        with engine.begin() as conn:
            # Create two active users (A and B)
            for uid, sub in (("user-a", "apple-sub-a"), ("user-b", "apple-sub-b")):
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

            # 1. Seed requests present in public catalog & list
            catalog = build_catalog_payload(conn, comments_mode="disabled")
            assert catalog["featureFlags"] == {"commentsMode": "disabled", "commentsEnabled": False}
            assert catalog["demandSummary"]["totalApproved"] == len(INITIAL_SEED_REQUESTS)

            # 2. Pre-moderation: User A submits a request with private booking notes
            created = create_venue_request(
                conn,
                user_id="user-a",
                payload={
                    "cityName": "杭州市",
                    "sportType": "tennis",
                    "venueName": "杭州奥体中心网球中心",
                    "privateBookingNotes": "小程序：浙里办体育，每天 08:00 放号",
                },
                now=now,
            )
            req_id = created["request"]["id"]
            assert created["request"]["moderationStatus"] == "pending_review"
            assert created["request"]["voteCount"] == 1
            assert created["request"]["myVoted"] is True
            assert (
                created["request"]["privateBookingNotes"] == "小程序：浙里办体育，每天 08:00 放号"
            )

            # Guest & User B MUST NOT see pending_review request
            guest_ids = {i["id"] for i in list_venue_requests(conn, user_id=None)["items"]}
            user_b_ids = {i["id"] for i in list_venue_requests(conn, user_id="user-b")["items"]}
            user_a_ids = {i["id"] for i in list_venue_requests(conn, user_id="user-a")["items"]}
            assert req_id not in guest_ids
            assert req_id not in user_b_ids
            assert req_id in user_a_ids

            with pytest.raises(HTTPException) as hidden_exc:
                get_venue_request_detail(conn, request_id=req_id, user_id="user-b")
            assert hidden_exc.value.status_code == 404

            # 3. Admin approves -> visible to User B, but privateBookingNotes MUST remain stripped!
            admin_approve_request(
                conn,
                request_id=req_id,
                normalized_title="杭州奥体中心网球场（小莲花）",
                status="evaluating",
                update_text="已审核通过并进入华东区评估清单",
                now=now + timedelta(minutes=5),
            )
            detail_b = get_venue_request_detail(conn, request_id=req_id, user_id="user-b")[
                "request"
            ]
            assert detail_b["venueName"] == "杭州奥体中心网球场（小莲花）"
            assert detail_b["privateBookingNotes"] is None
            assert detail_b["canBlockSubmitter"] is True

            # 4. Similar search finds it & duplicate exact submit returns 409
            similar = find_similar_requests(
                conn, query="奥体中心", city_name_or_code="杭州", sport_type="tennis"
            )
            assert any(m["id"] == req_id for m in similar)
            with pytest.raises(HTTPException) as dup_exc:
                create_venue_request(
                    conn,
                    user_id="user-b",
                    payload={
                        "cityName": "杭州",
                        "sportType": "tennis",
                        "venueName": "杭州奥体中心网球场（小莲花）",
                    },
                    now=now + timedelta(minutes=6),
                )
            assert dup_exc.value.status_code == 409

            # 5. Voting + Mode A Quick Tags + Private Note
            v1 = toggle_request_vote(
                conn, request_id=req_id, user_id="user-b", now=now + timedelta(minutes=7)
            )
            assert v1 == {"requestId": req_id, "myVoted": True, "voteCount": 2}
            t1 = toggle_request_tag(
                conn,
                request_id=req_id,
                user_id="user-b",
                tag_code="evening",
                now=now + timedelta(minutes=8),
            )
            assert t1["active"] is True
            assert t1["tagCounts"]["evening"] == 1
            assert "evening" in t1["myTags"]

            note = submit_private_note(
                conn,
                request_id=req_id,
                user_id="user-b",
                note_text="补充：周末场很难抢",
                now=now + timedelta(minutes=9),
            )
            assert note["saved"] is True

            # 6. Admin status update appends timeline broadcast
            admin_update_request_status(
                conn,
                request_id=req_id,
                status="developing",
                update_text="已开始适配杭州奥体放号巡检",
                now=now + timedelta(minutes=10),
            )
            updated_detail = get_venue_request_detail(conn, request_id=req_id, user_id="user-a")[
                "request"
            ]
            assert updated_detail["status"] == "developing"
            assert updated_detail["timeline"][0]["text"] == "已开始适配杭州奥体放号巡检"

            # 7. Admin merge combines duplicate votes without double-counting
            dup_req = create_venue_request(
                conn,
                user_id="user-b",
                payload={"cityName": "杭州", "sportType": "tennis", "venueName": "小莲花网球"},
                now=now + timedelta(minutes=11),
            )["request"]["id"]
            merged = admin_merge_request(
                conn,
                source_request_id=dup_req,
                target_request_id=req_id,
                now=now + timedelta(minutes=12),
            )
            assert merged["targetVoteCount"] == 2  # user-a + user-b (no double-count of user-b!)

            # 8. Guideline 1.2 Report + Block immediately hides submitter's content from blocker
            rep = report_content(
                conn,
                target_type="venue_request",
                target_id=req_id,
                reporter_user_id="user-b",
                reason="incorrect_info",
                detail="test report",
                now=now + timedelta(minutes=13),
            )
            assert rep["reported"] is True
            blk = block_user(
                conn,
                blocker_user_id="user-b",
                blocked_user_id="user-a",
                now=now + timedelta(minutes=14),
            )
            assert blk["blocked"] is True
            after_block_ids = {
                i["id"] for i in list_venue_requests(conn, user_id="user-b")["items"]
            }
            assert req_id not in after_block_ids

            # 9. Daily submission rate limit (3/day for user-a: already submitted 1 -> 2 more succeed -> 4th 429)
            create_venue_request(
                conn,
                user_id="user-a",
                payload={"cityName": "成都", "sportType": "tennis", "venueName": "成都川投网球"},
                now=now + timedelta(minutes=15),
            )
            create_venue_request(
                conn,
                user_id="user-a",
                payload={
                    "cityName": "北京",
                    "sportType": "tennis",
                    "venueName": "北京国家网球中心",
                },
                now=now + timedelta(minutes=16),
            )
            with pytest.raises(HTTPException) as rate_exc:
                create_venue_request(
                    conn,
                    user_id="user-a",
                    payload={
                        "cityName": "武汉",
                        "sportType": "tennis",
                        "venueName": "光谷国际网球中心",
                    },
                    now=now + timedelta(minutes=17),
                )
            assert rate_exc.value.status_code == 429

            # 10. Account deletion cleans up votes, tags, blocks, and anonymizes submitter notes
            delete_account(
                conn,
                user_id="user-b",
                authorization_code=None,
                settings=_dummy_settings(),
                apple_client=_NoopAppleClient(),  # type: ignore[arg-type]
                now=now + timedelta(minutes=20),
            )
            remaining_votes = conn.execute(
                text("SELECT vote_count FROM zacks_ios.venue_requests WHERE id = :rid"),
                {"rid": req_id},
            ).scalar_one()
            assert remaining_votes == 1
    finally:
        engine.dispose()
        host_database.reset_engine_for_test()
        ios_database.reset_ios_schema_cache_for_test()
