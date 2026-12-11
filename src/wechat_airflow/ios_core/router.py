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

from .apple_auth import AppleAuthClient, HttpAppleAuthClient
from .auth_service import (
    IosPrincipal,
    delete_account,
    load_user_profile,
    logout_device,
    rotate_refresh_token,
    sign_in_with_apple,
    verify_access_token,
)
from .database import IOS_SCHEMA_REVISION, ensure_ios_schema, ios_schema_ready
from .domain import (
    booking_channel_for_venue,
    resolve_inspection_window,
    resolve_lulu_status,
    subscription_products_payload,
    tier_policy_payload,
)
from .iap_service import process_apple_notification_v2, verify_and_record_transaction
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
    authorization = request.headers.get("authorization", "")
    if not authorization.startswith("Bearer "):
        if required:
            raise HTTPException(status_code=401, detail="请先通过 Apple 账号登录")
        return None
    token = authorization[7:].strip()
    if not token:
        if required:
            raise HTTPException(status_code=401, detail="请先通过 Apple 账号登录")
        return None
    try:
        return verify_access_token(token, settings=settings, now=now)
    except HTTPException:
        if required:
            raise
        return None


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
    soundPreference: str = "tennis_pop"
    timeSensitiveEnabled: bool = True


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
    with transaction() as connection:
        push_enabled = bool(
            connection.execute(
                text("SELECT push_enabled FROM zacks_ios.runtime_control WHERE singleton = true")
            ).scalar_one()
        )
    return {
        "ok": schema_ready,
        "service": "zacks-ios-api",
        "schemaReady": schema_ready,
        "schemaRevision": IOS_SCHEMA_REVISION,
        "pushEnabled": push_enabled,
        "generatedAt": utc_now().isoformat(),
    }


@router.get("/bootstrap")
def ios_bootstrap(request: Request) -> dict[str, Any]:
    """Guest-friendly bootstrap payload with optional Apple-authenticated summary."""
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    principal = _principal(request, settings=settings, now=now, required=False)
    inspection_window = resolve_inspection_window(now)
    shanghai_today = now.astimezone(SHANGHAI).date()

    with transaction() as connection:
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
            "activeSubscriptions": 0,
            "pushesToday": 0,
            "preferences": None,
            "entitlement": None,
        }
        if principal is not None:
            profile = load_user_profile(connection, user_id=principal.user_id, now=now)
            if profile is not None:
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
                            """
                        ),
                        {"user_id": principal.user_id, "now": now},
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
                identity_payload = {
                    "authenticated": True,
                    "userId": profile["userId"],
                    "shortId": profile["shortId"],
                    "tier": profile["tier"],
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
        "identity": identity_payload,
        "venues": venues,
    }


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
    with transaction() as connection:
        return sign_in_with_apple(
            connection,
            identity_token=body.identityToken,
            raw_nonce=body.rawNonce,
            authorization_code=body.authorizationCode,
            device_id=body.deviceId,
            settings=settings,
            apple_client=apple_client,
            now=now,
        )


@router.post("/auth/refresh")
def ios_auth_refresh(body: RefreshTokenRequest) -> dict[str, Any]:
    ensure_ios_schema()
    settings = _ios_settings()
    now = utc_now()
    with transaction() as connection:
        return rotate_refresh_token(
            connection,
            refresh_token=body.refreshToken,
            device_id=body.deviceId,
            settings=settings,
            now=now,
        )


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
    with transaction() as connection:
        return delete_account(
            connection,
            user_id=principal.user_id,
            authorization_code=body.authorizationCode,
            settings=settings,
            apple_client=apple_client,
            now=now,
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
