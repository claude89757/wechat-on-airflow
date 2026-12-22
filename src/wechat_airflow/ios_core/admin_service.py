"""Shared admin service powering both Web `/api/admin/ios/*` and iOS `/api/ios/admin/*` workspaces."""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.engine import Connection

from wechat_airflow.host_core.domain import SHANGHAI, jsonable_datetime

from .demand_service import (
    QUICK_REACTION_TAGS,
    VALID_MODERATION_STATUSES,
    VALID_REQUEST_STATUSES,
    admin_approve_request,
    admin_merge_request,
    admin_update_request_status,
)
from .iap_service import clamp_subscriptions_for_free_tier

_PERMANENT_COMP_EXPIRY = datetime(2099, 12, 31, 23, 59, 59, tzinfo=UTC)
_SPORT_EMOJIS = {
    "tennis": "🎾",
    "badminton": "🏸",
    "pickleball": "🏓",
    "other": "🏟️",
}


def get_ios_admin_overview(
    connection: Connection,
    *,
    now: datetime,
    comments_mode: str = "disabled",
) -> dict[str, Any]:
    shanghai_today = now.astimezone(SHANGHAI).date()
    total_users = int(
        connection.execute(
            text("SELECT count(*) FROM zacks_ios.users WHERE status = 'active'")
        ).scalar_one()
    )
    pro_users = int(
        connection.execute(
            text(
                """
                SELECT count(*)
                FROM zacks_ios.entitlements e
                JOIN zacks_ios.users u ON u.id = e.user_id
                WHERE u.status = 'active'
                  AND e.tier = 'pro'
                  AND GREATEST(
                      COALESCE(e.expires_at, to_timestamp(0)),
                      COALESCE(e.grace_period_expires_at, to_timestamp(0))
                  ) > :now
                """
            ),
            {"now": now},
        ).scalar_one()
    )
    active_subs = int(
        connection.execute(
            text(
                """
                SELECT count(*)
                FROM zacks_ios.subscriptions s
                JOIN zacks_ios.users u ON u.id = s.user_id
                WHERE u.status = 'active'
                  AND s.active = true
                  AND s.paused_by_downgrade = false
                  AND s.active_until > :now
                """
            ),
            {"now": now},
        ).scalar_one()
    )
    pushes_today_row = (
        connection.execute(
            text(
                """
                SELECT
                    COUNT(*) FILTER (WHERE status = 'submitted') AS submitted_cnt,
                    COUNT(*) FILTER (WHERE status = 'failed_permanent') AS failed_cnt
                FROM zacks_ios.push_outbox
                WHERE (created_at AT TIME ZONE 'Asia/Shanghai')::date = :today
                """
            ),
            {"today": shanghai_today},
        )
        .mappings()
        .first()
    )
    req_row = (
        connection.execute(
            text(
                """
                SELECT
                    COUNT(*) FILTER (WHERE moderation_status = 'pending_review') AS pending_cnt,
                    COUNT(*) FILTER (WHERE moderation_status = 'approved') AS approved_cnt,
                    COUNT(*) FILTER (WHERE moderation_status = 'approved' AND status = 'developing') AS developing_cnt
                FROM zacks_ios.venue_requests
                """
            )
        )
        .mappings()
        .first()
    )
    open_reports = int(
        connection.execute(
            text("SELECT count(*) FROM zacks_ios.content_reports WHERE status = 'open'")
        ).scalar_one()
    )
    push_enabled = bool(
        connection.execute(
            text("SELECT push_enabled FROM zacks_ios.runtime_control WHERE singleton = true")
        ).scalar_one()
    )
    return {
        "generatedAt": now.isoformat(),
        "totalActiveUsers": total_users,
        "proUsers": pro_users,
        "activeSubscriptions": active_subs,
        "pushesSubmittedToday": int(pushes_today_row["submitted_cnt"] or 0)
        if pushes_today_row
        else 0,
        "pushesFailedToday": int(pushes_today_row["failed_cnt"] or 0) if pushes_today_row else 0,
        "pendingRequests": int(req_row["pending_cnt"] or 0) if req_row else 0,
        "approvedRequests": int(req_row["approved_cnt"] or 0) if req_row else 0,
        "developingRequests": int(req_row["developing_cnt"] or 0) if req_row else 0,
        "openReports": open_reports,
        "pushEnabled": push_enabled,
        "commentsMode": comments_mode,
    }


