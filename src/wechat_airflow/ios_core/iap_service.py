"""StoreKit 2 transaction verification and App Store Server Notifications V2 state machine."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.engine import Connection

from wechat_airflow.host_core.domain import jsonable_datetime

from .apple_jws import DEFAULT_APPLE_ROOT_FINGERPRINTS, jws_sha256, verify_apple_x5c_jws
from .auth_service import require_active_user
from .domain import (
    FREE_MAX_SUBSCRIPTIONS,
    IOS_PRODUCT_MONTHLY,
    IOS_PRODUCT_QUARTERLY,
    IOS_PRODUCT_YEARLY,
    PRO_MAX_SUBSCRIPTIONS,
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
    {
        "SUBSCRIBED",
        "DID_RENEW",
        "OFFER_REDEEMED",
        "RENEWAL_EXTENDED",
        "DID_CHANGE_RENEWAL_PREF",
        "REFUND_REVERSED",
    }
)
_PRO_ONGOING_LEASE_DAYS: Final = 90
_PRO_ONGOING_RENEW_THRESHOLD_DAYS: Final = 45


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
    """Gracefully pause Pro-only and excess active rules above FREE_MAX_SUBSCRIPTIONS."""
    active_rows = list(
        connection.execute(
            text(
                """
                SELECT id, auto_renew
                FROM zacks_ios.subscriptions
                WHERE user_id = :user_id
                  AND active = true
                  AND paused_by_downgrade = false
                  AND active_until > :now
                ORDER BY created_at DESC
                """
            ),
            {"user_id": user_id, "now": now},
        ).mappings()
    )
    free_eligible_ids = [str(r["id"]) for r in active_rows if not bool(r["auto_renew"])]
    pro_only_ids = [str(r["id"]) for r in active_rows if bool(r["auto_renew"])]
    excess_ids = pro_only_ids + free_eligible_ids[FREE_MAX_SUBSCRIPTIONS:]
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


def materialize_clock_expired_pro_entitlements(
    connection: Connection,
    *,
    now: datetime,
    user_ids: Iterable[str] | None = None,
) -> int:
    """Persist clock-expired Pro entitlements as free and clamp excess rules.

    Matching / push already treat `expires_at`/`grace` in the past as free for
    tier gates, but `owner_comp` has no ASSN closer and Apple clock-expiry can
    precede ASSN/`/iap/verify`. Without materializing, `paused_by_downgrade`
    stays false and free-eligible rules above `FREE_MAX_SUBSCRIPTIONS` keep
    alerting after the Pro window ends.
    """
    params: dict[str, Any] = {"now": now}
    user_filter = ""
    if user_ids is not None:
        ids = sorted({str(uid) for uid in user_ids if uid})
        if not ids:
            return 0
        user_filter = "AND user_id = ANY(:user_ids)"
        params["user_ids"] = ids

    expired_rows = list(
        connection.execute(
            text(
                f"""
                UPDATE zacks_ios.entitlements
                SET tier = 'free',
                    source = CASE WHEN source = 'owner_comp' THEN 'none' ELSE source END,
                    expires_at = CASE WHEN source = 'owner_comp' THEN NULL ELSE expires_at END,
                    auto_renew_status = false,
                    grace_period_expires_at = NULL,
                    updated_at = :now
                WHERE tier = 'pro'
                  {user_filter}
                  AND GREATEST(
                        COALESCE(expires_at, to_timestamp(0)),
                        COALESCE(grace_period_expires_at, to_timestamp(0))
                      ) <= :now
                RETURNING user_id
                """
            ),
            params,
        ).mappings()
    )
    paused = 0
    for row in expired_rows:
        paused += clamp_subscriptions_for_free_tier(
            connection, user_id=str(row["user_id"]), now=now
        )
    return paused


def restore_downgraded_subscriptions(
    connection: Connection,
    *,
    user_id: str,
    now: datetime,
) -> int:
    """Restore rules paused due to Pro expiration up to PRO_MAX_SUBSCRIPTIONS and refresh leases."""
    current_active = int(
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
    budget = max(0, PRO_MAX_SUBSCRIPTIONS - current_active)
    if budget <= 0:
        return 0
    lease_until = now + timedelta(days=_PRO_ONGOING_LEASE_DAYS)
    result = connection.execute(
        text(
            """
            WITH candidates AS (
                SELECT id
                FROM zacks_ios.subscriptions
                WHERE user_id = :user_id
                  AND active = true
                  AND paused_by_downgrade = true
                  AND (active_until > :now OR auto_renew = true)
                ORDER BY created_at ASC
                LIMIT :budget
            )
            UPDATE zacks_ios.subscriptions
            SET paused_by_downgrade = false,
                active_until = CASE
                    WHEN auto_renew = true THEN GREATEST(active_until, :lease_until)
                    ELSE active_until
                END,
                updated_at = :now
            WHERE id IN (SELECT id FROM candidates)
            """
        ),
        {"user_id": user_id, "now": now, "lease_until": lease_until, "budget": budget},
    )
    return int(result.rowcount or 0)


def renew_pro_ongoing_subscriptions(
    connection: Connection,
    *,
    now: datetime,
    user_id: str | None = None,
) -> int:
    """Extend rolling 90-day leases for active Pro users' pro_ongoing subscriptions."""
    lease_until = now + timedelta(days=_PRO_ONGOING_LEASE_DAYS)
    threshold = now + timedelta(days=_PRO_ONGOING_RENEW_THRESHOLD_DAYS)
    params: dict[str, Any] = {
        "now": now,
        "lease_until": lease_until,
        "threshold": threshold,
    }
    user_clause = ""
    if user_id is not None:
        user_clause = "AND s.user_id = :user_id"
        params["user_id"] = user_id
    result = connection.execute(
        text(
            f"""
            UPDATE zacks_ios.subscriptions s
            SET active_until = :lease_until,
                updated_at = :now
            FROM zacks_ios.entitlements e
            JOIN zacks_ios.users u ON u.id = e.user_id
            WHERE s.user_id = e.user_id
              {user_clause}
              AND u.status = 'active'
              AND e.tier = 'pro'
              AND GREATEST(
                  COALESCE(e.expires_at, to_timestamp(0)),
                  COALESCE(e.grace_period_expires_at, to_timestamp(0))
              ) > :now
              AND s.active = true
              AND s.auto_renew = true
              AND s.paused_by_downgrade = false
              AND s.active_until <= :threshold
            """
        ),
        params,
    )
    return int(result.rowcount or 0)


