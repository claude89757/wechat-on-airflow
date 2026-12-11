"""iOS subscription CRUD, playing-date pauses, push devices, preferences, and self-test push."""

from __future__ import annotations

import json
import re
import uuid
from datetime import date, datetime, timedelta
from typing import Any, Final

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.engine import Connection

from wechat_airflow.host_core.domain import (
    SHANGHAI,
    VENUES,
    jsonable_datetime,
    normalize_weekdays,
    parse_time,
    subscription_dedupe_key,
    weekday_mask,
    weekdays_from_mask,
)

from .auth_service import normalize_device_id
from .domain import (
    FREE_MAX_SUBSCRIPTIONS,
    FREE_SUBSCRIPTION_TERMS,
    PRO_MAX_SUBSCRIPTIONS,
    PRO_SUBSCRIPTION_TERMS,
)

_APNS_TOKEN_RE: Final = re.compile(r"^[0-9a-fA-F]{32,256}$")
_VALID_SOUNDS: Final = {"tennis_pop", "default"}
_VALID_APNS_ENVS: Final = {"production", "sandbox"}
_MAX_PAUSE_DATES_PER_REQUEST: Final = 31
_MAX_PAUSE_HORIZON_DAYS: Final = 365
_SELF_TEST_COOLDOWN_SECONDS: Final = 30
_SELF_TEST_HOURLY_LIMIT: Final = 5
_PRO_ONGOING_LEASE_DAYS: Final = 90


def effective_tier(connection: Connection, user_id: str, now: datetime) -> str:
    row = (
        connection.execute(
            text(
                """
                SELECT tier, expires_at, grace_period_expires_at
                FROM zacks_ios.entitlements
                WHERE user_id = :user_id
                """
            ),
            {"user_id": user_id},
        )
        .mappings()
        .first()
    )
    if not row or row["tier"] != "pro":
        return "free"
    effective_until = max(
        (
            dt
            for dt in (row["expires_at"], row["grace_period_expires_at"])
            if isinstance(dt, datetime)
        ),
        default=None,
    )
    return "pro" if effective_until and effective_until > now else "free"


def resolve_ios_term(term_code: str, tier: str, now: datetime) -> tuple[str, int, bool, datetime]:
    normalized = term_code.strip().lower()
    allowed = PRO_SUBSCRIPTION_TERMS if tier == "pro" else FREE_SUBSCRIPTION_TERMS
    if normalized not in allowed:
        if normalized == "pro_ongoing":
            raise HTTPException(status_code=403, detail="长期有效订阅为 Zacks Pro 专属权益")
        raise HTTPException(status_code=400, detail="订阅有效期无效")
    if normalized == "pro_ongoing":
        return "pro_ongoing", 0, True, now + timedelta(days=_PRO_ONGOING_LEASE_DAYS)
    days = int(normalized.removesuffix("d"))
    return normalized, days, False, now + timedelta(days=days)


def _increment_ios_generations(connection: Connection, venue_ids: list[str], now: datetime) -> None:
    for venue_id in sorted(set(venue_ids)):
        connection.execute(
            text(
                """
                INSERT INTO zacks_ios.subscription_generations(venue_id, generation, updated_at)
                VALUES (:venue_id, 1, :now)
                ON CONFLICT (venue_id) DO UPDATE
                SET generation = zacks_ios.subscription_generations.generation + 1,
                    updated_at = :now
                """
            ),
            {"venue_id": venue_id, "now": now},
        )


_IOS_WINDOW_PRESETS: Final[tuple[tuple[str, str, tuple[int, ...], str, str], ...]] = (
    ("weekday_evening", "工作日晚间", (1, 2, 3, 4, 5), "19:00", "22:00"),
    ("weekday_noon", "午休局", (1, 2, 3, 4, 5), "12:00", "14:00"),
    ("weekend_morning", "周末上午", (6, 7), "08:00", "12:00"),
    ("weekend_afternoon", "周末下午", (6, 7), "14:00", "18:00"),
)
_IOS_WINDOW_PRESETS_BY_ID: Final[dict[str, tuple[str, str, tuple[int, ...], str, str]]] = {
    item[0]: item for item in _IOS_WINDOW_PRESETS
}