def list_admin_requests(
    connection: Connection,
    *,
    moderation_filter: str = "all",
    status_filter: str | None = None,
) -> dict[str, Any]:
    clauses: list[str] = []
    params: dict[str, Any] = {}
    mod = (moderation_filter or "all").strip().lower()
    if mod != "all":
        if mod not in VALID_MODERATION_STATUSES:
            raise HTTPException(status_code=400, detail="无效的审核状态筛选")
        clauses.append("moderation_status = :mod")
        params["mod"] = mod
    if status_filter and status_filter.strip().lower() in VALID_REQUEST_STATUSES:
        clauses.append("status = :status_filter")
        params["status_filter"] = status_filter.strip().lower()

    where_sql = " AND ".join(clauses) if clauses else "TRUE"
    rows = [
        dict(r)
        for r in connection.execute(
            text(
                f"""
                SELECT id, city_code, city_name, sport_type, sport_name, venue_name,
                       private_booking_notes, status, moderation_status, merged_into_id,
                       submitted_by_user_id, latest_update, timeline_json, vote_count,
                       is_seed, created_at, updated_at
                FROM zacks_ios.venue_requests
                WHERE {where_sql}
                ORDER BY
                    CASE moderation_status
                        WHEN 'pending_review' THEN 0
                        WHEN 'approved' THEN 1
                        WHEN 'merged' THEN 2
                        ELSE 3
                    END ASC,
                    vote_count DESC,
                    updated_at DESC
                LIMIT 200
                """
            ),
            params,
        ).mappings()
    ]
    req_ids = [str(r["id"]) for r in rows]
    notes_by_req: dict[str, list[dict[str, Any]]] = defaultdict(list)
    tags_by_req: dict[str, dict[str, int]] = {
        rid: {code: 0 for code, _, _ in QUICK_REACTION_TAGS} for rid in req_ids
    }
    if req_ids:
        for nrow in connection.execute(
            text(
                """
                SELECT id, request_id, user_id, note_text, created_at
                FROM zacks_ios.venue_request_notes
                WHERE request_id = ANY(:ids)
                ORDER BY created_at DESC
                """
            ),
            {"ids": req_ids},
        ).mappings():
            uid = str(nrow["user_id"]) if nrow.get("user_id") else None
            notes_by_req[str(nrow["request_id"])].append(
                {
                    "id": str(nrow["id"]),
                    "submitterShortId": uid[-6:].upper() if uid else None,
                    "noteText": str(nrow["note_text"]),
                    "createdAt": jsonable_datetime(nrow["created_at"]),
                }
            )
        for trow in connection.execute(
            text(
                """
                SELECT request_id, tag_code, count(*) AS cnt
                FROM zacks_ios.venue_request_tags
                WHERE request_id = ANY(:ids)
                GROUP BY request_id, tag_code
                """
            ),
            {"ids": req_ids},
        ).mappings():
            rid = str(trow["request_id"])
            code = str(trow["tag_code"])
            if rid in tags_by_req and code in tags_by_req[rid]:
                tags_by_req[rid][code] = int(trow["cnt"])

    items: list[dict[str, Any]] = []
    for row in rows:
        rid = str(row["id"])
        raw_tl = row.get("timeline_json")
        if isinstance(raw_tl, str):
            try:
                parsed_tl = json.loads(raw_tl)
            except json.JSONDecodeError:
                parsed_tl = []
        elif isinstance(raw_tl, list):
            parsed_tl = raw_tl
        else:
            parsed_tl = []
        uid = str(row["submitted_by_user_id"]) if row.get("submitted_by_user_id") else None
        sport_code = str(row["sport_type"])
        items.append(
            {
                "id": rid,
                "cityCode": str(row["city_code"]),
                "cityName": str(row["city_name"]),
                "sportType": sport_code,
                "sportName": str(row["sport_name"]),
                "sportEmoji": _SPORT_EMOJIS.get(sport_code, "🏟️"),
                "venueName": str(row["venue_name"]),
                "status": str(row["status"]),
                "moderationStatus": str(row["moderation_status"]),
                "mergedIntoId": str(row["merged_into_id"]) if row.get("merged_into_id") else None,
                "submitterShortId": uid[-6:].upper() if uid else None,
                "privateBookingNotes": (
                    str(row["private_booking_notes"]) if row.get("private_booking_notes") else None
                ),
                "privateNotes": notes_by_req.get(rid, []),
                "latestUpdate": str(row.get("latest_update") or ""),
                "timeline": parsed_tl,
                "voteCount": int(row["vote_count"] or 0),
                "tagCounts": tags_by_req.get(rid, {}),
                "isSeed": bool(row.get("is_seed")),
                "createdAt": jsonable_datetime(row.get("created_at")),
                "updatedAt": jsonable_datetime(row.get("updated_at")),
            }
        )
    return {"items": items}


