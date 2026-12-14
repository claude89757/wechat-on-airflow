"""Match incoming Airflow venue observations against active `zacks_ios` subscriptions."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

from wechat_airflow.host_core.domain import (
    SHANGHAI,
    VENUES,
    VenueObservation,
    slot_event_key,
    slot_matches,
)

from .domain import booking_channel_for_venue

LOGGER = logging.getLogger("zacks.ios_core.matching")


def enqueue_ios_pushes(
    connection: Connection,
    observation: VenueObservation,
    now: datetime,
) -> int:
    """Safely match an observation into `zacks_ios.push_outbox` inside a SAVEPOINT.

    Any failure in the isolated iOS schema is caught and rolled back to the savepoint
    so Web email and WeChat delivery pipelines are never disrupted.
    """
    if not observation.healthy or observation.venue_id not in VENUES or not observation.slots:
        return 0
    try:
        with connection.begin_nested():
            if (
                connection.execute(
                    text("SELECT to_regclass('zacks_ios.subscriptions')")
                ).scalar_one()
                is None
            ):
                return 0
            return _match_and_enqueue(connection, observation, now)
    except Exception as exc:
        LOGGER.warning(
            "iOS push matching skipped due to isolated error: %s",
            type(exc).__name__,
            exc_info=True,
        )
        return 0


def _match_and_enqueue(
    connection: Connection,
    observation: VenueObservation,
    now: datetime,
) -> int:
    sub_rows = [
        dict(row)
        for row in connection.execute(
            text(
                """
                SELECT s.id AS subscription_id,
                       s.user_id,
                       s.start_time,
                       s.end_time,
                       s.weekday_mask,
                       s.auto_renew,
                       CASE
                           WHEN e.tier = 'pro'
                            AND GREATEST(
                                COALESCE(e.expires_at, to_timestamp(0)),
                                COALESCE(e.grace_period_expires_at, to_timestamp(0))
                            ) > :now
                           THEN 'pro'
                           ELSE 'free'
                       END AS tier
                FROM zacks_ios.subscriptions s
                JOIN zacks_ios.subscription_venues sv ON sv.subscription_id = s.id
                JOIN zacks_ios.users u ON u.id = s.user_id
                LEFT JOIN zacks_ios.entitlements e ON e.user_id = s.user_id
                WHERE sv.venue_id = :venue_id
                  AND s.active = true
                  AND s.paused_by_downgrade = false
                  AND s.active_until > :now
                  AND u.status = 'active'
                """
            ),
            {"venue_id": observation.venue_id, "now": now},
        ).mappings()
    ]
    if not sub_rows:
        return 0

    user_ids = sorted({str(row["user_id"]) for row in sub_rows})
    device_rows = [
        dict(row)
        for row in connection.execute(
            text(
                """
                SELECT user_id, device_id
                FROM zacks_ios.push_devices
                WHERE user_id = ANY(:user_ids)
                  AND revoked_at IS NULL
                  AND notifications_authorized = true
                """
            ),
            {"user_ids": user_ids},
        ).mappings()
    ]
    devices_by_user: dict[str, list[str]] = {}
    for row in device_rows:
        devices_by_user.setdefault(str(row["user_id"]), []).append(str(row["device_id"]))
    if not devices_by_user:
        return 0

    dates = sorted({slot.booking_date for slot in observation.slots})
    paused_pairs = {
        (str(row["user_id"]), row["booking_date"])
        for row in connection.execute(
            text(
                """
                SELECT user_id, booking_date
                FROM zacks_ios.notification_date_pauses
                WHERE user_id = ANY(:user_ids)
                  AND booking_date = ANY(:dates)
                  AND paused = true
                """
            ),
            {"user_ids": user_ids, "dates": dates},
        ).mappings()
    }

    channel = booking_channel_for_venue(observation.venue_id)
    enqueued = 0
    for slot in observation.slots:
        start_at = datetime.combine(
            slot.booking_date,
            datetime.strptime(slot.start_time, "%H:%M").time(),
            SHANGHAI,
        )
        if start_at <= now:
            continue
        event_key = slot_event_key(observation.venue_id, slot)
        payload_dict: dict[str, Any] = {
            "venueId": observation.venue_id,
            "venueName": observation.venue_name,
            "courtName": slot.court_name,
            "bookingDate": slot.booking_date.isoformat(),
            "startTime": slot.start_time,
            "endTime": slot.end_time,
            "miniProgramName": channel.mini_program_name,
            "miniProgramLink": channel.mini_program_link,
        }
        payload_json = json.dumps(payload_dict, ensure_ascii=False)
        for sub in sub_rows:
            tier = str(sub["tier"])
            if bool(sub["auto_renew"]) and tier != "pro":
                continue
            user_id = str(sub["user_id"])
            if (user_id, slot.booking_date) in paused_pairs:
                continue
            user_devices = devices_by_user.get(user_id)
            if not user_devices:
                continue
            if not slot_matches(
                slot,
                weekday_mask_value=int(sub["weekday_mask"]),
                start_time=str(sub["start_time"]),
                end_time=str(sub["end_time"]),
            ):
                continue
            next_attempt = now if tier == "pro" else now + timedelta(seconds=10)
            collapse_id = f"court:{slot.booking_date.isoformat()}:{observation.venue_id}"
            for device_id in user_devices:
                inserted = connection.execute(
                    text(
                        """
                        INSERT INTO zacks_ios.push_outbox(
                            id, user_id, device_id, subscription_id, event_key, venue_id,
                            booking_date, slot_start_at, kind, tier, collapse_id, payload_json,
                            status, attempt_count, next_attempt_at, created_at, updated_at
                        )
                        VALUES (
                            :id, :user_id, :device_id, :subscription_id, :event_key, :venue_id,
                            :booking_date, :slot_start_at, 'court_alert', :tier, :collapse_id,
                            CAST(:payload AS jsonb), 'pending', 0, :next_attempt_at, :now, :now
                        )
                        ON CONFLICT (subscription_id, event_key, device_id) DO UPDATE SET
                            status = 'pending',
                            attempt_count = 0,
                            tier = EXCLUDED.tier,
                            payload_json = EXCLUDED.payload_json,
                            next_attempt_at = EXCLUDED.next_attempt_at,
                            lease_owner = NULL,
                            lease_until = NULL,
                            updated_at = EXCLUDED.updated_at
                        WHERE zacks_ios.push_outbox.submitted_at IS NULL
                          AND zacks_ios.push_outbox.status IN (
                              'cancelled_paused',
                              'expired',
                              'cancelled_weather',
                              'cancelled_quota',
                              'cancelled_quiet_hours',
                              'cancelled_downgrade',
                              'cancelled_device_revoked',
                              'failed_permanent'
                          )
                        RETURNING id
                        """
                    ),
                    {
                        "id": str(uuid.uuid4()),
                        "user_id": user_id,
                        "device_id": device_id,
                        "subscription_id": str(sub["subscription_id"]),
                        "event_key": event_key,
                        "venue_id": observation.venue_id,
                        "booking_date": slot.booking_date,
                        "slot_start_at": start_at,
                        "tier": tier,
                        "collapse_id": collapse_id,
                        "payload": payload_json,
                        "next_attempt_at": next_attempt,
                        "now": now,
                    },
                ).scalar_one_or_none()
                if inserted is not None:
                    enqueued += 1
    return enqueued
