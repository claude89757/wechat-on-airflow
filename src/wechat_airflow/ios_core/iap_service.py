"""StoreKit 2 transaction verification and App Store Server Notifications V2 state machine."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, Final

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.engine import Connection

from wechat_airflow.host_core.domain import jsonable_datetime

from .apple_jws import DEFAULT_APPLE_ROOT_FINGERPRINTS, jws_sha256, verify_apple_x5c_jws
from .domain import (
    FREE_MAX_SUBSCRIPTIONS,
    IOS_PRODUCT_MONTHLY,
    IOS_PRODUCT_QUARTERLY,
    IOS_PRODUCT_YEARLY,
)
from .jwt_crypto import JwtError
from .settings import IosSettings

KNOWN_PRO_PRODUCTS: Final[frozenset[str]] = frozenset(
    {IOS_PRODUCT_MONTHLY, IOS_PRODUCT_QUARTERLY, IOS_PRODUCT_YEARLY}
)
DOWNGRADE_NOTIFICATION_TYPES: Final[frozenset[str]] = frozenset(
    {"EXPIRED", "REVOKE", "REFUND", "GRACE_PERIOD_EXPIRED"}
)
ACTIVE_NOTIFICATION_TYPES: Final[frozenset[str]] = frozenset(
    {"SUBSCRIBED", "DID_RENEW", "OFFER_REDEEMED", "RENEWAL_EXTENDED", "DID_CHANGE_RENEWAL_PREF"}
)


def _ms_to_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    try:
        ms = int(value)
    except (TypeError, ValueError):
        return None
    return datetime.fromtimestamp(ms / 1000.0, tz=UTC)


def clamp_subscriptions_for_free_tier(
    connection: Connection,
    *,
    user_id: str,
    now: datetime,
) -> int:
    """Gracefully pause excess active rules above FREE_MAX_SUBSCRIPTIONS without deleting them."""
    active_ids = list(
        connection.execute(
            text(
                """
                SELECT id
                FROM zacks_ios.subscriptions
                WHERE user_id = :user_id
                  AND active = true
                  AND paused_by_downgrade = false
                  AND active_until > :now
                ORDER BY created_at DESC
                """
            ),
            {"user_id": user_id, "now": now},
        ).scalars()
    )
    excess_ids = [str(sub_id) for sub_id in active_ids[FREE_MAX_SUBSCRIPTIONS:]]
    if not excess_ids:
        return 0
    connection.execute(
        text(
            """
            UPDATE zacks_ios.subscriptions
            SET paused_by_downgrade = true, updated_at = :now
            WHERE id = ANY(:ids)
            """
        ),
        {"now": now, "ids": excess_ids},
    )
    connection.execute(
        text(
            """
            UPDATE zacks_ios.push_outbox
            SET status = 'cancelled_downgrade',
                lease_owner = NULL,
                lease_until = NULL,
                updated_at = :now
            WHERE subscription_id = ANY(:ids)
              AND status IN ('pending', 'retry')
            """
        ),
        {"now": now, "ids": excess_ids},
    )
    return len(excess_ids)


def restore_downgraded_subscriptions(
    connection: Connection,
    *,
    user_id: str,
    now: datetime,
) -> int:
    """Restore any rules previously paused due to Pro expiration when Pro reactivates."""
    result = connection.execute(
        text(
            """
            UPDATE zacks_ios.subscriptions
            SET paused_by_downgrade = false, updated_at = :now
            WHERE user_id = :user_id
              AND active = true
              AND paused_by_downgrade = true
              AND active_until > :now
            """
        ),
        {"user_id": user_id, "now": now},
    )
    return int(result.rowcount or 0)


def _record_transaction_row(
    connection: Connection,
    *,
    tx_claims: dict[str, Any],
    user_id: str | None,
    raw_jws: str,
    now: datetime,
) -> None:
    tx_id = str(tx_claims.get("transactionId") or "").strip()
    orig_id = str(tx_claims.get("originalTransactionId") or "").strip()
    product_id = str(tx_claims.get("productId") or "").strip()
    if not tx_id or not orig_id or not product_id:
        raise HTTPException(status_code=400, detail="交易凭据缺少必要字段")

    purchase_dt = _ms_to_datetime(tx_claims.get("purchaseDate")) or now
    expires_dt = _ms_to_datetime(tx_claims.get("expiresDate"))
    revocation_dt = _ms_to_datetime(tx_claims.get("revocationDate"))
    offer_type = tx_claims.get("offerType")
    offer_id = tx_claims.get("offerIdentifier")

    connection.execute(
        text(
            """
            INSERT INTO zacks_ios.apple_transactions(
                transaction_id, original_transaction_id, user_id, product_id,
                offer_type, offer_identifier, purchase_date, expires_date,
                revocation_date, raw_jws_sha256, created_at
            )
            VALUES (
                :tx_id, :orig_id, :user_id, :product_id,
                :offer_type, :offer_id, :purchase_date, :expires_date,
                :revocation_date, :raw_sha256, :now
            )
            ON CONFLICT (transaction_id) DO NOTHING
            """
        ),
        {
            "tx_id": tx_id,
            "orig_id": orig_id,
            "user_id": user_id,
            "product_id": product_id,
            "offer_type": int(offer_type) if isinstance(offer_type, int) else None,
            "offer_id": str(offer_id) if offer_id else None,
            "purchase_date": purchase_dt,
            "expires_date": expires_dt,
            "revocation_date": revocation_dt,
            "raw_sha256": jws_sha256(raw_jws),
            "now": now,
        },
    )


def verify_and_record_transaction(
    connection: Connection,
    *,
    user_id: str,
    signed_transaction_jws: str,
    settings: IosSettings,
    now: datetime,
    trusted_root_fingerprints: Iterable[str] = DEFAULT_APPLE_ROOT_FINGERPRINTS,
) -> dict[str, Any]:
    """Verify a client-supplied StoreKit 2 JWS transaction and update the user's entitlement."""
    try:
        claims = verify_apple_x5c_jws(
            signed_transaction_jws,
            now=now,
            trusted_root_fingerprints=trusted_root_fingerprints,
        )
    except JwtError as exc:
        raise HTTPException(status_code=400, detail=f"苹果交易签名校验失败：{exc}") from exc

    bundle_id = str(claims.get("bundleId") or "")
    if bundle_id != settings.bundle_id:
        raise HTTPException(status_code=400, detail="交易凭据与当前应用 Bundle ID 不匹配")

    product_id = str(claims.get("productId") or "")
    if product_id not in KNOWN_PRO_PRODUCTS:
        raise HTTPException(status_code=400, detail="不支持的商品标识")

    app_account_token = claims.get("appAccountToken")
    if app_account_token and str(app_account_token).lower() != user_id.lower():
        raise HTTPException(status_code=403, detail="交易凭据归属其他账号，无法绑定当前用户")

    orig_id = str(claims.get("originalTransactionId") or "").strip()
    if not orig_id:
        raise HTTPException(status_code=400, detail="缺少 originalTransactionId")

    connection.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"ios_entitlement:{user_id}"},
    )
    # Prevent another active user from claiming an already-bound originalTransactionId.
    existing_owner = connection.execute(
        text(
            """
            SELECT user_id FROM zacks_ios.entitlements
            WHERE original_transaction_id = :orig_id
            """
        ),
        {"orig_id": orig_id},
    ).scalar_one_or_none()
    if existing_owner is not None and str(existing_owner) != user_id:
        raise HTTPException(status_code=409, detail="该 Apple 订阅已关联其他账号")

    _record_transaction_row(
        connection,
        tx_claims=claims,
        user_id=user_id,
        raw_jws=signed_transaction_jws,
        now=now,
    )

    expires_dt = _ms_to_datetime(claims.get("expiresDate"))
    revocation_dt = _ms_to_datetime(claims.get("revocationDate"))
    environment = str(claims.get("environment") or "Production")
    source = "apple_offer" if claims.get("offerType") == 3 else "apple_iap"
    is_active = bool(revocation_dt is None and expires_dt is not None and expires_dt > now)
    tier = "pro" if is_active else "free"

    connection.execute(
        text(
            """
            INSERT INTO zacks_ios.entitlements(
                user_id, tier, source, product_id, original_transaction_id,
                expires_at, grace_period_expires_at, auto_renew_status,
                environment, updated_at
            )
            VALUES (
                :user_id, :tier, :source, :product_id, :orig_id,
                :expires_at, NULL, :auto_renew, :env, :now
            )
            ON CONFLICT (user_id) DO UPDATE SET
                tier = EXCLUDED.tier,
                source = EXCLUDED.source,
                product_id = EXCLUDED.product_id,
                original_transaction_id = EXCLUDED.original_transaction_id,
                expires_at = EXCLUDED.expires_at,
                grace_period_expires_at = CASE
                    WHEN EXCLUDED.tier = 'pro' THEN NULL
                    ELSE zacks_ios.entitlements.grace_period_expires_at
                END,
                auto_renew_status = EXCLUDED.auto_renew_status,
                environment = EXCLUDED.environment,
                updated_at = EXCLUDED.updated_at
            """
        ),
        {
            "user_id": user_id,
            "tier": tier,
            "source": source,
            "product_id": product_id,
            "orig_id": orig_id,
            "expires_at": expires_dt,
            "auto_renew": is_active,
            "env": environment,
            "now": now,
        },
    )

    if is_active:
        restored = restore_downgraded_subscriptions(connection, user_id=user_id, now=now)
        clamped = 0
    else:
        clamped = clamp_subscriptions_for_free_tier(connection, user_id=user_id, now=now)
        restored = 0

    return {
        "verified": True,
        "entitlement": {
            "tier": tier,
            "active": is_active,
            "source": source,
            "productId": product_id,
            "expiresAt": jsonable_datetime(expires_dt),
            "autoRenewStatus": is_active,
        },
        "restoredSubscriptions": restored,
        "pausedExcessSubscriptions": clamped,
    }