def approve_admin_request(
    connection: Connection,
    *,
    request_id: str,
    normalized_title: str | None,
    status: str | None,
    update_text: str | None,
    now: datetime,
) -> dict[str, Any]:
    try:
        return admin_approve_request(
            connection,
            request_id=request_id,
            normalized_title=normalized_title,
            status=status,
            update_text=update_text,
            now=now,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def update_admin_request_status(
    connection: Connection,
    *,
    request_id: str,
    status: str,
    update_text: str,
    now: datetime,
) -> dict[str, Any]:
    if not (update_text or "").strip():
        raise HTTPException(status_code=400, detail="请填写本次官方进度播报说明")
    try:
        return admin_update_request_status(
            connection,
            request_id=request_id,
            status=status,
            update_text=update_text,
            now=now,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def reject_admin_request(
    connection: Connection,
    *,
    request_id: str,
    reason: str | None,
    now: datetime,
) -> dict[str, Any]:
    row = (
        connection.execute(
            text("SELECT id, timeline_json FROM zacks_ios.venue_requests WHERE id = :rid"),
            {"rid": request_id},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="未找到该需求单")
    raw_tl = row["timeline_json"]
    timeline = (
        raw_tl
        if isinstance(raw_tl, list)
        else (json.loads(raw_tl) if isinstance(raw_tl, str) else [])
    )
    msg = (reason or "经审核未满足公示条件，暂未纳入公开榜。").strip()[:240]
    date_label = now.astimezone(SHANGHAI).strftime("%m/%d")
    timeline.insert(0, {"date": date_label, "text": msg})
    connection.execute(
        text(
            """
            UPDATE zacks_ios.venue_requests
            SET moderation_status = 'rejected',
                status = 'declined',
                latest_update = :msg,
                timeline_json = CAST(:timeline AS jsonb),
                updated_at = :now
            WHERE id = :rid
            """
        ),
        {
            "msg": msg,
            "timeline": json.dumps(timeline[:20], ensure_ascii=False),
            "now": now,
            "rid": request_id,
        },
    )
    return {
        "id": request_id,
        "moderationStatus": "rejected",
        "status": "declined",
        "latestUpdate": msg,
    }


def merge_admin_request(
    connection: Connection,
    *,
    source_request_id: str,
    target_request_id: str,
    now: datetime,
) -> dict[str, Any]:
    target = connection.execute(
        text(
            """
            SELECT id FROM zacks_ios.venue_requests
            WHERE id = :target AND moderation_status = 'approved'
            """
        ),
        {"target": target_request_id},
    ).scalar_one_or_none()
    if target is None:
        raise HTTPException(status_code=400, detail="目标主需求单必须是已审核通过的需求单")
    try:
        return admin_merge_request(
            connection,
            source_request_id=source_request_id,
            target_request_id=target_request_id,
            now=now,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def list_admin_reports(
    connection: Connection,
    *,
    status_filter: str = "open",
) -> dict[str, Any]:
    st = (status_filter or "open").strip().lower()
    where = "" if st == "all" else "WHERE r.status = :st"
    params = {} if st == "all" else {"st": st}
    rows = [
        dict(row)
        for row in connection.execute(
            text(
                f"""
                SELECT r.id, r.target_type, r.target_id, r.reporter_user_id,
                       r.reason, r.detail, r.status, r.created_at,
                       vr.venue_name, vr.city_name, vr.sport_name, vr.moderation_status AS target_moderation_status
                FROM zacks_ios.content_reports r
                LEFT JOIN zacks_ios.venue_requests vr
                  ON r.target_type = 'venue_request' AND vr.id = r.target_id
                {where}
                ORDER BY CASE WHEN r.status = 'open' THEN 0 ELSE 1 END ASC, r.created_at DESC
                LIMIT 100
                """
            ),
            params,
        ).mappings()
    ]
    items: list[dict[str, Any]] = []
    for row in rows:
        rep_uid = str(row["reporter_user_id"]) if row.get("reporter_user_id") else None
        items.append(
            {
                "id": str(row["id"]),
                "targetType": str(row["target_type"]),
                "targetId": str(row["target_id"]),
                "targetTitle": (
                    f"{row['city_name']} · {row['venue_name']}"
                    if row.get("venue_name")
                    else str(row["target_id"])
                ),
                "targetModerationStatus": (
                    str(row["target_moderation_status"])
                    if row.get("target_moderation_status")
                    else None
                ),
                "reporterShortId": rep_uid[-6:].upper() if rep_uid else None,
                "reason": str(row["reason"]),
                "detail": str(row["detail"]) if row.get("detail") else None,
                "status": str(row["status"]),
                "createdAt": jsonable_datetime(row["created_at"]),
            }
        )
    return {"items": items}


def resolve_admin_report(
    connection: Connection,
    *,
    report_id: str,
    action: str,
    note: str | None,
    now: datetime,
) -> dict[str, Any]:
    norm_action = (action or "").strip().lower()
    if norm_action not in {"dismiss", "remove_content"}:
        raise HTTPException(status_code=400, detail="不支持的举报处理动作")
    row = (
        connection.execute(
            text(
                """
                SELECT id, target_type, target_id, status
                FROM zacks_ios.content_reports
                WHERE id = :rid
                """
            ),
            {"rid": report_id},
        )
        .mappings()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="未找到该举报记录")

    if norm_action == "remove_content" and row["target_type"] == "venue_request":
        reject_admin_request(
            connection,
            request_id=str(row["target_id"]),
            reason=note or "经核查存在违规或重复信息，已下架处理。",
            now=now,
        )

    connection.execute(
        text(
            """
            UPDATE zacks_ios.content_reports
            SET status = 'resolved'
            WHERE id = :rid
               OR (:remove_all = true AND target_type = :tt AND target_id = :tid AND status = 'open')
            """
        ),
        {
            "rid": report_id,
            "remove_all": norm_action == "remove_content",
            "tt": str(row["target_type"]),
            "tid": str(row["target_id"]),
        },
    )
    return {"id": report_id, "status": "resolved", "action": norm_action}


def list_admin_ios_users(
    connection: Connection,
    *,
    query: str | None,
    now: datetime,
) -> dict[str, Any]:
    shanghai_today = now.astimezone(SHANGHAI).date()
    params: dict[str, Any] = {"now": now, "today": shanghai_today}
    filter_sql = ""
    if query and query.strip():
        q = query.strip().lstrip("#")
        filter_sql = "AND (u.id ILIKE :q OR RIGHT(UPPER(u.id), 6) ILIKE :q)"
        params["q"] = f"%{q}%"

    rows = [
        dict(r)
        for r in connection.execute(
            text(
                f"""
                SELECT
                    u.id,
                    u.sound_preference,
                    u.created_at,
                    u.last_active_at,
                    e.tier,
                    e.source,
                    e.expires_at,
                    e.grace_period_expires_at,
                    e.auto_renew_status,
                    EXISTS (
                        SELECT 1 FROM zacks_ios.admin_users a WHERE a.user_id = u.id
                    ) AS is_admin,
                    (
                        SELECT count(*)
                        FROM zacks_ios.subscriptions s
                        WHERE s.user_id = u.id
                          AND s.active = true
                          AND s.paused_by_downgrade = false
                          AND s.active_until > :now
                    ) AS active_subs,
                    (
                        SELECT count(*)
                        FROM zacks_ios.push_devices d
                        WHERE d.user_id = u.id
                          AND d.revoked_at IS NULL
                          AND d.notifications_authorized = true
                    ) AS active_devices,
                    COALESCE((
                        SELECT used_count
                        FROM zacks_ios.push_daily_claims c
                        WHERE c.user_id = u.id AND c.shanghai_day = :today
                    ), 0) AS pushes_today
                FROM zacks_ios.users u
                LEFT JOIN zacks_ios.entitlements e ON e.user_id = u.id
                WHERE u.status = 'active'
                {filter_sql}
                ORDER BY u.last_active_at DESC
                LIMIT 100
                """
            ),
            params,
        ).mappings()
    ]
    users: list[dict[str, Any]] = []
    for row in rows:
        uid = str(row["id"])
        expires_at = row.get("expires_at")
        grace_at = row.get("grace_period_expires_at")
        eff_until = max(
            (dt for dt in (expires_at, grace_at) if isinstance(dt, datetime)),
            default=None,
        )
        pro_active = bool(row.get("tier") == "pro" and eff_until and eff_until > now)
        users.append(
            {
                "userId": uid,
                "shortId": uid[-6:].upper(),
                "tier": "pro" if pro_active else "free",
                "entitlementSource": str(row.get("source") or "none"),
                "expiresAt": jsonable_datetime(eff_until),
                "autoRenewStatus": bool(row.get("auto_renew_status")) if pro_active else False,
                "isAdmin": bool(row.get("is_admin")),
                "activeSubscriptions": int(row.get("active_subs") or 0),
                "activeDevices": int(row.get("active_devices") or 0),
                "pushesToday": int(row.get("pushes_today") or 0),
                "soundPreference": str(row.get("sound_preference") or "pure_rally"),
                "createdAt": jsonable_datetime(row.get("created_at")),
                "lastActiveAt": jsonable_datetime(row.get("last_active_at")),
            }
        )
    return {"users": users}


def set_admin_comp_pro(
    connection: Connection,
    *,
    target_user_id: str,
    action: str,
    duration_days: int = 0,
    now: datetime,
) -> dict[str, Any]:
    norm_action = (action or "").strip().lower()
    if norm_action not in {"grant", "revoke"}:
        raise HTTPException(status_code=400, detail="动作必须是 grant 或 revoke")
    lookup = target_user_id.strip().lstrip("#")
    user_row = (
        connection.execute(
            text(
                """
                SELECT id FROM zacks_ios.users
                WHERE status = 'active' AND (id = :raw OR RIGHT(UPPER(id), 6) = UPPER(:raw))
                LIMIT 2
                """
            ),
            {"raw": lookup},
        )
        .mappings()
        .all()
    )
    if not user_row:
        raise HTTPException(status_code=404, detail="未找到对应的活跃 iOS 球友账号")
    if len(user_row) > 1:
        raise HTTPException(status_code=400, detail="匹配到多个账号，请使用完整 userId")
    uid = str(user_row[0]["id"])

    ent = (
        connection.execute(
            text(
                """
                SELECT tier, source, expires_at, grace_period_expires_at
                FROM zacks_ios.entitlements
                WHERE user_id = :uid
                """
            ),
            {"uid": uid},
        )
        .mappings()
        .first()
    )
    if ent is not None and ent["source"] == "apple_iap" and ent["tier"] == "pro":
        eff_until = max(
            (
                dt
                for dt in (ent.get("expires_at"), ent.get("grace_period_expires_at"))
                if isinstance(dt, datetime)
            ),
            default=None,
        )
        if eff_until and eff_until > now:
            raise HTTPException(
                status_code=409,
                detail="该球友当前拥有有效的 Apple IAP 付费订阅，不能通过内部体验开关覆盖",
            )

    if norm_action == "grant":
        if duration_days < 0 or duration_days > 3650:
            raise HTTPException(status_code=400, detail="体验天数须在 0（永久）到 3650 之间")
        expires_at = (
            _PERMANENT_COMP_EXPIRY if duration_days == 0 else now + timedelta(days=duration_days)
        )
        connection.execute(
            text(
                """
                INSERT INTO zacks_ios.entitlements(
                    user_id, tier, source, product_id, expires_at,
                    grace_period_expires_at, auto_renew_status, environment, updated_at
                )
                VALUES (
                    :uid, 'pro', 'owner_comp', NULL, :expires_at,
                    NULL, false, 'Internal', :now
                )
                ON CONFLICT (user_id) DO UPDATE
                SET tier = 'pro',
                    source = 'owner_comp',
                    product_id = NULL,
                    expires_at = :expires_at,
                    grace_period_expires_at = NULL,
                    auto_renew_status = false,
                    environment = 'Internal',
                    updated_at = :now
                """
            ),
            {"uid": uid, "expires_at": expires_at, "now": now},
        )
        connection.execute(
            text(
                """
                UPDATE zacks_ios.subscriptions
                SET paused_by_downgrade = false, updated_at = :now
                WHERE user_id = :uid AND active = true AND paused_by_downgrade = true
                """
            ),
            {"uid": uid, "now": now},
        )
        return {
            "userId": uid,
            "shortId": uid[-6:].upper(),
            "tier": "pro",
            "source": "owner_comp",
            "expiresAt": jsonable_datetime(expires_at),
            "message": f"已为球友 #{uid[-6:].upper()} 开通内部体验 Pro",
        }

    connection.execute(
        text(
            """
            UPDATE zacks_ios.entitlements
            SET tier = 'free',
                source = 'none',
                expires_at = NULL,
                grace_period_expires_at = NULL,
                auto_renew_status = false,
                environment = NULL,
                updated_at = :now
            WHERE user_id = :uid
            """
        ),
        {"uid": uid, "now": now},
    )
    # Same free-tier clamp as ASSN/verify downgrade: pause Pro-only auto_renew rules and
    # excess free-eligible rules so matching cannot keep delivering Pro-scale alerts.
    clamp_subscriptions_for_free_tier(connection, user_id=uid, now=now)
    return {
        "userId": uid,
        "shortId": uid[-6:].upper(),
        "tier": "free",
        "source": "none",
        "expiresAt": None,
        "message": f"已取消球友 #{uid[-6:].upper()} 的内部体验 Pro",
    }