def _describe_ios_preference(
    weekdays: list[int], start_time: str, end_time: str
) -> tuple[str, str]:
    normalized = tuple(sorted(int(day) for day in weekdays))
    for preset_id, label, preset_days, preset_start, preset_end in _IOS_WINDOW_PRESETS:
        if preset_days == normalized and preset_start == start_time and preset_end == end_time:
            return preset_id, label
    return "custom", "自定义"


def _resolve_ios_subscription_window(payload: dict[str, Any]) -> tuple[tuple[int, ...], str, str]:
    raw_preset = payload.get("preferencePreset", payload.get("preference_preset"))
    preset_id = raw_preset.strip().lower() if isinstance(raw_preset, str) else ""
    if preset_id and preset_id != "custom":
        matched = _IOS_WINDOW_PRESETS_BY_ID.get(preset_id)
        if matched is None:
            raise HTTPException(status_code=400, detail="偏好时段无效")
        return matched[2], matched[3], matched[4]
    start_time = str(payload.get("startTime", payload.get("start_time")) or "").strip()
    end_time = str(payload.get("endTime", payload.get("end_time")) or "").strip()
    try:
        if parse_time(start_time) >= parse_time(end_time):
            raise ValueError("结束时间必须晚于开始时间")
        weekdays = normalize_weekdays(payload.get("weekdays"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return weekdays, start_time, end_time


def _serialize_subscription(row: dict[str, Any], tier: str) -> dict[str, Any]:
    raw_venues = row["venue_ids"]
    venue_ids = raw_venues if isinstance(raw_venues, list) else json.loads(str(raw_venues))
    weekdays = weekdays_from_mask(int(row["weekday_mask"]))
    start_time = str(row["start_time"])
    end_time = str(row["end_time"])
    preset, label = _describe_ios_preference(weekdays, start_time, end_time)
    paused_by_downgrade = bool(row["paused_by_downgrade"])
    eligible = not paused_by_downgrade and (not bool(row["auto_renew"]) or tier == "pro")
    return {
        "id": str(row["id"]),
        "venueIds": venue_ids,
        "venueNames": [VENUES.get(vid, vid) for vid in venue_ids],
        "startTime": start_time,
        "endTime": end_time,
        "weekdays": weekdays,
        "preferencePreset": preset,
        "preferenceLabel": label,
        "termCode": str(row["term_code"]),
        "durationDays": int(row["duration_days"]),
        "autoRenew": bool(row["auto_renew"]),
        "pausedByDowngrade": paused_by_downgrade,
        "eligible": eligible,
        "active": bool(row["active"]),
        "activeUntil": jsonable_datetime(row["active_until"]),
        "createdAt": jsonable_datetime(row["created_at"]),
    }


def list_subscriptions_and_pauses(
    connection: Connection,
    *,
    user_id: str,
    now: datetime,
) -> dict[str, Any]:
    tier = effective_tier(connection, user_id, now)
    rows = [
        dict(r)
        for r in connection.execute(
            text(
                """
                SELECT id, venue_ids, start_time, end_time, weekday_mask,
                       term_code, duration_days, auto_renew, paused_by_downgrade,
                       active, active_until, created_at
                FROM zacks_ios.subscriptions
                WHERE user_id = :user_id AND active = true AND active_until > :now
                ORDER BY created_at DESC
                """
            ),
            {"user_id": user_id, "now": now},
        ).mappings()
    ]
    today = now.astimezone(SHANGHAI).date()
    pause_rows = connection.execute(
        text(
            """
            SELECT booking_date
            FROM zacks_ios.notification_date_pauses
            WHERE user_id = :user_id AND paused = true AND booking_date >= :today
            ORDER BY booking_date ASC
            """
        ),
        {"user_id": user_id, "today": today},
    ).scalars()
    max_limit = PRO_MAX_SUBSCRIPTIONS if tier == "pro" else FREE_MAX_SUBSCRIPTIONS
    return {
        "tier": tier,
        "maxSubscriptions": max_limit,
        "serverDate": today.isoformat(),
        "pausedDates": [d.isoformat() if isinstance(d, date) else str(d) for d in pause_rows],
        "subscriptions": [_serialize_subscription(r, tier) for r in rows],
    }


def create_subscription(
    connection: Connection,
    *,
    user_id: str,
    payload: dict[str, Any],
    now: datetime,
) -> dict[str, Any]:
    connection.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"ios_sub:{user_id}"},
    )
    tier = effective_tier(connection, user_id, now)
    raw_venues = payload.get("venueIds")
    if not isinstance(raw_venues, list) or not raw_venues:
        raise HTTPException(status_code=400, detail="请至少选择一个场地")
    venue_ids = sorted({str(item).strip() for item in raw_venues})
    if len(venue_ids) != len(raw_venues) or any(item not in VENUES for item in venue_ids):
        raise HTTPException(status_code=400, detail="场地选择无效")
    weekdays, start_time, end_time = _resolve_ios_subscription_window(payload)
    term_code, duration_days, auto_renew, active_until = resolve_ios_term(
        str(payload.get("termCode") or ("pro_ongoing" if tier == "pro" else "7d")),
        tier,
        now,
    )
    # Expire old inactive subscriptions before checking limits/dedupe.
    connection.execute(
        text(
            """
            UPDATE zacks_ios.subscriptions
            SET active = false, updated_at = :now
            WHERE user_id = :user_id AND active = true AND active_until <= :now
            """
        ),
        {"now": now, "user_id": user_id},
    )
    active_count = int(
        connection.execute(
            text(
                """
                SELECT count(*)
                FROM zacks_ios.subscriptions
                WHERE user_id = :user_id
                  AND active = true
                  AND paused_by_downgrade = false
                  AND active_until > :now
                """
            ),
            {"user_id": user_id, "now": now},
        ).scalar_one()
    )
    max_limit = PRO_MAX_SUBSCRIPTIONS if tier == "pro" else FREE_MAX_SUBSCRIPTIONS
    if active_count >= max_limit:
        raise HTTPException(
            status_code=403,
            detail=f"当前档位最多同时启用 {max_limit} 条订阅规则，请删除旧规则或升级 Zacks Pro",
        )

    mask = weekday_mask(weekdays)
    dedupe = subscription_dedupe_key(user_id, venue_ids, start_time, end_time, mask)
    duplicate = connection.execute(
        text(
            """
            SELECT 1 FROM zacks_ios.subscriptions
            WHERE user_id = :user_id AND active = true AND dedupe_key = :dedupe
            """
        ),
        {"user_id": user_id, "dedupe": dedupe},
    ).scalar_one_or_none()
    if duplicate:
        raise HTTPException(status_code=409, detail="已存在相同的场馆与时段订阅规则")

    sub_id = str(uuid.uuid4())
    connection.execute(
        text(
            """
            INSERT INTO zacks_ios.subscriptions(
                id, user_id, venue_ids, start_time, end_time, weekday_mask,
                term_code, duration_days, auto_renew, active_until, active,
                paused_by_downgrade, dedupe_key, created_at, updated_at
            )
            VALUES (
                :id, :user_id, CAST(:venue_ids AS jsonb), :start_time, :end_time, :mask,
                :term_code, :duration_days, :auto_renew, :active_until, true,
                false, :dedupe_key, :now, :now
            )
            """
        ),
        {
            "id": sub_id,
            "user_id": user_id,
            "venue_ids": json.dumps(venue_ids),
            "start_time": start_time,
            "end_time": end_time,
            "mask": mask,
            "term_code": term_code,
            "duration_days": duration_days,
            "auto_renew": auto_renew,
            "active_until": active_until,
            "dedupe_key": dedupe,
            "now": now,
        },
    )
    for venue_id in venue_ids:
        connection.execute(
            text(
                """
                INSERT INTO zacks_ios.subscription_venues(subscription_id, venue_id)
                VALUES (:sub_id, :venue_id)
                ON CONFLICT DO NOTHING
                """
            ),
            {"sub_id": sub_id, "venue_id": venue_id},
        )
    _increment_ios_generations(connection, venue_ids, now)
    return {
        "subscription": _serialize_subscription(
            {
                "id": sub_id,
                "venue_ids": venue_ids,
                "start_time": start_time,
                "end_time": end_time,
                "weekday_mask": mask,
                "term_code": term_code,
                "duration_days": duration_days,
                "auto_renew": auto_renew,
                "paused_by_downgrade": False,
                "active": True,
                "active_until": active_until,
                "created_at": now,
            },
            tier,
        )
    }


