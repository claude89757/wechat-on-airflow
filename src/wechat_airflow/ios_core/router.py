"""FastAPI router for the native iOS app (`/zacks-api/api/ios/*`)."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import text

from wechat_airflow.host_core.database import transaction
from wechat_airflow.host_core.domain import (
    SHANGHAI,
    VENUES,
    active_venue_status,
    jsonable_datetime,
    utc_now,
)

from .admin_service import (
    approve_admin_request,
    get_ios_admin_overview,
    list_admin_ios_users,
    list_admin_reports,
    list_admin_requests,
    merge_admin_request,
    reject_admin_request,
    resolve_admin_report,
    set_admin_comp_pro,
    update_admin_request_status,
)
from .apns import DEFAULT_SOUND_PREFERENCE
from .apple_auth import AppleAuthClient, AppleAuthError, HttpAppleAuthClient
from .auth_service import (
    IosPrincipal,
    delete_account,
    load_stored_apple_refresh_token,
    load_user_profile,
    logout_device,
    normalize_device_id,
    require_active_user,
    require_ios_admin,
    rotate_refresh_token,
    sign_in_with_apple,
    verify_access_token,
)
from .database import IOS_SCHEMA_REVISION, ensure_ios_schema, ios_schema_ready
from .demand_service import (
    block_user,
    build_catalog_payload,
    create_venue_request,
    find_similar_requests,
    get_venue_request_detail,
    list_venue_requests,
    report_content,
    resolve_active_catalog_entry,
    submit_private_note,
    toggle_request_tag,
    toggle_request_vote,
)
from .domain import (
    booking_channel_for_venue,
    resolve_inspection_window,
    resolve_lulu_status,
    subscription_products_payload,
    tier_policy_payload,
)
from .iap_service import process_apple_notification_v2, verify_and_record_transaction
from .jwt_crypto import encrypt_secret
from .settings import IosSettings, load_ios_settings
from .subscriptions_service import (
    create_subscription,
    delete_subscription,
    enqueue_self_test_push,
    list_alert_history,
    list_subscriptions_and_pauses,
    register_push_device,
    update_date_pauses,
    update_preferences,
)
from .widget_service import build_widget_summary

IOS_API_PREFIX = "/zacks-api/api/ios"
router = APIRouter(prefix=IOS_API_PREFIX, tags=["ios"])

_APPLE_CLIENT_CACHE: tuple[IosSettings, HttpAppleAuthClient] | None = None


def _ios_settings() -> IosSettings:
    return load_ios_settings()


def _apple_auth_client(settings: IosSettings) -> AppleAuthClient:
    global _APPLE_CLIENT_CACHE
    if _APPLE_CLIENT_CACHE is None or _APPLE_CLIENT_CACHE[0] != settings:
        _APPLE_CLIENT_CACHE = (settings, HttpAppleAuthClient(settings))
    return _APPLE_CLIENT_CACHE[1]


def _principal(
    request: Request,
    *,
    settings: IosSettings,
    now: datetime,
    required: bool,
) -> IosPrincipal | None:
    authorization = request.headers.get("authorization", "").strip()
    if not authorization:
        if required:
            raise HTTPException(status_code=401, detail="请先通过 Apple 账号登录")
        return None
    parts = authorization.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise HTTPException(status_code=401, detail="请先通过 Apple 账号登录")
    token = parts[1].strip()
    # Whenever a caller explicitly supplies a Bearer token (even on optional routes like
    # /bootstrap), an expired or invalid token MUST return 401 so iOS auto-refresh runs.
    return verify_access_token(token, settings=settings, now=now)


def _serialize_slot(row: dict[str, Any]) -> dict[str, Any]:
    raw_date = row["booking_date"]
    booking_date = raw_date.isoformat() if isinstance(raw_date, date) else str(raw_date)
    return {
        "eventKey": str(row["event_key"]),
        "venueId": str(row["venue_id"]),
        "courtName": str(row["court_name"]),
        "bookingDate": booking_date,
        "startTime": str(row["start_time"]),
        "endTime": str(row["end_time"]),
        "firstObservedAt": jsonable_datetime(row["first_observed_at"]),
        "lastObservedAt": jsonable_datetime(row["last_observed_at"]),
    }


class AppleSignInRequest(BaseModel):
    identityToken: str
    rawNonce: str | None = None
    authorizationCode: str | None = None
    deviceId: str


class RefreshTokenRequest(BaseModel):
    refreshToken: str
    deviceId: str


class DeleteAccountRequest(BaseModel):
    confirm: bool = False
    authorizationCode: str | None = None


class RegisterApnsDeviceRequest(BaseModel):
    deviceId: str | None = None
    apnsToken: str
    apnsEnvironment: str = "production"
    appVersion: str | None = None
    iosVersion: str | None = None
    notificationsAuthorized: bool = True


class UpdatePreferencesRequest(BaseModel):
    quietHoursStart: int | None = None
    quietHoursEnd: int | None = None
    weatherGateEnabled: bool = True
    soundPreference: str = DEFAULT_SOUND_PREFERENCE
    timeSensitiveEnabled: bool = True


class CreateVenueRequestPayload(BaseModel):
    cityCode: str | None = None
    cityName: str
    sportType: str = "tennis"
    venueName: str
    privateBookingNotes: str | None = None


class PrivateNotePayload(BaseModel):
    noteText: str


class ContentReportPayload(BaseModel):
    reason: str
    detail: str | None = None
    targetType: str = "venue_request"


class BlockUserPayload(BaseModel):
    blockedUserId: str


class AdminApproveRequestPayload(BaseModel):
    title: str | None = None
    status: str | None = None
    updateText: str | None = None


class AdminUpdateStatusPayload(BaseModel):
    status: str
    updateText: str


class AdminRejectRequestPayload(BaseModel):
    reason: str | None = None


class AdminMergeRequestPayload(BaseModel):
    targetRequestId: str


class AdminResolveReportPayload(BaseModel):
    action: str
    note: str | None = None


class AdminCompProPayload(BaseModel):
    action: str
    durationDays: int = 0


class CreateSubscriptionRequest(BaseModel):
    venueIds: list[str]
    startTime: str
    endTime: str
    weekdays: list[int] = Field(default_factory=lambda: [1, 2, 3, 4, 5, 6, 7])
    termCode: str | None = None


class DatePausesRequest(BaseModel):
    action: str
    dates: list[str]


class VerifyIapTransactionRequest(BaseModel):
    signedTransactionInfo: str


class AppleServerNotificationRequest(BaseModel):
    signedPayload: str


@router.get("/healthz")
def ios_healthz() -> dict[str, Any]:
    ensure_ios_schema()
    schema_ready = ios_schema_ready()
    settings = _ios_settings()
    with transaction() as connection:
        push_enabled = bool(
            connection.execute(
                text("SELECT push_enabled FROM zacks_ios.runtime_control WHERE singleton = true")
            ).scalar_one()
        )
    return {
        "ok": schema_ready,
        "service": "zacks-ios-api",
        "deploymentCommit": settings.deployment_commit,
        "schemaReady": schema_ready,
        "schemaRevision": IOS_SCHEMA_REVISION,
        "pushEnabled": push_enabled,
        "generatedAt": utc_now().isoformat(),
    }


@router.get("/bootstrap")
def ios_bootstrap(
    request: Request,
    city: str | None = None,
    sport: str | None = None,
) -> dict[str, Any]:
    """Guest-friendly bootstrap payload with optional Apple-authenticated summary."""
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    active_entry = resolve_active_catalog_entry(city, sport)
    active_venue_ids = set(active_entry.venue_ids())
    principal = _principal(request, settings=settings, now=now, required=False)
    inspection_window = resolve_inspection_window(now)
    shanghai_today = now.astimezone(SHANGHAI).date()

    with transaction() as connection:
        catalog_payload = build_catalog_payload(
            connection, comments_mode=settings.demand_comments_mode
        )
        venue_rows = [
            dict(row)
            for row in connection.execute(
                text(
                    """
                    SELECT venue_id, venue_name, healthy, last_inspection_at, last_notification_at
                    FROM zacks.venue_status
                    ORDER BY venue_name ASC, venue_id ASC
                    """
                )
            ).mappings()
        ]
        slot_rows = [
            dict(row)
            for row in connection.execute(
                text(
                    """
                    SELECT o.event_key, o.venue_id, o.court_name, o.booking_date, o.start_time, o.end_time,
                           o.first_observed_at, o.last_observed_at
                    FROM zacks.observed_slots o
                    WHERE EXISTS (
                        SELECT 1 FROM zacks.current_availability ca WHERE ca.event_key = o.event_key
                    )
                      AND (o.booking_date + CAST(o.start_time AS time)) AT TIME ZONE 'Asia/Shanghai' > :now
                    ORDER BY o.booking_date ASC, o.start_time ASC, o.court_name ASC
                    """
                ),
                {"now": now},
            ).mappings()
        ]
        push_enabled = bool(
            connection.execute(
                text("SELECT push_enabled FROM zacks_ios.runtime_control WHERE singleton = true")
            ).scalar_one()
        )

        identity_payload: dict[str, Any] = {
            "authenticated": False,
            "userId": None,
            "shortId": None,
            "tier": "free",
            "isAdmin": False,
            "adminSummary": None,
            "activeSubscriptions": 0,
            "pushesToday": 0,
            "preferences": None,
            "entitlement": None,
        }
        if principal is not None:
            profile = load_user_profile(connection, user_id=principal.user_id, now=now)
            if profile is None:
                raise HTTPException(status_code=401, detail="账号不可用或已注销，请重新登录")
            active_subs = int(
                connection.execute(
                    text(
                        """
                        SELECT count(*)
                        FROM zacks_ios.subscriptions
                        WHERE user_id = :user_id
                          AND active = true
                          AND paused_by_downgrade = false
                          AND active_until > :now
                          AND (auto_renew = false OR :tier = 'pro')
                        """
                    ),
                    {"user_id": principal.user_id, "now": now, "tier": profile["tier"]},
                ).scalar_one()
            )
            pushes_today = int(
                connection.execute(
                    text(
                        """
                        SELECT COALESCE(used_count, 0)
                        FROM zacks_ios.push_daily_claims
                        WHERE user_id = :user_id AND shanghai_day = :today
                        """
                    ),
                    {"user_id": principal.user_id, "today": shanghai_today},
                ).scalar_one_or_none()
                or 0
            )
            admin_summary: dict[str, int] | None = None
            if profile.get("isAdmin"):
                ov = get_ios_admin_overview(
                    connection, now=now, comments_mode=settings.demand_comments_mode
                )
                admin_summary = {
                    "pendingRequests": int(ov["pendingRequests"]),
                    "openReports": int(ov["openReports"]),
                }
            identity_payload = {
                "authenticated": True,
                "userId": profile["userId"],
                "shortId": profile["shortId"],
                "tier": profile["tier"],
                "isAdmin": bool(profile.get("isAdmin")),
                "adminSummary": admin_summary,
                "activeSubscriptions": active_subs,
                "pushesToday": pushes_today,
                "preferences": profile["preferences"],
                "entitlement": profile["entitlement"],
            }

    try:
        visible_venues = active_venue_status(venue_rows)
    except ValueError:
        raise HTTPException(status_code=503, detail="场馆目录暂不可用") from None

    slots_by_venue: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for slot_row in slot_rows:
        venue_id = str(slot_row["venue_id"])
        if venue_id in VENUES:
            slots_by_venue[venue_id].append(_serialize_slot(slot_row))

    venues: list[dict[str, Any]] = []
    total_available_slots = 0
    venues_with_slots = 0
    for row in visible_venues:
        venue_id = str(row["venue_id"])
        if venue_id not in active_venue_ids:
            continue
        venue_slots = slots_by_venue.get(venue_id, [])
        slot_count = len(venue_slots)
        total_available_slots += slot_count
        if slot_count > 0:
            venues_with_slots += 1
        venues.append(
            {
                "id": venue_id,
                "name": str(row["venue_name"]),
                "healthy": bool(row["healthy"]),
                "lastInspectionAt": jsonable_datetime(row["last_inspection_at"]),
                "lastNotificationAt": jsonable_datetime(row["last_notification_at"]),
                "availableSlotCount": slot_count,
                "availableSlots": venue_slots,
                "bookingChannel": booking_channel_for_venue(venue_id).to_dict(),
            }
        )

    venues.sort(key=lambda item: (-item["availableSlotCount"], item["name"], item["id"]))
    healthy_venues = sum(1 for item in venues if item["healthy"])
    lulu = resolve_lulu_status(
        service_online=True,
        healthy_venues=healthy_venues,
        total_venues=len(venues),
        authenticated=bool(identity_payload["authenticated"]),
        subscription_count=int(identity_payload["activeSubscriptions"]),
        pushes_today=int(identity_payload["pushesToday"]),
        available_slot_count=total_available_slots,
        is_off_hours=inspection_window.is_off_hours,
    )

    return {
        "generatedAt": now.isoformat(),
        "service": {
            "pushEnabled": push_enabled,
            "minimumIosVersion": "17.0",
        },
        "inspectionWindow": inspection_window.to_dict(),
        "lulu": lulu.to_dict(),
        "metrics": {
            "totalVenues": len(venues),
            "healthyVenues": healthy_venues,
            "venuesWithSlots": venues_with_slots,
            "totalAvailableSlots": total_available_slots,
        },
        "tierPolicy": tier_policy_payload(),
        "subscriptionCatalog": subscription_products_payload(),
        "activeSelection": active_entry.to_dict(),
        "catalog": catalog_payload,
        "identity": identity_payload,
        "venues": venues,
    }


@router.get("/catalog")
def ios_catalog() -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    with transaction() as connection:
        catalog = build_catalog_payload(connection, comments_mode=settings.demand_comments_mode)
    return {"generatedAt": now.isoformat(), **catalog}


@router.get("/requests")
def ios_list_requests(
    request: Request,
    status: str | None = None,
    city: str | None = None,
    sport: str | None = None,
    mine: bool = False,
    q: str | None = None,
) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=False)
    with transaction() as connection:
        return list_venue_requests(
            connection,
            user_id=principal.user_id if principal else None,
            status_filter=status,
            city_code=city,
            sport_type=sport,
            mine_only=mine,
            query=q,
            comments_mode=settings.demand_comments_mode,
        )


@router.get("/requests/similar")
def ios_similar_requests(
    q: str = "",
    city: str | None = None,
    sport: str | None = None,
) -> dict[str, Any]:
    ensure_ios_schema()
    with transaction() as connection:
        matches = find_similar_requests(
            connection,
            query=q,
            city_name_or_code=city,
            sport_type=sport,
        )
    return {"matches": matches}


@router.get("/requests/{request_id}")
def ios_get_request(request_id: str, request: Request) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=False)
    with transaction() as connection:
        return get_venue_request_detail(
            connection,
            request_id=request_id,
            user_id=principal.user_id if principal else None,
            comments_mode=settings.demand_comments_mode,
        )


@router.post("/requests", status_code=201)
def ios_create_request(
    request: Request,
    body: CreateVenueRequestPayload,
) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        return create_venue_request(
            connection,
            user_id=principal.user_id,
            payload=body.model_dump(),
            now=now,
        )


@router.post("/requests/{request_id}/vote")
def ios_toggle_request_vote(request_id: str, request: Request) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        return toggle_request_vote(
            connection,
            request_id=request_id,
            user_id=principal.user_id,
            now=now,
        )


@router.post("/requests/{request_id}/tags/{tag_code}")
def ios_toggle_request_tag(
    request_id: str,
    tag_code: str,
    request: Request,
) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        return toggle_request_tag(
            connection,
            request_id=request_id,
            user_id=principal.user_id,
            tag_code=tag_code,
            now=now,
        )


@router.post("/requests/{request_id}/notes", status_code=201)
def ios_submit_private_note(
    request_id: str,
    request: Request,
    body: PrivateNotePayload,
) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        return submit_private_note(
            connection,
            request_id=request_id,
            user_id=principal.user_id,
            note_text=body.noteText,
            now=now,
        )


@router.post("/requests/{request_id}/report", status_code=201)
def ios_report_request(
    request_id: str,
    request: Request,
    body: ContentReportPayload,
) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        return report_content(
            connection,
            target_type=body.targetType,
            target_id=request_id,
            reporter_user_id=principal.user_id,
            reason=body.reason,
            detail=body.detail,
            now=now,
        )


@router.post("/blocks", status_code=201)
def ios_block_user(
    request: Request,
    body: BlockUserPayload,
) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        return block_user(
            connection,
            blocker_user_id=principal.user_id,
            blocked_user_id=body.blockedUserId,
            now=now,
        )


@router.get("/admin/overview")
def ios_admin_overview(request: Request) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        require_ios_admin(connection, user_id=principal.user_id)
        return get_ios_admin_overview(
            connection, now=now, comments_mode=settings.demand_comments_mode
        )


@router.get("/admin/requests")
def ios_admin_list_requests(
    request: Request,
    moderation: str = "all",
    status: str | None = None,
) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        require_ios_admin(connection, user_id=principal.user_id)
        return list_admin_requests(connection, moderation_filter=moderation, status_filter=status)


@router.post("/admin/requests/{request_id}/approve")
def ios_admin_approve_request(
    request_id: str,
    request: Request,
    body: AdminApproveRequestPayload,
) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        require_ios_admin(connection, user_id=principal.user_id)
        return approve_admin_request(
            connection,
            request_id=request_id,
            normalized_title=body.title,
            status=body.status,
            update_text=body.updateText,
            now=now,
        )


@router.post("/admin/requests/{request_id}/status")
def ios_admin_update_request_status(
    request_id: str,
    request: Request,
    body: AdminUpdateStatusPayload,
) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        require_ios_admin(connection, user_id=principal.user_id)
        return update_admin_request_status(
            connection,
            request_id=request_id,
            status=body.status,
            update_text=body.updateText,
            now=now,
        )


@router.post("/admin/requests/{request_id}/reject")
def ios_admin_reject_request(
    request_id: str,
    request: Request,
    body: AdminRejectRequestPayload,
) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        require_ios_admin(connection, user_id=principal.user_id)
        return reject_admin_request(
            connection,
            request_id=request_id,
            reason=body.reason,
            now=now,
        )


@router.post("/admin/requests/{request_id}/merge")
def ios_admin_merge_request(
    request_id: str,
    request: Request,
    body: AdminMergeRequestPayload,
) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        require_ios_admin(connection, user_id=principal.user_id)
        return merge_admin_request(
            connection,
            source_request_id=request_id,
            target_request_id=body.targetRequestId,
            now=now,
        )


@router.get("/admin/reports")
def ios_admin_list_reports(request: Request, status: str = "open") -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        require_ios_admin(connection, user_id=principal.user_id)
        return list_admin_reports(connection, status_filter=status)


@router.post("/admin/reports/{report_id}/resolve")
def ios_admin_resolve_report(
    report_id: str,
    request: Request,
    body: AdminResolveReportPayload,
) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        require_ios_admin(connection, user_id=principal.user_id)
        return resolve_admin_report(
            connection,
            report_id=report_id,
            action=body.action,
            note=body.note,
            now=now,
        )


@router.get("/admin/users")
def ios_admin_list_users(request: Request, q: str | None = None) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        require_ios_admin(connection, user_id=principal.user_id)
        return list_admin_ios_users(connection, query=q, now=now)


@router.post("/admin/users/{target_user_id}/pro")
def ios_admin_set_user_pro(
    target_user_id: str,
    request: Request,
    body: AdminCompProPayload,
) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        require_ios_admin(connection, user_id=principal.user_id)
        return set_admin_comp_pro(
            connection,
            target_user_id=target_user_id,
            action=body.action,
            duration_days=body.durationDays,
            now=now,
        )


@router.get("/venues/{venue_id}/slots")
def ios_venue_slots(venue_id: str) -> dict[str, Any]:
    """Return live future slots and booking channel for a single active venue."""
    if venue_id not in VENUES:
        raise HTTPException(status_code=404, detail="场馆不存在或已下线")
    ensure_ios_schema()
    now = utc_now()
    with transaction() as connection:
        venue_row = (
            connection.execute(
                text(
                    """
                    SELECT venue_id, venue_name, healthy, last_inspection_at, last_notification_at
                    FROM zacks.venue_status
                    WHERE venue_id = :venue_id
                    """
                ),
                {"venue_id": venue_id},
            )
            .mappings()
            .first()
        )
        if venue_row is None:
            raise HTTPException(status_code=404, detail="场馆状态暂不可用")
        slot_rows = [
            dict(row)
            for row in connection.execute(
                text(
                    """
                    SELECT o.event_key, o.venue_id, o.court_name, o.booking_date, o.start_time, o.end_time,
                           o.first_observed_at, o.last_observed_at
                    FROM zacks.observed_slots o
                    WHERE o.venue_id = :venue_id
                      AND EXISTS (
                          SELECT 1 FROM zacks.current_availability ca WHERE ca.event_key = o.event_key
                      )
                      AND (o.booking_date + CAST(o.start_time AS time)) AT TIME ZONE 'Asia/Shanghai' > :now
                    ORDER BY o.booking_date ASC, o.start_time ASC, o.court_name ASC
                    """
                ),
                {"venue_id": venue_id, "now": now},
            ).mappings()
        ]
    slots = [_serialize_slot(row) for row in slot_rows]
    return {
        "generatedAt": now.isoformat(),
        "venue": {
            "id": str(venue_row["venue_id"]),
            "name": str(venue_row["venue_name"]),
            "healthy": bool(venue_row["healthy"]),
            "lastInspectionAt": jsonable_datetime(venue_row["last_inspection_at"]),
            "lastNotificationAt": jsonable_datetime(venue_row["last_notification_at"]),
            "availableSlotCount": len(slots),
            "availableSlots": slots,
            "bookingChannel": booking_channel_for_venue(venue_id).to_dict(),
        },
    }


@router.post("/auth/apple")
def ios_auth_apple(body: AppleSignInRequest) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    apple_client = _apple_auth_client(settings)
    normalized_device = normalize_device_id(body.deviceId)
    if not body.identityToken.strip():
        raise HTTPException(status_code=400, detail="缺少 Apple 登录凭证")
    # Perform outbound Apple JWKS/token HTTP calls outside the PostgreSQL transaction.
    try:
        verified = apple_client.verify_identity_token(
            body.identityToken.strip(),
            raw_nonce=body.rawNonce.strip() if body.rawNonce and body.rawNonce.strip() else None,
            now=now,
        )
    except AppleAuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    encrypted_apple_refresh: str | None = None
    if (
        body.authorizationCode
        and body.authorizationCode.strip()
        and settings.siwa_revoke_configured
    ):
        try:
            apple_refresh = apple_client.exchange_authorization_code(
                body.authorizationCode.strip(),
                now=now,
            )
        except AppleAuthError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        if apple_refresh:
            encrypted_apple_refresh = encrypt_secret(
                apple_refresh, settings.apple_refresh_fernet_key
            )

    with transaction() as connection:
        return sign_in_with_apple(
            connection,
            identity_token=body.identityToken,
            raw_nonce=body.rawNonce,
            authorization_code=body.authorizationCode,
            device_id=normalized_device,
            settings=settings,
            apple_client=apple_client,
            now=now,
            verified_identity=verified,
            encrypted_apple_refresh=encrypted_apple_refresh,
            skip_apple_http=True,
        )


@router.post("/auth/refresh")
def ios_auth_refresh(body: RefreshTokenRequest) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    with transaction() as connection:
        result = rotate_refresh_token(
            connection,
            refresh_token=body.refreshToken,
            device_id=body.deviceId,
            settings=settings,
            now=now,
            raise_on_replay=False,
        )
    if result.get("_replayDetected"):
        raise HTTPException(status_code=401, detail="检测到异常令牌重用，请重新登录")
    return result


@router.post("/auth/logout")
def ios_auth_logout(request: Request) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        return logout_device(
            connection,
            user_id=principal.user_id,
            device_id=principal.device_id,
            now=now,
        )


@router.delete("/account")
def ios_delete_account(request: Request, body: DeleteAccountRequest) -> dict[str, Any]:
    if not body.confirm:
        raise HTTPException(status_code=400, detail="注销账号必须明确确认 (confirm=true)")
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    apple_client = _apple_auth_client(settings)

    # Always verify active user (and load stored Apple refresh token if needed)
    # in a short transaction before invoking any outbound Apple HTTP calls.
    apple_token_revoked: bool | None = None
    if settings.siwa_revoke_configured:
        stored_refresh: str | None = None
        has_auth_code = bool(body.authorizationCode and body.authorizationCode.strip())
        with transaction() as connection:
            if has_auth_code:
                require_active_user(connection, user_id=principal.user_id)
            else:
                stored_refresh = load_stored_apple_refresh_token(
                    connection, user_id=principal.user_id, settings=settings
                )
        apple_refresh_plain: str | None = stored_refresh
        if has_auth_code:
            assert body.authorizationCode is not None
            try:
                apple_refresh_plain = apple_client.exchange_authorization_code(
                    body.authorizationCode.strip(),
                    now=now,
                )
            except AppleAuthError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
        if apple_refresh_plain:
            try:
                apple_client.revoke_refresh_token(apple_refresh_plain, now=now)
                apple_token_revoked = True
            except AppleAuthError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
        else:
            apple_token_revoked = False

    with transaction() as connection:
        return delete_account(
            connection,
            user_id=principal.user_id,
            authorization_code=body.authorizationCode,
            settings=settings,
            apple_client=apple_client,
            now=now,
            apple_token_already_revoked=apple_token_revoked,
        )


@router.put("/devices/apns")
def ios_register_apns_device(
    request: Request,
    body: RegisterApnsDeviceRequest,
) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        return register_push_device(
            connection,
            user_id=principal.user_id,
            device_id=principal.device_id,
            payload=body.model_dump(),
            now=now,
        )


@router.patch("/preferences")
def ios_update_preferences(
    request: Request,
    body: UpdatePreferencesRequest,
) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        return update_preferences(
            connection,
            user_id=principal.user_id,
            payload=body.model_dump(),
            now=now,
            provided_fields=set(body.model_fields_set),
        )


@router.post("/push/test")
def ios_self_test_push(request: Request) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        return enqueue_self_test_push(
            connection,
            user_id=principal.user_id,
            device_id=principal.device_id,
            now=now,
            apns_configured=settings.apns_configured,
            require_push_enabled=True,
        )


@router.get("/subscriptions")
def ios_list_subscriptions(request: Request) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        return list_subscriptions_and_pauses(connection, user_id=principal.user_id, now=now)


@router.post("/subscriptions", status_code=201)
def ios_create_subscription(
    request: Request,
    body: CreateSubscriptionRequest,
) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        return create_subscription(
            connection,
            user_id=principal.user_id,
            payload=body.model_dump(),
            now=now,
        )


@router.delete("/subscriptions/{subscription_id}")
def ios_delete_subscription(subscription_id: str, request: Request) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        return delete_subscription(
            connection,
            user_id=principal.user_id,
            subscription_id=subscription_id,
            now=now,
        )


@router.get("/notification-pauses")
def ios_get_notification_pauses(request: Request) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        data = list_subscriptions_and_pauses(connection, user_id=principal.user_id, now=now)
    return {"serverDate": data["serverDate"], "pausedDates": data["pausedDates"]}


@router.post("/notification-pauses")
def ios_post_notification_pauses(request: Request, body: DatePausesRequest) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        return update_date_pauses(
            connection,
            user_id=principal.user_id,
            action=body.action,
            raw_dates=body.dates,
            now=now,
        )


@router.get("/alerts/history")
def ios_alerts_history(request: Request) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        items = list_alert_history(connection, user_id=principal.user_id, now=now)
    return {"generatedAt": now.isoformat(), "alerts": items}


@router.post("/iap/verify")
def ios_iap_verify(request: Request, body: VerifyIapTransactionRequest) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        return verify_and_record_transaction(
            connection,
            user_id=principal.user_id,
            signed_transaction_jws=body.signedTransactionInfo,
            settings=settings,
            now=now,
        )


@router.post("/apple/notifications")
def ios_apple_notifications(body: AppleServerNotificationRequest) -> dict[str, Any]:
    """App Store Server Notifications V2 webhook (authenticated by Apple x5c JWS signature)."""
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    with transaction() as connection:
        return process_apple_notification_v2(
            connection,
            signed_payload=body.signedPayload,
            settings=settings,
            now=now,
        )


@router.get("/widget/summary")
def ios_widget_summary(request: Request) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=True)
    assert principal is not None
    with transaction() as connection:
        return build_widget_summary(connection, user_id=principal.user_id, now=now)
