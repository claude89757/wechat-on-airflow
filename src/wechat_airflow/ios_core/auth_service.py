"""Sign in with Apple authentication, rotating refresh tokens, and instant account deletion."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.engine import Connection

from wechat_airflow.host_core.domain import UUID_PATTERN, jsonable_datetime, random_token

from .apns import DEFAULT_SOUND_PREFERENCE
from .apple_auth import AppleAuthClient, AppleAuthError, VerifiedAppleIdentity
from .jwt_crypto import (
    JwtError,
    decrypt_secret,
    encrypt_secret,
    hash_refresh_token,
    sign_hs256,
    verify_hs256,
)
from .settings import IosSettings


@dataclass(frozen=True)
class IosPrincipal:
    user_id: str
    device_id: str


def normalize_device_id(value: object) -> str:
    raw = str(value or "").strip()
    if not raw or len(raw) > 128 or not UUID_PATTERN.fullmatch(raw):
        raise ValueError("deviceId 必须是有效的 UUID")
    return raw.lower()


def issue_access_token(
    *,
    user_id: str,
    device_id: str,
    settings: IosSettings,
    now: datetime,
) -> str:
    iat = int(now.timestamp())
    return sign_hs256(
        {
            "sub": user_id,
            "did": device_id,
            "typ": "ios_access",
            "iat": iat,
            "exp": iat + settings.access_token_ttl_seconds,
        },
        settings.access_jwt_secret,
    )


def verify_access_token(
    token: str,
    *,
    settings: IosSettings,
    now: datetime,
) -> IosPrincipal:
    try:
        claims = verify_hs256(token, settings.access_jwt_secret, now=now)
    except JwtError as exc:
        raise HTTPException(status_code=401, detail="登录状态已过期，请刷新或重新登录") from exc
    if claims.get("typ") != "ios_access":
        raise HTTPException(status_code=401, detail="访问令牌类型无效")
    user_id = str(claims.get("sub") or "").strip()
    device_id = str(claims.get("did") or "").strip()
    if not user_id or not device_id:
        raise HTTPException(status_code=401, detail="访问令牌缺少用户标识")
    return IosPrincipal(user_id=user_id, device_id=device_id)


def _serialize_entitlement(row: dict[str, Any] | None, now: datetime) -> dict[str, Any]:
    if not row:
        return {
            "tier": "free",
            "active": False,
            "source": "none",
            "productId": None,
            "expiresAt": None,
            "autoRenewStatus": False,
        }
    expires_at = row.get("expires_at")
    grace_at = row.get("grace_period_expires_at")
    effective_until = max(
        (dt for dt in (expires_at, grace_at) if isinstance(dt, datetime)),
        default=None,
    )
    pro_active = bool(row.get("tier") == "pro" and effective_until and effective_until > now)
    return {
        "tier": "pro" if pro_active else "free",
        "active": pro_active,
        "source": str(row.get("source") or "none"),
        "productId": row.get("product_id"),
        "expiresAt": jsonable_datetime(effective_until),
        "autoRenewStatus": bool(row.get("auto_renew_status")) if pro_active else False,
    }


def require_active_user(connection: Connection, *, user_id: str) -> None:
    """Verify the authenticated principal still maps to an active (non-deleted) iOS user."""
    exists = connection.execute(
        text("SELECT 1 FROM zacks_ios.users WHERE id = :user_id AND status = 'active'"),
        {"user_id": user_id},
    ).scalar_one_or_none()
    if exists is None:
        raise HTTPException(status_code=401, detail="账号不可用或已注销，请重新登录")


def is_ios_admin(connection: Connection, *, user_id: str) -> bool:
    row = connection.execute(
        text(
            """
            SELECT 1
            FROM zacks_ios.admin_users a
            JOIN zacks_ios.users u ON u.id = a.user_id
            WHERE a.user_id = :user_id AND u.status = 'active'
            """
        ),
        {"user_id": user_id},
    ).scalar_one_or_none()
    return row is not None


def require_ios_admin(connection: Connection, *, user_id: str) -> None:
    require_active_user(connection, user_id=user_id)
    if not is_ios_admin(connection, user_id=user_id):
        raise HTTPException(status_code=403, detail="仅管理员可访问运营工作台")


def load_user_profile(
    connection: Connection,
    *,
    user_id: str,
    now: datetime,
) -> dict[str, Any] | None:
    user = (
        connection.execute(
            text(
                """
                SELECT id, status, quiet_hours_start, quiet_hours_end,
                       weather_gate_enabled, sound_preference, time_sensitive_enabled,
                       created_at, last_active_at
                FROM zacks_ios.users
                WHERE id = :user_id AND status = 'active'
                """
            ),
            {"user_id": user_id},
        )
        .mappings()
        .first()
    )
    if user is None:
        return None
    entitlement_row = (
        connection.execute(
            text(
                """
                SELECT tier, source, product_id, expires_at, grace_period_expires_at,
                       auto_renew_status
                FROM zacks_ios.entitlements
                WHERE user_id = :user_id
                """
            ),
            {"user_id": user_id},
        )
        .mappings()
        .first()
    )
    entitlement = _serialize_entitlement(dict(entitlement_row) if entitlement_row else None, now)
    admin_flag = is_ios_admin(connection, user_id=user_id)
    return {
        "userId": str(user["id"]),
        "shortId": str(user["id"])[-6:].upper(),
        "tier": entitlement["tier"],
        "isAdmin": admin_flag,
        "entitlement": entitlement,
        "preferences": {
            "quietHoursStart": user["quiet_hours_start"],
            "quietHoursEnd": user["quiet_hours_end"],
            "weatherGateEnabled": bool(user["weather_gate_enabled"]),
            "soundPreference": str(user["sound_preference"] or DEFAULT_SOUND_PREFERENCE),
            "timeSensitiveEnabled": bool(user["time_sensitive_enabled"]),
        },
        "createdAt": jsonable_datetime(user["created_at"]),
    }


def sign_in_with_apple(
    connection: Connection,
    *,
    identity_token: str,
    raw_nonce: str | None,
    authorization_code: str | None,
    device_id: str,
    settings: IosSettings,
    apple_client: AppleAuthClient,
    now: datetime,
    verified_identity: VerifiedAppleIdentity | None = None,
    encrypted_apple_refresh: str | None = None,
    skip_apple_http: bool = False,
) -> dict[str, Any]:
    normalized_device = normalize_device_id(device_id)
    if verified_identity is not None:
        verified = verified_identity
    else:
        if not identity_token.strip():
            raise HTTPException(status_code=400, detail="缺少 Apple 登录凭证")
        try:
            verified = apple_client.verify_identity_token(
                identity_token.strip(),
                raw_nonce=raw_nonce.strip() if raw_nonce and raw_nonce.strip() else None,
                now=now,
            )
        except AppleAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc

    if (
        not skip_apple_http
        and encrypted_apple_refresh is None
        and authorization_code
        and authorization_code.strip()
        and settings.siwa_revoke_configured
    ):
        try:
            apple_refresh = apple_client.exchange_authorization_code(
                authorization_code.strip(),
                now=now,
            )
        except AppleAuthError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        if apple_refresh:
            encrypted_apple_refresh = encrypt_secret(
                apple_refresh, settings.apple_refresh_fernet_key
            )

    connection.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"ios_apple_sub:{verified.subject}"},
    )
    existing = (
        connection.execute(
            text("SELECT id FROM zacks_ios.users WHERE apple_sub = :sub AND status = 'active'"),
            {"sub": verified.subject},
        )
        .mappings()
        .first()
    )
    if existing:
        user_id = str(existing["id"])
        connection.execute(
            text(
                """
                UPDATE zacks_ios.users
                SET last_active_at = :now,
                    updated_at = :now,
                    apple_refresh_token_enc = COALESCE(:apple_refresh_enc, apple_refresh_token_enc)
                WHERE id = :user_id
                """
            ),
            {
                "now": now,
                "apple_refresh_enc": encrypted_apple_refresh,
                "user_id": user_id,
            },
        )
    else:
        user_id = str(uuid.uuid4())
        connection.execute(
            text(
                """
                INSERT INTO zacks_ios.users(
                    id, apple_sub, status, apple_refresh_token_enc,
                    weather_gate_enabled, sound_preference, time_sensitive_enabled,
                    created_at, last_active_at, updated_at
                )
                VALUES (
                    :id, :sub, 'active', :apple_refresh_enc,
                    true, :default_sound, true, :now, :now, :now
                )
                """
            ),
            {
                "id": user_id,
                "sub": verified.subject,
                "apple_refresh_enc": encrypted_apple_refresh,
                "default_sound": DEFAULT_SOUND_PREFERENCE,
                "now": now,
            },
        )
        connection.execute(
            text(
                """
                INSERT INTO zacks_ios.entitlements(
                    user_id, tier, source, auto_renew_status, updated_at
                )
                VALUES (:user_id, 'free', 'none', false, :now)
                ON CONFLICT (user_id) DO NOTHING
                """
            ),
            {"user_id": user_id, "now": now},
        )

    raw_refresh = random_token(36)
    refresh_hash = hash_refresh_token(raw_refresh, settings.refresh_token_pepper)
    family_id = str(uuid.uuid4())
    refresh_expires = now + timedelta(days=settings.refresh_token_ttl_days)
    connection.execute(
        text(
            """
            INSERT INTO zacks_ios.refresh_tokens(
                id, user_id, device_id, token_hash, family_id, expires_at, created_at
            )
            VALUES (
                :id, :user_id, :device_id, :token_hash, :family_id, :expires_at, :now
            )
            """
        ),
        {
            "id": str(uuid.uuid4()),
            "user_id": user_id,
            "device_id": normalized_device,
            "token_hash": refresh_hash,
            "family_id": family_id,
            "expires_at": refresh_expires,
            "now": now,
        },
    )

    access_token = issue_access_token(
        user_id=user_id,
        device_id=normalized_device,
        settings=settings,
        now=now,
    )
    profile = load_user_profile(connection, user_id=user_id, now=now)
    assert profile is not None
    return {
        "accessToken": access_token,
        "expiresIn": settings.access_token_ttl_seconds,
        "refreshToken": raw_refresh,
        "refreshExpiresAt": refresh_expires.isoformat(),
        "user": profile,
    }


def rotate_refresh_token(
    connection: Connection,
    *,
    refresh_token: str,
    device_id: str,
    settings: IosSettings,
    now: datetime,
    raise_on_replay: bool = True,
) -> dict[str, Any]:
    normalized_device = normalize_device_id(device_id)
    if not refresh_token.strip():
        raise HTTPException(status_code=401, detail="刷新凭证无效，请重新登录")

    token_hash = hash_refresh_token(refresh_token.strip(), settings.refresh_token_pepper)
    initial_row = (
        connection.execute(
            text(
                """
                SELECT family_id, device_id
                FROM zacks_ios.refresh_tokens
                WHERE token_hash = :token_hash
                """
            ),
            {"token_hash": token_hash},
        )
        .mappings()
        .first()
    )
    if initial_row is None or str(initial_row["device_id"]) != normalized_device:
        raise HTTPException(status_code=401, detail="刷新凭证无效，请重新登录")

    family_id = str(initial_row["family_id"])
    # Serialize all rotations and replay revocations within this token family.
    connection.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"ios_refresh_family:{family_id}"},
    )
    row = (
        connection.execute(
            text(
                """
                SELECT id, user_id, device_id, family_id, replaced_at, replaced_by_hash,
                       expires_at, revoked_at
                FROM zacks_ios.refresh_tokens
                WHERE token_hash = :token_hash
                FOR UPDATE
                """
            ),
            {"token_hash": token_hash},
        )
        .mappings()
        .first()
    )
    if row is None or str(row["device_id"]) != normalized_device:
        raise HTTPException(status_code=401, detail="刷新凭证无效，请重新登录")

    user_id = str(row["user_id"])
    if row["expires_at"] <= now:
        raise HTTPException(status_code=401, detail="登录会话已过期，请重新登录")

    if row["revoked_at"] is not None:
        replaced_at = row["replaced_at"]
        explicitly_revoked = (
            connection.execute(
                text(
                    """
                    SELECT 1
                    FROM zacks_ios.refresh_tokens
                    WHERE family_id = :family_id
                      AND revoked_at IS NOT NULL
                      AND replaced_at IS NULL
                    LIMIT 1
                    """
                ),
                {"family_id": family_id},
            ).scalar_one_or_none()
            is not None
        )
        active_family_count = int(
            connection.execute(
                text(
                    """
                    SELECT count(*)
                    FROM zacks_ios.refresh_tokens
                    WHERE family_id = :family_id
                      AND revoked_at IS NULL
                      AND expires_at > :now
                    """
                ),
                {"family_id": family_id, "now": now},
            ).scalar_one()
        )
        within_grace = bool(
            not explicitly_revoked
            and row["replaced_by_hash"] is not None
            and 1 <= active_family_count <= 2
            and isinstance(replaced_at, datetime)
            and (now - replaced_at) <= timedelta(seconds=settings.refresh_grace_seconds)
        )
        if not within_grace:
            # Refresh token replay outside grace window or after logout revokes the entire family.
            connection.execute(
                text(
                    """
                    UPDATE zacks_ios.refresh_tokens
                    SET revoked_at = COALESCE(revoked_at, :now)
                    WHERE family_id = :family_id
                    """
                ),
                {"now": now, "family_id": family_id},
            )
            if not raise_on_replay:
                return {"_replayDetected": True}
            raise HTTPException(status_code=401, detail="检测到异常令牌重用，请重新登录")

    profile = load_user_profile(connection, user_id=user_id, now=now)
    if profile is None:
        raise HTTPException(status_code=401, detail="账号不可用，请重新登录")

    new_refresh = random_token(36)
    new_hash = hash_refresh_token(new_refresh, settings.refresh_token_pepper)
    refresh_expires = now + timedelta(days=settings.refresh_token_ttl_days)

    if row["revoked_at"] is None:
        connection.execute(
            text(
                """
                UPDATE zacks_ios.refresh_tokens
                SET revoked_at = :now, replaced_at = :now, replaced_by_hash = :new_hash
                WHERE id = :id
                """
            ),
            {"now": now, "new_hash": new_hash, "id": row["id"]},
        )

    connection.execute(
        text(
            """
            INSERT INTO zacks_ios.refresh_tokens(
                id, user_id, device_id, token_hash, family_id, expires_at, created_at
            )
            VALUES (
                :id, :user_id, :device_id, :token_hash, :family_id, :expires_at, :now
            )
            """
        ),
        {
            "id": str(uuid.uuid4()),
            "user_id": user_id,
            "device_id": normalized_device,
            "token_hash": new_hash,
            "family_id": family_id,
            "expires_at": refresh_expires,
            "now": now,
        },
    )
    connection.execute(
        text("UPDATE zacks_ios.users SET last_active_at = :now, updated_at = :now WHERE id = :id"),
        {"now": now, "id": user_id},
    )
    access_token = issue_access_token(
        user_id=user_id,
        device_id=normalized_device,
        settings=settings,
        now=now,
    )
    return {
        "accessToken": access_token,
        "expiresIn": settings.access_token_ttl_seconds,
        "refreshToken": new_refresh,
        "refreshExpiresAt": refresh_expires.isoformat(),
        "user": profile,
    }


def logout_device(
    connection: Connection,
    *,
    user_id: str,
    device_id: str,
    now: datetime,
) -> dict[str, Any]:
    connection.execute(
        text(
            """
            UPDATE zacks_ios.refresh_tokens
            SET revoked_at = :now
            WHERE user_id = :user_id AND device_id = :device_id AND revoked_at IS NULL
            """
        ),
        {"now": now, "user_id": user_id, "device_id": device_id},
    )
    connection.execute(
        text(
            """
            UPDATE zacks_ios.push_devices
            SET revoked_at = :now, updated_at = :now
            WHERE user_id = :user_id AND device_id = :device_id AND revoked_at IS NULL
            """
        ),
        {"now": now, "user_id": user_id, "device_id": device_id},
    )
    return {"success": True, "deviceId": device_id}


def load_stored_apple_refresh_token(
    connection: Connection,
    *,
    user_id: str,
    settings: IosSettings,
) -> str | None:
    """Read and decrypt stored Apple refresh token in a short transaction before HTTP revocation."""
    user = (
        connection.execute(
            text(
                """
                SELECT status, apple_refresh_token_enc
                FROM zacks_ios.users
                WHERE id = :user_id
                """
            ),
            {"user_id": user_id},
        )
        .mappings()
        .first()
    )
    if user is None or user["status"] != "active":
        raise HTTPException(status_code=404, detail="账号不存在或已注销")
    if not user["apple_refresh_token_enc"]:
        return None
    try:
        return decrypt_secret(
            str(user["apple_refresh_token_enc"]),
            settings.apple_refresh_fernet_key,
        )
    except JwtError:
        return None


def delete_account(
    connection: Connection,
    *,
    user_id: str,
    authorization_code: str | None,
    settings: IosSettings,
    apple_client: AppleAuthClient,
    now: datetime,
    apple_token_already_revoked: bool | None = None,
) -> dict[str, Any]:
    connection.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"ios_user:{user_id}"},
    )
    user = (
        connection.execute(
            text(
                """
                SELECT id, status, apple_refresh_token_enc
                FROM zacks_ios.users
                WHERE id = :user_id
                """
            ),
            {"user_id": user_id},
        )
        .mappings()
        .first()
    )
    if user is None or user["status"] != "active":
        raise HTTPException(status_code=404, detail="账号不存在或已注销")

    if apple_token_already_revoked is not None:
        apple_token_revoked = apple_token_already_revoked
    else:
        apple_token_revoked = False
        if settings.siwa_revoke_configured:
            apple_refresh_plain: str | None = None
            if authorization_code and authorization_code.strip():
                try:
                    apple_refresh_plain = apple_client.exchange_authorization_code(
                        authorization_code.strip(),
                        now=now,
                    )
                except AppleAuthError as exc:
                    raise HTTPException(status_code=502, detail=str(exc)) from exc
            elif user["apple_refresh_token_enc"]:
                try:
                    apple_refresh_plain = decrypt_secret(
                        str(user["apple_refresh_token_enc"]),
                        settings.apple_refresh_fernet_key,
                    )
                except JwtError:
                    apple_refresh_plain = None

            if apple_refresh_plain:
                try:
                    apple_client.revoke_refresh_token(apple_refresh_plain, now=now)
                    apple_token_revoked = True
                except AppleAuthError as exc:
                    raise HTTPException(status_code=502, detail=str(exc)) from exc

    connection.execute(
        text(
            """
            UPDATE zacks_ios.refresh_tokens
            SET revoked_at = COALESCE(revoked_at, :now)
            WHERE user_id = :user_id
            """
        ),
        {"now": now, "user_id": user_id},
    )
    connection.execute(
        text(
            """
            UPDATE zacks_ios.push_devices
            SET revoked_at = COALESCE(revoked_at, :now),
                apns_token = 'revoked',
                notifications_authorized = false,
                updated_at = :now
            WHERE user_id = :user_id
            """
        ),
        {"now": now, "user_id": user_id},
    )
    connection.execute(
        text(
            """
            UPDATE zacks_ios.subscriptions
            SET active = false, updated_at = :now
            WHERE user_id = :user_id AND active = true
            """
        ),
        {"now": now, "user_id": user_id},
    )
    connection.execute(
        text(
            """
            UPDATE zacks_ios.push_outbox
            SET status = 'cancelled_account_deleted',
                lease_owner = NULL,
                lease_until = NULL,
                updated_at = :now
            WHERE user_id = :user_id AND status IN ('pending', 'retry')
            """
        ),
        {"now": now, "user_id": user_id},
    )
    connection.execute(
        text(
            """
            UPDATE zacks_ios.entitlements
            SET tier = 'free',
                product_id = NULL,
                original_transaction_id = NULL,
                expires_at = NULL,
                grace_period_expires_at = NULL,
                auto_renew_status = false,
                updated_at = :now
            WHERE user_id = :user_id
            """
        ),
        {"now": now, "user_id": user_id},
    )
    # Clean up demand-board personal links, votes, tags, blocks, and private notes.
    voted_request_ids = [
        str(rid)
        for rid in connection.execute(
            text(
                """
                DELETE FROM zacks_ios.venue_request_votes
                WHERE user_id = :user_id
                RETURNING request_id
                """
            ),
            {"user_id": user_id},
        ).scalars()
    ]
    if voted_request_ids:
        connection.execute(
            text(
                """
                UPDATE zacks_ios.venue_requests r
                SET vote_count = (
                        SELECT count(*)
                        FROM zacks_ios.venue_request_votes v
                        WHERE v.request_id = r.id
                    ),
                    updated_at = :now
                WHERE r.id = ANY(:ids)
                """
            ),
            {"ids": voted_request_ids, "now": now},
        )
    connection.execute(
        text("DELETE FROM zacks_ios.venue_request_tags WHERE user_id = :user_id"),
        {"user_id": user_id},
    )
    connection.execute(
        text(
            """
            DELETE FROM zacks_ios.user_blocks
            WHERE blocker_user_id = :user_id OR blocked_user_id = :user_id
            """
        ),
        {"user_id": user_id},
    )
    connection.execute(
        text(
            """
            UPDATE zacks_ios.venue_requests
            SET submitted_by_user_id = NULL,
                private_booking_notes = NULL,
                updated_at = :now
            WHERE submitted_by_user_id = :user_id
            """
        ),
        {"user_id": user_id, "now": now},
    )
    connection.execute(
        text("DELETE FROM zacks_ios.venue_request_notes WHERE user_id = :user_id"),
        {"user_id": user_id},
    )
    connection.execute(
        text(
            """
            UPDATE zacks_ios.venue_request_comments
            SET user_id = NULL
            WHERE user_id = :user_id
            """
        ),
        {"user_id": user_id},
    )
    connection.execute(
        text(
            """
            UPDATE zacks_ios.content_reports
            SET reporter_user_id = NULL
            WHERE reporter_user_id = :user_id
            """
        ),
        {"user_id": user_id},
    )
    connection.execute(
        text("DELETE FROM zacks_ios.admin_users WHERE user_id = :user_id"),
        {"user_id": user_id},
    )
    connection.execute(
        text(
            """
            UPDATE zacks_ios.users
            SET status = 'deleted',
                apple_sub = NULL,
                apple_refresh_token_enc = NULL,
                deleted_at = :now,
                updated_at = :now
            WHERE id = :user_id
            """
        ),
        {"now": now, "user_id": user_id},
    )
    return {
        "success": True,
        "deletedAt": now.isoformat(),
        "appleTokenRevoked": apple_token_revoked,
    }