def delete_subscription(
    connection: Connection,
    *,
    user_id: str,
    subscription_id: str,
    now: datetime,
) -> dict[str, Any]:
    connection.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"ios_sub:{user_id}"},
    )
    result = connection.execute(
        text(
            """
            UPDATE zacks_ios.subscriptions
            SET active = false, updated_at = :now
            WHERE id = :id AND user_id = :user_id AND active = true
            """
        ),
        {"id": subscription_id, "user_id": user_id, "now": now},
    )
    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="订阅不存在或已取消")
    connection.execute(
        text(
            """
            UPDATE zacks_ios.push_outbox
            SET status = 'cancelled_subscription',
                lease_owner = NULL,
                lease_until = NULL,
                updated_at = :now
            WHERE subscription_id = :sub_id AND status IN ('pending', 'retry')
            """
        ),
        {"sub_id": subscription_id, "now": now},
    )
    return {"success": True, "id": subscription_id}


def update_date_pauses(
    connection: Connection,
    *,
    user_id: str,
    action: str,
    raw_dates: Any,
    now: datetime,
) -> dict[str, Any]:
    normalized_action = action.strip().lower()
    if normalized_action not in {"pause", "resume"}:
        raise HTTPException(status_code=400, detail="action 必须是 pause 或 resume")
    if not isinstance(raw_dates, list) or not (1 <= len(raw_dates) <= _MAX_PAUSE_DATES_PER_REQUEST):
        raise HTTPException(status_code=400, detail="每次需选择 1 到 31 个打球日期")

    today = now.astimezone(SHANGHAI).date()
    max_date = today + timedelta(days=_MAX_PAUSE_HORIZON_DAYS)
    parsed_dates: list[date] = []
    for item in raw_dates:
        try:
            parsed = date.fromisoformat(str(item).strip())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="日期格式必须为 YYYY-MM-DD") from exc
        if parsed < today or parsed > max_date:
            raise HTTPException(status_code=400, detail="仅支持设置今天起 365 天内的打球日期")
        if parsed not in parsed_dates:
            parsed_dates.append(parsed)
    parsed_dates.sort()

    connection.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"ios_pause:{user_id}"},
    )
    paused_flag = normalized_action == "pause"
    changed_dates: list[str] = []
    for booking_date in parsed_dates:
        previous = connection.execute(
            text(
                """
                SELECT paused
                FROM zacks_ios.notification_date_pauses
                WHERE user_id = :user_id AND booking_date = :booking_date
                """
            ),
            {"user_id": user_id, "booking_date": booking_date},
        ).scalar_one_or_none()
        if bool(previous) != paused_flag:
            changed_dates.append(booking_date.isoformat())
        connection.execute(
            text(
                """
                INSERT INTO zacks_ios.notification_date_pauses(
                    user_id, booking_date, paused, updated_at
                )
                VALUES (:user_id, :booking_date, :paused, :now)
                ON CONFLICT (user_id, booking_date) DO UPDATE
                SET paused = EXCLUDED.paused, updated_at = EXCLUDED.updated_at
                """
            ),
            {
                "user_id": user_id,
                "booking_date": booking_date,
                "paused": paused_flag,
                "now": now,
            },
        )
        if paused_flag:
            connection.execute(
                text(
                    """
                    UPDATE zacks_ios.push_outbox
                    SET status = 'cancelled_paused',
                        lease_owner = NULL,
                        lease_until = NULL,
                        updated_at = :now
                    WHERE user_id = :user_id
                      AND booking_date = :booking_date
                      AND status IN ('pending', 'retry')
                    """
                ),
                {"user_id": user_id, "booking_date": booking_date, "now": now},
            )

    active_pauses = [
        d.isoformat() if isinstance(d, date) else str(d)
        for d in connection.execute(
            text(
                """
                SELECT booking_date
                FROM zacks_ios.notification_date_pauses
                WHERE user_id = :user_id AND paused = true AND booking_date >= :today
                ORDER BY booking_date ASC
                """
            ),
            {"user_id": user_id, "today": today},
        ).scalars()
    ]
    return {
        "action": normalized_action,
        "serverDate": today.isoformat(),
        "changedDates": changed_dates,
        "pausedDates": active_pauses,
    }


