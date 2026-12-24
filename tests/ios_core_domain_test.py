"""Unit tests for `wechat_airflow.ios_core.domain`."""

from __future__ import annotations

from datetime import datetime

from wechat_airflow.host_core.domain import SHANGHAI, VENUES
from wechat_airflow.ios_core.domain import (
    FREE_DAILY_PUSH_LIMIT,
    FREE_MAX_SUBSCRIPTIONS,
    IOS_PRODUCT_MONTHLY,
    IOS_PRODUCT_QUARTERLY,
    IOS_PRODUCT_YEARLY,
    PRO_DAILY_PUSH_LIMIT,
    PRO_MAX_SUBSCRIPTIONS,
    booking_channel_for_venue,
    parse_mini_program_name,
    resolve_inspection_window,
    resolve_lulu_status,
    subscription_products_payload,
    tier_policy_payload,
)


def test_booking_channel_extracts_mini_program_name_and_handles_unmapped_venue() -> None:
    szw = booking_channel_for_venue("szw")
    assert szw.program_id == "weilaihui"
    assert szw.mini_program_name == "未来荟"
    assert szw.mini_program_link and szw.mini_program_link.startswith("#小程序://未来荟/")
    assert "未来荟" in szw.copy_hint

    fallback = booking_channel_for_venue("fft_qianhai")
    assert fallback.program_id is None
    assert fallback.mini_program_link is None
    assert "搜索该场馆官方小程序" in fallback.copy_hint

    assert parse_mini_program_name("#小程序://i深体/GA0nZbyQSAq9iSa") == "i深体"
    assert parse_mini_program_name("https://example.com") is None
    assert parse_mini_program_name(None) is None

    baoti = booking_channel_for_venue("baoti")
    assert baoti.mini_program_name == "宝安文体通"
    assert baoti.mini_program_link and baoti.mini_program_link.startswith("https://")
    assert "宝安文体通" in baoti.copy_hint

    lhty = booking_channel_for_venue("lhty")
    assert lhty.mini_program_name == "福田文体通"

    # Every active venue must resolve cleanly without raising.
    for venue_id in VENUES:
        channel = booking_channel_for_venue(venue_id)
        assert channel.copy_hint


def test_inspection_window_handles_shenzhen_off_hours_evening_and_daytime() -> None:
    overnight = resolve_inspection_window(datetime(2026, 12, 11, 2, 30, tzinfo=SHANGHAI))
    assert overnight.is_off_hours is True
    assert overnight.local_time_label == "02:30"
    assert overnight.next_resume_label == "今日 08:00"
    assert "08:00" in overnight.message

    daytime = resolve_inspection_window(datetime(2026, 12, 11, 14, 15, tzinfo=SHANGHAI))
    assert daytime.is_off_hours is False
    assert daytime.local_time_label == "14:15"
    assert daytime.next_resume_label is None

    late_evening = resolve_inspection_window(datetime(2026, 12, 11, 22, 5, tzinfo=SHANGHAI))
    assert late_evening.is_off_hours is False
    assert late_evening.next_resume_label == "明日 08:00"
    assert "福田三馆" in late_evening.message and "22:00–10:00" in late_evening.message


def test_lulu_status_covers_all_six_states() -> None:
    concerned = resolve_lulu_status(
        service_online=True,
        healthy_venues=25,
        total_venues=27,
        authenticated=False,
        subscription_count=0,
        pushes_today=0,
        available_slot_count=0,
        is_off_hours=False,
    )
    assert concerned.state == "concerned"

    welcoming = resolve_lulu_status(
        service_online=True,
        healthy_venues=27,
        total_venues=27,
        authenticated=False,
        subscription_count=0,
        pushes_today=0,
        available_slot_count=0,
        is_off_hours=True,
    )
    assert welcoming.state == "welcoming"
    assert "夜间休馆" in welcoming.detail

    guest_celebrating = resolve_lulu_status(
        service_online=True,
        healthy_venues=27,
        total_venues=27,
        authenticated=False,
        subscription_count=0,
        pushes_today=0,
        available_slot_count=4,
        is_off_hours=False,
    )
    assert guest_celebrating.state == "celebrating"

    idle = resolve_lulu_status(
        service_online=True,
        healthy_venues=27,
        total_venues=27,
        authenticated=True,
        subscription_count=0,
        pushes_today=0,
        available_slot_count=0,
        is_off_hours=False,
    )
    assert idle.state == "idle"

    happy = resolve_lulu_status(
        service_online=True,
        healthy_venues=27,
        total_venues=27,
        authenticated=True,
        subscription_count=2,
        pushes_today=3,
        available_slot_count=0,
        is_off_hours=False,
    )
    assert happy.state == "happy"

    watching = resolve_lulu_status(
        service_online=True,
        healthy_venues=27,
        total_venues=27,
        authenticated=True,
        subscription_count=2,
        pushes_today=0,
        available_slot_count=0,
        is_off_hours=False,
    )
    assert watching.state == "watching"


def test_tier_policy_and_subscription_catalog_match_product_contract() -> None:
    policy = tier_policy_payload()
    assert policy["free"]["maxSubscriptions"] == FREE_MAX_SUBSCRIPTIONS == 2
    assert policy["pro"]["maxSubscriptions"] == PRO_MAX_SUBSCRIPTIONS == 20
    assert policy["free"]["dailyPushLimit"] == FREE_DAILY_PUSH_LIMIT == 10
    assert policy["pro"]["dailyPushLimit"] == PRO_DAILY_PUSH_LIMIT == 200
    assert policy["free"]["widgetsEnabled"] is False
    assert policy["pro"]["widgetsEnabled"] is True
    assert policy["pro"]["timeSensitiveEnabled"] is True

    catalog = subscription_products_payload()
    assert catalog["subscriptionGroup"] == "Zacks Pro"
    ids = [item["productId"] for item in catalog["products"]]
    assert ids == [IOS_PRODUCT_MONTHLY, IOS_PRODUCT_QUARTERLY, IOS_PRODUCT_YEARLY]
    assert all(item["trialDays"] == 7 for item in catalog["products"])