def _record_transaction_row(
    connection: Connection,
    *,
    tx_claims: dict[str, Any],
    user_id: str | None,
    raw_jws: str,
    now: datetime,
    clear_revocation: bool = False,
) -> None:
    tx_id = str(tx_claims.get("transactionId") or "").strip()
    orig_id = str(tx_claims.get("originalTransactionId") or "").strip()
    product_id = str(tx_claims.get("productId") or "").strip()
    if not tx_id or not orig_id or not product_id:
        raise HTTPException(status_code=400, detail="交易凭据缺少必要字段")

    purchase_dt = _ms_to_datetime(tx_claims.get("purchaseDate")) or now
    expires_dt = _ms_to_datetime(tx_claims.get("expiresDate"))
    revocation_dt = None if clear_revocation else _ms_to_datetime(tx_claims.get("revocationDate"))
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
            ON CONFLICT (transaction_id) DO UPDATE SET
                user_id = COALESCE(zacks_ios.apple_transactions.user_id, EXCLUDED.user_id),
                expires_date = COALESCE(EXCLUDED.expires_date, zacks_ios.apple_transactions.expires_date),
                revocation_date = CASE
                    WHEN :clear_revocation THEN NULL
                    ELSE COALESCE(
                        EXCLUDED.revocation_date,
                        zacks_ios.apple_transactions.revocation_date
                    )
                END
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
            "clear_revocation": clear_revocation,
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
    require_active_user(connection, user_id=user_id)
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
        # Allow reclaiming a subscription whose previous appAccountToken belongs to a deleted account.
        token_owner_status = connection.execute(
            text("SELECT status FROM zacks_ios.users WHERE id = :owner_id"),
            {"owner_id": str(app_account_token).lower()},
        ).scalar_one_or_none()
        if token_owner_status != "deleted":
            raise HTTPException(status_code=403, detail="交易凭据归属其他账号，无法绑定当前用户")

    orig_id = str(claims.get("originalTransactionId") or "").strip()
    tx_id = str(claims.get("transactionId") or "").strip()
    if not orig_id or not tx_id:
        raise HTTPException(status_code=400, detail="缺少 originalTransactionId 或 transactionId")

    # Lock consistently: user lock first (matching delete_account), then orig_id lock.
    connection.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"ios_user:{user_id}"},
    )
    connection.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"ios_orig_tx:{orig_id}"},
    )
    # Re-verify user is still active after acquiring lock (guards race with delete_account).
    require_active_user(connection, user_id=user_id)
    # Prevent another active user from claiming an already-bound originalTransactionId,
    # and release any stale binding left on a deleted user row to avoid UniqueViolation.
    owner_row = (
        connection.execute(
            text(
                """
                SELECT e.user_id, u.status
                FROM zacks_ios.entitlements e
                JOIN zacks_ios.users u ON u.id = e.user_id
                WHERE e.original_transaction_id = :orig_id
                """
            ),
            {"orig_id": orig_id},
        )
        .mappings()
        .first()
    )
    if owner_row is not None and str(owner_row["user_id"]) != user_id:
        if str(owner_row["status"]) == "active":
            raise HTTPException(status_code=409, detail="该 Apple 订阅已关联其他账号")
        connection.execute(
            text(
                """
                UPDATE zacks_ios.entitlements
                SET original_transaction_id = NULL, updated_at = :now
                WHERE user_id = :stale_user_id AND original_transaction_id = :orig_id
                """
            ),
            {"now": now, "stale_user_id": str(owner_row["user_id"]), "orig_id": orig_id},
        )

    existing_entitlement = (
        connection.execute(
            text(
                """
                SELECT tier, source, product_id, original_transaction_id,
                       expires_at, grace_period_expires_at, auto_renew_status, environment
                FROM zacks_ios.entitlements
                WHERE user_id = :user_id
                """
            ),
            {"user_id": user_id},
        )
        .mappings()
        .first()
    )

    recorded_revocation = connection.execute(
        text(
            """
            SELECT revocation_date
            FROM zacks_ios.apple_transactions
            WHERE transaction_id = :tx_id
            """
        ),
        {"tx_id": tx_id},
    ).scalar_one_or_none()

    _record_transaction_row(
        connection,
        tx_claims=claims,
        user_id=user_id,
        raw_jws=signed_transaction_jws,
        now=now,
    )

    expires_dt = _ms_to_datetime(claims.get("expiresDate"))
    revocation_dt = _ms_to_datetime(claims.get("revocationDate")) or (
        recorded_revocation if isinstance(recorded_revocation, datetime) else None
    )
    environment = str(claims.get("environment") or "Production")
    source = "apple_offer" if claims.get("offerType") == 3 else "apple_iap"

    existing_active_prod = bool(
        existing_entitlement
        and str(existing_entitlement["environment"] or "").lower() == "production"
        and existing_entitlement["tier"] == "pro"
        and max(
            (
                dt
                for dt in (
                    existing_entitlement["expires_at"],
                    existing_entitlement["grace_period_expires_at"],
                )
                if isinstance(dt, datetime)
            ),
            default=now - timedelta(seconds=1),
        )
        > now
    )
    if existing_active_prod and environment.lower() == "sandbox":
        raise HTTPException(status_code=409, detail="沙盒测试交易不能覆盖正式环境订阅权益")

    existing_grace = (
        existing_entitlement["grace_period_expires_at"]
        if existing_entitlement
        and isinstance(existing_entitlement["grace_period_expires_at"], datetime)
        else None
    )
    existing_expires = (
        existing_entitlement["expires_at"]
        if existing_entitlement and isinstance(existing_entitlement["expires_at"], datetime)
        else None
    )
    existing_effective_until: datetime | None = max(
        (dt for dt in (existing_expires, existing_grace) if dt is not None),
        default=None,
    )
    same_subscription = bool(
        existing_entitlement and existing_entitlement["original_transaction_id"] == orig_id
    )
    # Never let an older expired or previously refunded transaction overwrite a newer
    # active (or billing-grace-period) Pro entitlement.
    if (
        existing_entitlement
        and existing_entitlement["tier"] == "pro"
        and existing_effective_until is not None
        and existing_effective_until > now
    ):
        older_different_sub = (not same_subscription) and (
            revocation_dt is not None or expires_dt is None or expires_dt < existing_effective_until
        )
        older_same_sub_period = (
            same_subscription
            and existing_expires is not None
            and (
                (
                    revocation_dt is not None
                    and expires_dt is not None
                    and expires_dt < existing_expires
                )
                or (revocation_dt is None and (expires_dt is None or expires_dt < existing_expires))
            )
        )
        if older_different_sub or older_same_sub_period:
            return {
                "verified": True,
                "entitlement": {
                    "tier": "pro",
                    "active": True,
                    "source": str(existing_entitlement["source"] or source),
                    "productId": existing_entitlement["product_id"],
                    "expiresAt": jsonable_datetime(existing_effective_until),
                    "autoRenewStatus": bool(existing_entitlement["auto_renew_status"]),
                },
                "restoredSubscriptions": 0,
                "pausedExcessSubscriptions": 0,
            }

    in_existing_grace = bool(
        revocation_dt is None
        and same_subscription
        and existing_grace is not None
        and existing_grace > now
    )
    is_active = bool(
        revocation_dt is None
        and ((expires_dt is not None and expires_dt > now) or in_existing_grace)
    )
    tier = "pro" if is_active else "free"
    new_grace = (
        existing_grace if (in_existing_grace and not (expires_dt and expires_dt > now)) else None
    )
    if not is_active:
        auto_renew_value = False
    elif same_subscription and existing_entitlement is not None and existing_expires == expires_dt:
        auto_renew_value = bool(existing_entitlement["auto_renew_status"])
    else:
        auto_renew_value = True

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
                :expires_at, :grace_at, :auto_renew, :env, :now
            )
            ON CONFLICT (user_id) DO UPDATE SET
                tier = EXCLUDED.tier,
                source = EXCLUDED.source,
                product_id = EXCLUDED.product_id,
                original_transaction_id = EXCLUDED.original_transaction_id,
                expires_at = EXCLUDED.expires_at,
                grace_period_expires_at = EXCLUDED.grace_period_expires_at,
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
            "grace_at": new_grace,
            "auto_renew": auto_renew_value,
            "env": environment,
            "now": now,
        },
    )

    if is_active:
        restored = restore_downgraded_subscriptions(connection, user_id=user_id, now=now)
        renew_pro_ongoing_subscriptions(connection, user_id=user_id, now=now)
        clamped = 0
    else:
        clamped = clamp_subscriptions_for_free_tier(connection, user_id=user_id, now=now)
        restored = 0

    final_effective_until: datetime | None = max(
        (dt for dt in (expires_dt, new_grace) if dt is not None),
        default=expires_dt,
    )
    return {
        "verified": True,
        "entitlement": {
            "tier": tier,
            "active": is_active,
            "source": source,
            "productId": product_id,
            "expiresAt": jsonable_datetime(final_effective_until),
            "autoRenewStatus": auto_renew_value,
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

    bundle_id = str(data.get("bundleId") or "").strip()
    if notification_type != "TEST" and bundle_id != settings.bundle_id:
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
        raise HTTPException(status_code=400, detail=f"Apple 内部交易验签失败：{exc}") from exc

    if tx_claims and str(tx_claims.get("bundleId") or "").strip() not in {"", settings.bundle_id}:
        raise HTTPException(status_code=400, detail="Apple 内部交易 Bundle ID 不匹配")

    orig_id = str(
        tx_claims.get("originalTransactionId") or renewal_claims.get("originalTransactionId") or ""
    ).strip()
    app_account_token = str(tx_claims.get("appAccountToken") or "").strip().lower() or None

    user_id: str | None = None
    if orig_id:
        found = connection.execute(
            text(
                """
                SELECT e.user_id
                FROM zacks_ios.entitlements e
                JOIN zacks_ios.users u ON u.id = e.user_id
                WHERE e.original_transaction_id = :orig_id
                  AND u.status = 'active'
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

    # Enforce strict global lock ordering matching delete_account & verify_and_record_transaction:
    # ios_user -> ios_orig_tx -> apple_transactions -> entitlements (prevents AB-BA deadlocks).
    if user_id is not None:
        connection.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": f"ios_user:{user_id}"},
        )
        if orig_id:
            connection.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                {"key": f"ios_orig_tx:{orig_id}"},
            )
        active_check = connection.execute(
            text("SELECT status FROM zacks_ios.users WHERE id = :user_id"),
            {"user_id": user_id},
        ).scalar_one_or_none()
        if str(active_check or "") != "active":
            user_id = None
    elif orig_id:
        connection.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": f"ios_orig_tx:{orig_id}"},
        )

    if tx_jws and tx_claims:
        _record_transaction_row(
            connection,
            tx_claims=tx_claims,
            user_id=user_id,
            raw_jws=tx_jws,
            now=now,
            clear_revocation=(notification_type == "REFUND_REVERSED"),
        )

    applied_tier: str | None = None
    if user_id is not None:
        current_ent = (
            connection.execute(
                text(
                    """
                    SELECT tier, original_transaction_id, expires_at,
                           grace_period_expires_at, environment
                    FROM zacks_ios.entitlements
                    WHERE user_id = :user_id
                    """
                ),
                {"user_id": user_id},
            )
            .mappings()
            .first()
        )
        expires_dt = _ms_to_datetime(tx_claims.get("expiresDate"))
        revocation_dt = _ms_to_datetime(tx_claims.get("revocationDate"))
        grace_dt = _ms_to_datetime(renewal_claims.get("gracePeriodExpiresDate"))
        auto_renew_raw = renewal_claims.get("autoRenewStatus")
        auto_renew = bool(auto_renew_raw == 1) if auto_renew_raw is not None else None
        product_id = (
            str(tx_claims.get("productId") or renewal_claims.get("productId") or "").strip() or None
        )
        environment = str(data.get("environment") or tx_claims.get("environment") or "Production")

        current_orig = (
            str(current_ent["original_transaction_id"])
            if current_ent and current_ent["original_transaction_id"]
            else None
        )
        current_env = str(current_ent["environment"] or "") if current_ent else ""
        current_expires = (
            current_ent["expires_at"]
            if current_ent and isinstance(current_ent["expires_at"], datetime)
            else None
        )
        current_grace = (
            current_ent["grace_period_expires_at"]
            if current_ent and isinstance(current_ent["grace_period_expires_at"], datetime)
            else None
        )
        current_effective_until: datetime | None = max(
            (dt for dt in (current_expires, current_grace) if dt is not None),
            default=None,
        )
        # Never allow Sandbox webhooks to overwrite or downgrade an active Production entitlement.
        sandbox_blocked = bool(
            environment.lower() == "sandbox"
            and current_env.lower() == "production"
            and current_ent
            and current_ent["tier"] == "pro"
        )
        # Never allow a different subscription's downgrade/failure webhook to clobber current entitlement.
        mismatched_orig = bool(current_orig and orig_id and current_orig != orig_id)

        if not sandbox_blocked:
            if notification_type in DOWNGRADE_NOTIFICATION_TYPES:
                stale_expiry = bool(
                    current_expires is not None
                    and current_expires > now
                    and (
                        (
                            notification_type in {"EXPIRED", "GRACE_PERIOD_EXPIRED"}
                            and (expires_dt is None or expires_dt < current_expires)
                        )
                        or (
                            notification_type in {"REFUND", "REVOKE"}
                            and expires_dt is not None
                            and expires_dt < current_expires
                        )
                    )
                )
                if not mismatched_orig and not stale_expiry:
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
                stale_failure = bool(
                    current_expires is not None
                    and current_expires > now
                    and (expires_dt is None or expires_dt < current_expires)
                )
                if not mismatched_orig and not stale_failure:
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
                if not mismatched_orig:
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
                stale_active_event = bool(
                    current_ent
                    and current_ent["tier"] == "pro"
                    and current_effective_until is not None
                    and current_effective_until > now
                    and current_expires is not None
                    and expires_dt is not None
                    and expires_dt < current_expires
                )
                if not stale_active_event:
                    valid_product = product_id is None or product_id in KNOWN_PRO_PRODUCTS
                    not_revoked = revocation_dt is None or notification_type == "REFUND_REVERSED"
                    in_current_grace = bool(
                        not mismatched_orig
                        and current_grace is not None
                        and current_grace > now
                        and not_revoked
                    )
                    is_still_valid = bool(
                        valid_product
                        and not_revoked
                        and (expires_dt is None or expires_dt > now or in_current_grace)
                    )
                    applied_tier = "pro" if is_still_valid else "free"
                    preserved_grace = (
                        current_grace
                        if (in_current_grace and not (expires_dt is not None and expires_dt > now))
                        else None
                    )
                    if applied_tier == "pro" or not mismatched_orig:
                        if orig_id:
                            connection.execute(
                                text(
                                    """
                                    UPDATE zacks_ios.entitlements e
                                    SET original_transaction_id = NULL, updated_at = :now
                                    FROM zacks_ios.users u
                                    WHERE e.user_id = u.id
                                      AND e.original_transaction_id = :orig_id
                                      AND e.user_id != :user_id
                                      AND u.status != 'active'
                                    """
                                ),
                                {"now": now, "orig_id": orig_id, "user_id": user_id},
                            )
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
                                    :expires_at, :grace_at, COALESCE(:auto_renew, true), :env, :now
                                )
                                ON CONFLICT (user_id) DO UPDATE SET
                                    tier = EXCLUDED.tier,
                                    source = EXCLUDED.source,
                                    product_id = COALESCE(EXCLUDED.product_id, zacks_ios.entitlements.product_id),
                                    original_transaction_id = COALESCE(EXCLUDED.original_transaction_id, zacks_ios.entitlements.original_transaction_id),
                                    expires_at = COALESCE(EXCLUDED.expires_at, zacks_ios.entitlements.expires_at),
                                    grace_period_expires_at = EXCLUDED.grace_period_expires_at,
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
                                "grace_at": preserved_grace,
                                "auto_renew": auto_renew,
                                "env": environment,
                                "now": now,
                            },
                        )
                        if applied_tier == "pro":
                            restore_downgraded_subscriptions(connection, user_id=user_id, now=now)
                            renew_pro_ongoing_subscriptions(connection, user_id=user_id, now=now)
                        else:
                            clamp_subscriptions_for_free_tier(connection, user_id=user_id, now=now)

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