def register_push_device(
    connection: Connection,
    *,
    user_id: str,
    device_id: str,
    payload: dict[str, Any],
    now: datetime,
) -> dict[str, Any]:
    normalized_device = normalize_device_id(payload.get("deviceId") or device_id)
    apns_token = str(payload.get("apnsToken") or "").strip().lower()
    if not _APNS_TOKEN_RE.fullmatch(apns_token):
        raise HTTPException(status_code=400, detail="apnsToken 格式无效")
    environment = str(payload.get("apnsEnvironment") or "production").strip().lower()
    if environment not in _VALID_APNS_ENVS:
        raise HTTPException(status_code=400, detail="apnsEnvironment 仅支持 production 或 sandbox")
    app_version = str(payload.get("appVersion") or "").strip()[:32] or None
    ios_version = str(payload.get("iosVersion") or "").strip()[:32] or None
    authorized = bool(payload.get("notificationsAuthorized", True))

    connection.execute(
        text(
            """
            INSERT INTO zacks_ios.push_devices(
                id, user_id, device_id, apns_token, apns_environment,
                app_version, ios_version, notifications_authorized,
                last_seen_at, created_at, updated_at, revoked_at
            )
            VALUES (
                :id, :user_id, :device_id, :apns_token, :apns_environment,
                :app_version, :ios_version, :authorized, :now, :now, :now, NULL
            )
            ON CONFLICT (device_id) DO UPDATE SET
                user_id = EXCLUDED.user_id,
                apns_token = EXCLUDED.apns_token,
                apns_environment = EXCLUDED.apns_environment,
                app_version = EXCLUDED.app_version,
                ios_version = EXCLUDED.ios_version,
                notifications_authorized = EXCLUDED.notifications_authorized,
                last_seen_at = EXCLUDED.last_seen_at,
                updated_at = EXCLUDED.updated_at,
                revoked_at = NULL
            """
        ),
        {
            "id": str(uuid.uuid4()),
            "user_id": user_id,
            "device_id": normalized_device,
            "apns_token": apns_token,
            "apns_environment": environment,
            "app_version": app_version,
            "ios_version": ios_version,
            "authorized": authorized,
            "now": now,
        },
    )
    return {
        "success": True,
        "deviceId": normalized_device,
        "apnsEnvironment": environment,
        "notificationsAuthorized": authorized,
    }