def process_apple_notification_v2(
    connection: Connection,
    *,
    signed_payload: str,
    settings: IosSettings,
    now: datetime,
    trusted_root_fingerprints: Iterable[str] = DEFAULT_APPLE_ROOT_FINGERPRINTS,
) -> dict[str, Any]:
    """Verify and idempotently process an App Store Server Notifications V2 webhook."""
    try:
        outer = verify_apple_x5c_jws(
            signed_payload,
            now=now,
            trusted_root_fingerprints=trusted_root_fingerprints,
        )
    except JwtError as exc:
        raise HTTPException(status_code=400, detail=f"Apple 通知验签失败：{exc}") from exc

    notification_uuid = str(outer.get("notificationUUID") or "").strip()
    notification_type = str(outer.get("notificationType") or "").strip()
    subtype = str(outer.get("subtype") or "").strip() or None
    signed_date = _ms_to_datetime(outer.get("signedDate"))
    raw_data = outer.get("data")
    data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}

    if not notification_uuid or not notification_type:
        raise HTTPException(status_code=400, detail="Apple 通知缺少标识字段")

    bundle_id = str(data.get("bundleId") or "")
    if notification_type != "TEST" and bundle_id and bundle_id != settings.bundle_id:
        raise HTTPException(status_code=400, detail="Apple 通知 Bundle ID 不匹配")

    inserted = connection.execute(
        text(
            """
            INSERT INTO zacks_ios.apple_notification_events(
                notification_uuid, notification_type, subtype, signed_date,
                status, created_at
            )
            VALUES (:uuid, :ntype, :subtype, :signed_date, 'received', :now)
            ON CONFLICT (notification_uuid) DO NOTHING
            RETURNING notification_uuid
            """
        ),
        {
            "uuid": notification_uuid,
            "ntype": notification_type,
            "subtype": subtype,
            "signed_date": signed_date,
            "now": now,
        },
    ).scalar_one_or_none()
    if inserted is None:
        return {"ok": True, "deduplicated": True, "notificationUUID": notification_uuid}

    if notification_type == "TEST":
        connection.execute(
            text(
                """
                UPDATE zacks_ios.apple_notification_events
                SET status = 'processed', processed_at = :now
                WHERE notification_uuid = :uuid
                """
            ),
            {"now": now, "uuid": notification_uuid},
        )
        return {"ok": True, "deduplicated": False, "notificationType": "TEST"}

    tx_jws = str(data.get("signedTransactionInfo") or "").strip()
    renewal_jws = str(data.get("signedRenewalInfo") or "").strip()
    tx_claims: dict[str, Any] = {}
    renewal_claims: dict[str, Any] = {}

    try:
        if tx_jws:
            tx_claims = verify_apple_x5c_jws(
                tx_jws,
                now=now,
                trusted_root_fingerprints=trusted_root_fingerprints,
            )
        if renewal_jws:
            renewal_claims = verify_apple_x5c_jws(
                renewal_jws,
                now=now,
                trusted_root_fingerprints=trusted_root_fingerprints,
            )
    except JwtError as exc:
        connection.execute(
            text(
                """
                UPDATE zacks_ios.apple_notification_events
                SET status = 'failed', last_error = :err, processed_at = :now
                WHERE notification_uuid = :uuid
                """
            ),
            {"err": str(exc)[:200], "now": now, "uuid": notification_uuid},
        )
        raise HTTPException(status_code=400, detail=f"Apple 内部交易验签失败：{exc}") from exc

    orig_id = str(
        tx_claims.get("originalTransactionId") or renewal_claims.get("originalTransactionId") or ""
    ).strip()
    app_account_token = str(tx_claims.get("appAccountToken") or "").strip().lower() or None

    user_id: str | None = None
    if orig_id:
        found = connection.execute(
            text(
                """
                SELECT user_id FROM zacks_ios.entitlements
                WHERE original_transaction_id = :orig_id
                """
            ),
            {"orig_id": orig_id},
        ).scalar_one_or_none()
        if found is not None:
            user_id = str(found)
    if user_id is None and app_account_token:
        found_user = connection.execute(
            text("SELECT id FROM zacks_ios.users WHERE id = :id AND status = 'active'"),
            {"id": app_account_token},
        ).scalar_one_or_none()
        if found_user is not None:
            user_id = str(found_user)

    if tx_jws and tx_claims:
        _record_transaction_row(
            connection,
            tx_claims=tx_claims,
            user_id=user_id,
            raw_jws=tx_jws,
            now=now,
        )

    applied_tier: str | None = None
    if user_id is not None:
        connection.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": f"ios_entitlement:{user_id}"},
        )
        expires_dt = _ms_to_datetime(tx_claims.get("expiresDate"))
        grace_dt = _ms_to_datetime(renewal_claims.get("gracePeriodExpiresDate"))
        auto_renew_raw = renewal_claims.get("autoRenewStatus")
        auto_renew = bool(auto_renew_raw == 1) if auto_renew_raw is not None else None
        product_id = (
            str(tx_claims.get("productId") or renewal_claims.get("productId") or "").strip() or None
        )
        environment = str(data.get("environment") or tx_claims.get("environment") or "Production")

        if notification_type in DOWNGRADE_NOTIFICATION_TYPES:
            applied_tier = "free"
            connection.execute(
                text(
                    """
                    UPDATE zacks_ios.entitlements
                    SET tier = 'free',
                        auto_renew_status = false,
                        grace_period_expires_at = NULL,
                        expires_at = COALESCE(:expires_at, expires_at),
                        updated_at = :now
                    WHERE user_id = :user_id
                    """
                ),
                {"expires_at": expires_dt, "now": now, "user_id": user_id},
            )
            clamp_subscriptions_for_free_tier(connection, user_id=user_id, now=now)
        elif notification_type == "DID_FAIL_TO_RENEW":
            in_grace = bool(subtype == "GRACE_PERIOD" and grace_dt and grace_dt > now)
            applied_tier = "pro" if in_grace else "free"
            connection.execute(
                text(
                    """
                    UPDATE zacks_ios.entitlements
                    SET tier = :tier,
                        grace_period_expires_at = :grace_at,
                        auto_renew_status = COALESCE(:auto_renew, auto_renew_status),
                        updated_at = :now
                    WHERE user_id = :user_id
                    """
                ),
                {
                    "tier": applied_tier,
                    "grace_at": grace_dt if in_grace else None,
                    "auto_renew": auto_renew,
                    "now": now,
                    "user_id": user_id,
                },
            )
            if not in_grace:
                clamp_subscriptions_for_free_tier(connection, user_id=user_id, now=now)
        elif notification_type == "DID_CHANGE_RENEWAL_STATUS":
            new_auto_renew = subtype == "AUTO_RENEW_ENABLED"
            connection.execute(
                text(
                    """
                    UPDATE zacks_ios.entitlements
                    SET auto_renew_status = :auto_renew, updated_at = :now
                    WHERE user_id = :user_id
                    """
                ),
                {"auto_renew": new_auto_renew, "now": now, "user_id": user_id},
            )
        elif notification_type in ACTIVE_NOTIFICATION_TYPES:
            is_still_valid = bool(expires_dt is None or expires_dt > now)
            applied_tier = "pro" if is_still_valid else "free"
            connection.execute(
                text(
                    """
                    INSERT INTO zacks_ios.entitlements(
                        user_id, tier, source, product_id, original_transaction_id,
                        expires_at, grace_period_expires_at, auto_renew_status,
                        environment, updated_at
                    )
                    VALUES (
                        :user_id, :tier, 'apple_iap', :product_id, :orig_id,
                        :expires_at, NULL, COALESCE(:auto_renew, true), :env, :now
                    )
                    ON CONFLICT (user_id) DO UPDATE SET
                        tier = EXCLUDED.tier,
                        product_id = COALESCE(EXCLUDED.product_id, zacks_ios.entitlements.product_id),
                        original_transaction_id = COALESCE(EXCLUDED.original_transaction_id, zacks_ios.entitlements.original_transaction_id),
                        expires_at = COALESCE(EXCLUDED.expires_at, zacks_ios.entitlements.expires_at),
                        grace_period_expires_at = NULL,
                        auto_renew_status = COALESCE(:auto_renew, zacks_ios.entitlements.auto_renew_status),
                        environment = EXCLUDED.environment,
                        updated_at = EXCLUDED.updated_at
                    """
                ),
                {
                    "user_id": user_id,
                    "tier": applied_tier,
                    "product_id": product_id,
                    "orig_id": orig_id or None,
                    "expires_at": expires_dt,
                    "auto_renew": auto_renew,
                    "env": environment,
                    "now": now,
                },
            )
            if applied_tier == "pro":
                restore_downgraded_subscriptions(connection, user_id=user_id, now=now)

    connection.execute(
        text(
            """
            UPDATE zacks_ios.apple_notification_events
            SET original_transaction_id = :orig_id,
                status = 'processed',
                processed_at = :now
            WHERE notification_uuid = :uuid
            """
        ),
        {"orig_id": orig_id or None, "now": now, "uuid": notification_uuid},
    )
    return {
        "ok": True,
        "deduplicated": False,
        "notificationUUID": notification_uuid,
        "notificationType": notification_type,
        "appliedTier": applied_tier,
    }
