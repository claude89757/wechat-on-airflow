"""Compact (<4KB) live court summary payload tailored for iOS WidgetKit refresh budgets."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

from wechat_airflow.host_core.domain import VENUES, jsonable_datetime

from .domain import resolve_inspection_window, resolve_lulu_status
from .subscriptions_service import effective_tier


def build_widget_summary(
    connection: Connection,
    *,
    user_id: str,
    now: datetime,
) -> dict[str, Any]:
    tier = effective_tier(connection, user_id, now)
    pro_active = tier == "pro"
    window = resolve_inspection_window(now)

    if not pro_active:
        return {
            "generatedAt": now.isoformat(),
            "proActive": False,
            "isOffHours": window.is_off_hours,
            "luluState": "welcoming",
            "luluLabel": "升级 Zacks Pro 解锁实时小组件",
            "totalOpenSlots": 0,
            "lastInspectionAt": None,
            "venues": [],
        }

    subscribed_venue_ids = [
        str(vid)
        for vid in connection.execute(
            text(
                """
                SELECT DISTINCT sv.venue_id
                FROM zacks_ios.subscription_venues sv
                JOIN zacks_ios.subscriptions s ON s.id = sv.subscription_id
                WHERE s.user_id = :user_id
                  AND s.active = true
                  AND s.paused_by_downgrade = false
                  AND s.active_until > :now
                """
            ),
            {"user_id": user_id, "now": now},
        ).scalars()
        if str(vid) in VENUES
    ]
    target_venue_ids = subscribed_venue_ids if subscribed_venue_ids else sorted(VENUES.keys())

    venue_rows = [
        dict(r)
        for r in connection.execute(
            text(
                """
                SELECT venue_id, venue_name, healthy, last_inspection_at
                FROM zacks.venue_status
                WHERE venue_id = ANY(:venue_ids)
                """
            ),
            {"venue_ids": target_venue_ids},
        ).mappings()
    ]
    slot_rows = [
        dict(r)
        for r in connection.execute(
            text(
                """
                SELECT o.venue_id, o.booking_date, o.start_time, o.end_time, o.court_name
                FROM zacks.observed_slots o
                WHERE o.venue_id = ANY(:venue_ids)
                  AND EXISTS (
                      SELECT 1 FROM zacks.current_availability ca WHERE ca.event_key = o.event_key
                  )
                  AND (o.booking_date + CAST(o.start_time AS time)) AT TIME ZONE 'Asia/Shanghai' > :now
                ORDER BY o.booking_date ASC, o.start_time ASC
                """
            ),
            {"venue_ids": target_venue_ids, "now": now},
        ).mappings()
    ]

    slots_by_venue: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in slot_rows:
        slots_by_venue[str(row["venue_id"])].append(row)

    venue_items: list[dict[str, Any]] = []
    latest_inspection: datetime | None = None
    total_open = 0
    healthy_count = 0
    for row in venue_rows:
        vid = str(row["venue_id"])
        if row["healthy"]:
            healthy_count += 1
        inspected = row["last_inspection_at"]
        if isinstance(inspected, datetime) and (
            latest_inspection is None or inspected > latest_inspection
        ):
            latest_inspection = inspected
        vslots = slots_by_venue.get(vid, [])
        total_open += len(vslots)
        next_label: str | None = None
        if vslots:
            first = vslots[0]
            bdate = first["booking_date"]
            bdate_str = bdate.isoformat() if isinstance(bdate, date) else str(bdate)
            next_label = f"{bdate_str[5:]} {first['start_time']}"
        venue_items.append(
            {
                "id": vid,
                "name": str(row["venue_name"]),
                "healthy": bool(row["healthy"]),
                "openSlots": len(vslots),
                "nextSlotLabel": next_label,
            }
        )

    venue_items.sort(key=lambda item: (-item["openSlots"], item["name"]))
    lulu = resolve_lulu_status(
        service_online=True,
        healthy_venues=healthy_count,
        total_venues=len(venue_rows),
        authenticated=True,
        subscription_count=len(subscribed_venue_ids),
        pushes_today=0,
        available_slot_count=total_open,
        is_off_hours=window.is_off_hours,
    )
    return {
        "generatedAt": now.isoformat(),
        "proActive": True,
        "isOffHours": window.is_off_hours,
        "luluState": lulu.state,
        "luluLabel": lulu.label,
        "totalOpenSlots": total_open,
        "lastInspectionAt": jsonable_datetime(latest_inspection),
        "venues": venue_items[:3],
    }