def update_preferences(
    connection: Connection,
    *,
    user_id: str,
    payload: dict[str, Any],
    now: datetime,
) -> dict[str, Any]:
    quiet_start = payload.get("quietHoursStart")
    quiet_end = payload.get("quietHoursEnd")
    if quiet_start is not None:
        if not isinstance(quiet_start, int) or not (0 <= quiet_start <= 23):
            raise HTTPException(status_code=400, detail="quietHoursStart 必须在 0 到 23 之间")
    if quiet_end is not None:
        if not isinstance(quiet_end, int) or not (0 <= quiet_end <= 23):
            raise HTTPException(status_code=400, detail="quietHoursEnd 必须在 0 到 23 之间")
    if (quiet_start is None) != (quiet_end is None):
        raise HTTPException(status_code=400, detail="勿扰开始与结束小时必须同时设置或同时清空")

    sound = str(payload.get("soundPreference") or "tennis_pop").strip()
    if sound not in _VALID_SOUNDS:
        raise HTTPException(status_code=400, detail="提示音选项无效")
    weather_gate = bool(payload.get("weatherGateEnabled", True))
    time_sensitive = bool(payload.get("timeSensitiveEnabled", True))

    connection.execute(
        text(
            """
            UPDATE zacks_ios.users
            SET quiet_hours_start = :quiet_start,
                quiet_hours_end = :quiet_end,
                weather_gate_enabled = :weather_gate,
                sound_preference = :sound,
                time_sensitive_enabled = :time_sensitive,
                updated_at = :now
            WHERE id = :user_id AND status = 'active'
            """
        ),
        {
            "quiet_start": quiet_start,
            "quiet_end": quiet_end,
            "weather_gate": weather_gate,
            "sound": sound,
            "time_sensitive": time_sensitive,
            "now": now,
            "user_id": user_id,
        },
    )
    return {
        "quietHoursStart": quiet_start,
        "quietHoursEnd": quiet_end,
        "weatherGateEnabled": weather_gate,
        "soundPreference": sound,
        "timeSensitiveEnabled": time_sensitive,
    }


def enqueue_self_test_push(
    connection: Connection,
    *,
    user_id: str,
    device_id: str,
    now: datetime,
) -> dict[str, Any]:
    """Enqueue one rate-limited self-test push to the caller's own active device."""
    connection.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"ios_self_test:{user_id}"},
    )
    device = (
        connection.execute(
            text(
                """
                SELECT device_id, apns_token, apns_environment, notifications_authorized
                FROM zacks_ios.push_devices
                WHERE user_id = :user_id AND device_id = :device_id AND revoked_at IS NULL
                """
            ),
            {"user_id": user_id, "device_id": device_id},
        )
        .mappings()
        .first()
    )
    if device is None or not device["notifications_authorized"]:
        raise HTTPException(status_code=400, detail="当前设备尚未开启系统推送权限，请先允许通知")

    last_sent = connection.execute(
        text(
            """
            SELECT max(created_at)
            FROM zacks_ios.push_outbox
            WHERE user_id = :user_id AND kind = 'self_test'
            """
        ),
        {"user_id": user_id},
    ).scalar_one()
    if isinstance(last_sent, datetime) and (now - last_sent) < timedelta(
        seconds=_SELF_TEST_COOLDOWN_SECONDS
    ):
        raise HTTPException(status_code=429, detail="测试推送过于频繁，请 30 秒后再试")

    hourly_count = int(
        connection.execute(
            text(
                """
                SELECT count(*)
                FROM zacks_ios.push_outbox
                WHERE user_id = :user_id
                  AND kind = 'self_test'
                  AND created_at > :since
                """
            ),
            {"user_id": user_id, "since": now - timedelta(hours=1)},
        ).scalar_one()
    )
    if hourly_count >= _SELF_TEST_HOURLY_LIMIT:
        raise HTTPException(status_code=429, detail="每小时最多发送 5 次测试推送，请稍后再试")

    tier = effective_tier(connection, user_id, now)
    today = now.astimezone(SHANGHAI).date()
    outbox_id = str(uuid.uuid4())
    event_key = f"self_test:{outbox_id}"
    payload_body = {
        "title": "Zacks 网球 · 推送通道自检成功",
        "body": "这是一条仅发往你本机设备的测试推送，长按可体验快捷暂停提醒交互。",
        "bookingDate": today.isoformat(),
        "venueId": "self_test",
        "venueName": "推送通道自检",
        "selfTest": True,
    }
    connection.execute(
        text(
            """
            INSERT INTO zacks_ios.push_outbox(
                id, user_id, device_id, subscription_id, event_key, venue_id,
                booking_date, slot_start_at, kind, tier, collapse_id, payload_json,
                status, attempt_count, next_attempt_at, created_at, updated_at
            )
            VALUES (
                :id, :user_id, :device_id, 'self_test', :event_key, 'self_test',
                :booking_date, :slot_start_at, 'self_test', :tier, :collapse_id,
                CAST(:payload AS jsonb), 'pending', 0, :now, :now, :now
            )
            """
        ),
        {
            "id": outbox_id,
            "user_id": user_id,
            "device_id": device_id,
            "event_key": event_key,
            "booking_date": today,
            "slot_start_at": now + timedelta(minutes=10),
            "tier": tier,
            "collapse_id": f"self_test:{device_id}",
            "payload": json.dumps(payload_body, ensure_ascii=False),
            "now": now,
        },
    )
    return {
        "queued": True,
        "outboxId": outbox_id,
        "deviceId": device_id,
    }


def list_alert_history(
    connection: Connection,
    *,
    user_id: str,
    now: datetime,
) -> list[dict[str, Any]]:
    rows = connection.execute(
        text(
            """
            SELECT id, venue_id, booking_date, kind, status, payload_json,
                   submitted_at, created_at
            FROM zacks_ios.push_outbox
            WHERE user_id = :user_id
              AND kind = 'court_alert'
              AND status = 'submitted'
              AND created_at >= :since
            ORDER BY submitted_at DESC NULLS LAST, created_at DESC
            LIMIT 50
            """
        ),
        {"user_id": user_id, "since": now - timedelta(days=7)},
    ).mappings()
    items: list[dict[str, Any]] = []
    for row in rows:
        raw_payload = row["payload_json"]
        payload = raw_payload if isinstance(raw_payload, dict) else json.loads(str(raw_payload))
        booking_date = row["booking_date"]
        items.append(
            {
                "id": str(row["id"]),
                "venueId": str(row["venue_id"]),
                "venueName": VENUES.get(str(row["venue_id"]), str(row["venue_id"])),
                "bookingDate": (
                    booking_date.isoformat()
                    if isinstance(booking_date, date)
                    else str(booking_date)
                ),
                "title": str(payload.get("title") or ""),
                "body": str(payload.get("body") or ""),
                "submittedAt": jsonable_datetime(row["submitted_at"] or row["created_at"]),
            }
        )
    return items
