"""Durable APNs consumer (`zacks-push-worker`) for `zacks_ios.push_outbox`."""

from __future__ import annotations

import argparse
import json
import logging
import os
import socket
import time
from datetime import date, datetime, timedelta
from typing import Any, Final

from sqlalchemy import text

from wechat_airflow.host_core.database import transaction
from wechat_airflow.host_core.domain import SHANGHAI, utc_now
from wechat_airflow.host_core.service import runtime_heartbeat
from wechat_airflow.host_core.settings import HostCoreSettings, load_settings
from wechat_airflow.host_core.weather import evaluate_weather

from .apns import (
    ApnsTokenProvider,
    ApnsTransport,
    CurlHttp2ApnsTransport,
    build_apns_headers,
    build_apns_payload,
)
from .database import ensure_ios_schema
from .domain import FREE_DAILY_PUSH_LIMIT, PRO_DAILY_PUSH_LIMIT
from .settings import IosSettings, load_ios_settings

LOGGER = logging.getLogger("zacks.ios_core.push_worker")
PUSH_WORKER_COMPONENT: Final = "zacks-push-worker"
PUSH_WORKER_HEARTBEAT_MAX_AGE_SECONDS: Final = 120
MAX_PUSH_ATTEMPTS: Final = 4
LEASE_SECONDS: Final = 60


def is_within_quiet_hours(
    local_hour: int,
    quiet_start: int | None,
    quiet_end: int | None,
) -> bool:
    if quiet_start is None or quiet_end is None:
        return False
    if quiet_start == quiet_end:
        return False
    if quiet_start < quiet_end:
        return quiet_start <= local_hour < quiet_end
    return local_hour >= quiet_start or local_hour < quiet_end


def next_quiet_hours_end(now: datetime, quiet_end: int) -> datetime:
    local = now.astimezone(SHANGHAI)
    candidate = local.replace(hour=quiet_end, minute=0, second=0, microsecond=0)
    if candidate <= local:
        candidate += timedelta(days=1)
    return candidate


def _retry_backoff(attempt: int) -> timedelta:
    return timedelta(seconds=min(300, 15 * (2 ** max(0, attempt - 1))))


def aggregate_court_alert_rows(
    rows: list[dict[str, Any]],
) -> tuple[str, str, str, str, str | None, str | None]:
    """Merge multiple same-user/device/date court alert rows into one crisp notification."""
    payloads: list[dict[str, Any]] = []
    for row in rows:
        raw = row["payload_json"]
        payloads.append(raw if isinstance(raw, dict) else json.loads(str(raw)))

    first = payloads[0]
    booking_date_str = str(first.get("bookingDate") or rows[0]["booking_date"])
    date_label = booking_date_str[5:] if len(booking_date_str) == 10 else booking_date_str
    venues: list[tuple[str, str]] = []
    seen_venues: set[str] = set()
    for p in payloads:
        vid = str(p.get("venueId") or "")
        vname = str(p.get("venueName") or vid)
        if vid and vid not in seen_venues:
            seen_venues.add(vid)
            venues.append((vid, vname))

    primary_venue_id = venues[0][0] if venues else str(rows[0]["venue_id"])
    primary_venue_name = venues[0][1] if venues else primary_venue_id
    if len(venues) == 1:
        title = f"{primary_venue_name} · {date_label} 有空场"
        collapse_id = f"court:{booking_date_str}:{primary_venue_id}"
    else:
        title = f"{primary_venue_name}等 {len(venues)} 家球场 · {date_label} 有空场"
        collapse_id = f"court:{booking_date_str}:multi"

    slot_snippets: list[str] = []
    for p in payloads[:3]:
        start = str(p.get("startTime") or "")
        end = str(p.get("endTime") or "")
        court = str(p.get("courtName") or "")
        venue_prefix = f"{p.get('venueName')} " if len(venues) > 1 and p.get("venueName") else ""
        slot_snippets.append(f"{venue_prefix}{start}-{end} {court}".strip())
    suffix = f" 等共 {len(payloads)} 个空位" if len(payloads) > 3 else ""
    body = "、".join(slot_snippets) + suffix + "（点击查看并复制订场口令）"
    mini_name = first.get("miniProgramName")
    mini_link = first.get("miniProgramLink")
    return (
        title,
        body,
        collapse_id,
        primary_venue_id,
        str(mini_name) if mini_name else None,
        str(mini_link) if mini_link else None,
    )


def _worker_id() -> str:
    return f"ios-push:{socket.gethostname()}:{os.getpid()}"


def _release_expired_leases(now: datetime) -> int:
    with transaction() as connection:
        result = connection.execute(
            text(
                """
                UPDATE zacks_ios.push_outbox
                SET status = 'retry',
                    lease_owner = NULL,
                    lease_until = NULL,
                    updated_at = :now
                WHERE status = 'processing' AND lease_until IS NOT NULL AND lease_until <= :now
                """
            ),
            {"now": now},
        )
        return int(result.rowcount or 0)


def _expire_past_slots(now: datetime) -> int:
    with transaction() as connection:
        result = connection.execute(
            text(
                """
                UPDATE zacks_ios.push_outbox
                SET status = 'expired',
                    lease_owner = NULL,
                    lease_until = NULL,
                    updated_at = :now
                WHERE status IN ('pending', 'retry') AND slot_start_at <= :now
                """
            ),
            {"now": now},
        )
        return int(result.rowcount or 0)


def _claim_next_batch(worker_id: str, now: datetime) -> list[dict[str, Any]]:
    lease_until = now + timedelta(seconds=LEASE_SECONDS)
    with transaction() as connection:
        seed = (
            connection.execute(
                text(
                    """
                    SELECT id, user_id, device_id, booking_date, kind
                    FROM zacks_ios.push_outbox
                    WHERE status IN ('pending', 'retry')
                      AND next_attempt_at <= :now
                      AND slot_start_at > :now
                    ORDER BY
                        CASE WHEN kind = 'self_test' THEN 0 ELSE 1 END ASC,
                        CASE WHEN tier = 'pro' THEN 0 ELSE 1 END ASC,
                        created_at ASC
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                    """
                ),
                {"now": now},
            )
            .mappings()
            .first()
        )
        if seed is None:
            return []

        if seed["kind"] == "self_test":
            rows = [
                dict(row)
                for row in connection.execute(
                    text(
                        """
                        UPDATE zacks_ios.push_outbox
                        SET status = 'processing',
                            lease_owner = :worker,
                            lease_until = :lease_until,
                            attempt_count = attempt_count + 1,
                            updated_at = :now
                        WHERE id = :id
                        RETURNING *
                        """
                    ),
                    {"worker": worker_id, "lease_until": lease_until, "now": now, "id": seed["id"]},
                ).mappings()
            ]
            return rows

        # Aggregate all ready court alerts for the same (user, device, booking_date).
        candidate_ids = list(
            connection.execute(
                text(
                    """
                    SELECT id
                    FROM zacks_ios.push_outbox
                    WHERE user_id = :user_id
                      AND device_id = :device_id
                      AND booking_date = :booking_date
                      AND kind = 'court_alert'
                      AND status IN ('pending', 'retry')
                      AND next_attempt_at <= :now
                      AND slot_start_at > :now
                    ORDER BY created_at ASC
                    FOR UPDATE SKIP LOCKED
                    LIMIT 20
                    """
                ),
                {
                    "user_id": seed["user_id"],
                    "device_id": seed["device_id"],
                    "booking_date": seed["booking_date"],
                    "now": now,
                },
            ).scalars()
        )
        if not candidate_ids:
            return []
        return [
            dict(row)
            for row in connection.execute(
                text(
                    """
                    UPDATE zacks_ios.push_outbox
                    SET status = 'processing',
                        lease_owner = :worker,
                        lease_until = :lease_until,
                        attempt_count = attempt_count + 1,
                        updated_at = :now
                    WHERE id = ANY(:ids)
                    RETURNING *
                    """
                ),
                {
                    "worker": worker_id,
                    "lease_until": lease_until,
                    "now": now,
                    "ids": candidate_ids,
                },
            ).mappings()
        ]


def _mark_batch_status(
    row_ids: list[str],
    *,
    status: str,
    now: datetime,
    apns_id: str | None = None,
    apns_status: int | None = None,
    apns_reason: str | None = None,
    next_attempt_at: datetime | None = None,
) -> None:
    with transaction() as connection:
        connection.execute(
            text(
                """
                UPDATE zacks_ios.push_outbox
                SET status = :status,
                    lease_owner = NULL,
                    lease_until = NULL,
                    apns_id = COALESCE(:apns_id, apns_id),
                    apns_status = COALESCE(:apns_status, apns_status),
                    apns_reason = COALESCE(:apns_reason, apns_reason),
                    next_attempt_at = COALESCE(:next_attempt_at, next_attempt_at),
                    submitted_at = CASE WHEN :status = 'submitted' THEN :now ELSE submitted_at END,
                    failed_at = CASE WHEN :status = 'failed_permanent' THEN :now ELSE failed_at END,
                    updated_at = :now
                WHERE id = ANY(:ids)
                """
            ),
            {
                "status": status,
                "apns_id": apns_id,
                "apns_status": apns_status,
                "apns_reason": apns_reason,
                "next_attempt_at": next_attempt_at,
                "now": now,
                "ids": row_ids,
            },
        )


def _process_batch(
    rows: list[dict[str, Any]],
    *,
    settings: IosSettings,
    host_settings: HostCoreSettings,
    token_provider: ApnsTokenProvider,
    transport: ApnsTransport,
    now: datetime,
) -> str:
    row_ids = [str(r["id"]) for r in rows]
    first = rows[0]
    user_id = str(first["user_id"])
    device_id = str(first["device_id"])
    kind = str(first["kind"])
    booking_date_val = first["booking_date"]
    booking_date_str = (
        booking_date_val.isoformat()
        if isinstance(booking_date_val, date)
        else str(booking_date_val)
    )
    shanghai_today = now.astimezone(SHANGHAI).date()

    # Pre-send rechecks inside a short read/reserve transaction.
    with transaction() as connection:
        user = (
            connection.execute(
                text(
                    """
                    SELECT status, quiet_hours_start, quiet_hours_end,
                           weather_gate_enabled, sound_preference, time_sensitive_enabled
                    FROM zacks_ios.users
                    WHERE id = :user_id
                    """
                ),
                {"user_id": user_id},
            )
            .mappings()
            .first()
        )
        device = (
            connection.execute(
                text(
                    """
                    SELECT apns_token, apns_environment, notifications_authorized, revoked_at
                    FROM zacks_ios.push_devices
                    WHERE user_id = :user_id AND device_id = :device_id
                    """
                ),
                {"user_id": user_id, "device_id": device_id},
            )
            .mappings()
            .first()
        )
        if user is None or user["status"] != "active":
            _mark_status_in_tx(connection, row_ids, "cancelled_account_deleted", now)
            return "cancelled"
        if (
            device is None
            or device["revoked_at"] is not None
            or not device["notifications_authorized"]
        ):
            _mark_status_in_tx(connection, row_ids, "cancelled_device_revoked", now)
            return "cancelled"

        ent = (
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
        is_pro = bool(
            ent
            and ent["tier"] == "pro"
            and max(
                (
                    dt
                    for dt in (ent["expires_at"], ent["grace_period_expires_at"])
                    if isinstance(dt, datetime)
                ),
                default=now - timedelta(seconds=1),
            )
            > now
        )

        if kind == "court_alert":
            local_hour = now.astimezone(SHANGHAI).hour
            if is_within_quiet_hours(
                local_hour, user["quiet_hours_start"], user["quiet_hours_end"]
            ):
                resume_at = next_quiet_hours_end(now, int(user["quiet_hours_end"]))
                earliest_start = min(r["slot_start_at"] for r in rows)
                if resume_at >= earliest_start:
                    _mark_status_in_tx(connection, row_ids, "cancelled_quiet_hours", now)
                else:
                    connection.execute(
                        text(
                            """
                            UPDATE zacks_ios.push_outbox
                            SET status = 'retry',
                                lease_owner = NULL,
                                lease_until = NULL,
                                next_attempt_at = :resume_at,
                                updated_at = :now
                            WHERE id = ANY(:ids)
                            """
                        ),
                        {"resume_at": resume_at, "now": now, "ids": row_ids},
                    )
                return "deferred_quiet"

            paused = connection.execute(
                text(
                    """
                    SELECT paused FROM zacks_ios.notification_date_pauses
                    WHERE user_id = :user_id AND booking_date = :booking_date
                    """
                ),
                {"user_id": user_id, "booking_date": booking_date_val},
            ).scalar_one_or_none()
            if paused:
                _mark_status_in_tx(connection, row_ids, "cancelled_paused", now)
                return "cancelled_paused"

            event_keys = [str(r["event_key"]) for r in rows]
            still_open = set(
                connection.execute(
                    text(
                        """
                        SELECT DISTINCT event_key
                        FROM zacks.current_availability
                        WHERE event_key = ANY(:keys)
                        """
                    ),
                    {"keys": event_keys},
                ).scalars()
            )
            live_rows = [r for r in rows if str(r["event_key"]) in still_open]
            stale_ids = [str(r["id"]) for r in rows if str(r["event_key"]) not in still_open]
            if stale_ids:
                _mark_status_in_tx(connection, stale_ids, "expired", now)
            if not live_rows:
                return "expired"
            rows = live_rows
            row_ids = [str(r["id"]) for r in rows]

            if user["weather_gate_enabled"] and host_settings.weather_gate_enabled:
                decision = evaluate_weather(host_settings, booking_date=booking_date_str)
                if not decision.send_email:
                    _mark_status_in_tx(connection, row_ids, "cancelled_weather", now)
                    return "cancelled_weather"

            daily_limit = PRO_DAILY_PUSH_LIMIT if is_pro else FREE_DAILY_PUSH_LIMIT
            used = int(
                connection.execute(
                    text(
                        """
                        INSERT INTO zacks_ios.push_daily_claims(
                            user_id, shanghai_day, used_count, updated_at
                        )
                        VALUES (:user_id, :day, 0, :now)
                        ON CONFLICT (user_id, shanghai_day) DO NOTHING
                        """
                    ),
                    {"user_id": user_id, "day": shanghai_today, "now": now},
                ).rowcount
                or 0
            )
            _ = used
            claimed = connection.execute(
                text(
                    """
                    UPDATE zacks_ios.push_daily_claims
                    SET used_count = used_count + 1, updated_at = :now
                    WHERE user_id = :user_id
                      AND shanghai_day = :day
                      AND used_count < :limit
                    RETURNING used_count
                    """
                ),
                {"user_id": user_id, "day": shanghai_today, "limit": daily_limit, "now": now},
            ).scalar_one_or_none()
            if claimed is None:
                _mark_status_in_tx(connection, row_ids, "cancelled_quota", now)
                return "cancelled_quota"

        apns_token = str(device["apns_token"])
        apns_env = str(device["apns_environment"] or "production")
        sound_pref = str(user["sound_preference"] or "tennis_pop")
        time_sensitive = is_pro and bool(user["time_sensitive_enabled"])

    # Build APNs payload & headers outside the DB transaction before external HTTP/2 I/O.
    if kind == "self_test":
        raw_payload = first["payload_json"]
        p = raw_payload if isinstance(raw_payload, dict) else json.loads(str(raw_payload))
        title = str(p.get("title") or "Zacks 网球 · 推送测试")
        body = str(p.get("body") or "推送通道正常")
        collapse_id = str(first["collapse_id"])
        venue_id = "self_test"
        mini_name = None
        mini_link = None
        self_test = True
        expiration_epoch = int((now + timedelta(minutes=10)).timestamp())
    else:
        title, body, collapse_id, venue_id, mini_name, mini_link = aggregate_court_alert_rows(rows)
        self_test = False
        earliest_start = min(r["slot_start_at"] for r in rows)
        expiration_epoch = int(min(earliest_start, now + timedelta(minutes=30)).timestamp())

    apns_payload = build_apns_payload(
        title=title,
        body=body,
        booking_date=booking_date_str,
        venue_id=venue_id,
        sound_preference=sound_pref,
        time_sensitive=time_sensitive,
        mini_program_name=mini_name,
        mini_program_link=mini_link,
        self_test=self_test,
    )
    bearer_jwt = token_provider.token(now)
    apns_headers = build_apns_headers(
        bundle_id=settings.bundle_id,
        bearer_jwt=bearer_jwt,
        collapse_id=collapse_id,
        expiration_epoch=expiration_epoch,
    )
    result = transport.send(
        device_token=apns_token,
        environment=apns_env,
        headers=apns_headers,
        payload=apns_payload,
    )

    if result.status_code == 200:
        _mark_batch_status(
            row_ids,
            status="submitted",
            now=now,
            apns_id=result.apns_id,
            apns_status=200,
        )
        return "submitted"

    if result.uncertain:
        _mark_batch_status(
            row_ids,
            status="submission_unknown",
            now=now,
            apns_id=result.apns_id,
            apns_status=result.status_code or None,
            apns_reason=result.reason,
        )
        return "submission_unknown"

    if result.invalid_token:
        with transaction() as connection:
            connection.execute(
                text(
                    """
                    UPDATE zacks_ios.push_devices
                    SET revoked_at = COALESCE(revoked_at, :now),
                        notifications_authorized = false,
                        updated_at = :now
                    WHERE user_id = :user_id AND device_id = :device_id
                    """
                ),
                {"now": now, "user_id": user_id, "device_id": device_id},
            )
        _mark_batch_status(
            row_ids,
            status="failed_permanent",
            now=now,
            apns_status=result.status_code,
            apns_reason=result.reason,
        )
        return "invalid_token"

    max_attempts_reached = max(int(r["attempt_count"]) for r in rows) >= MAX_PUSH_ATTEMPTS
    if result.retryable and not max_attempts_reached:
        next_at = now + _retry_backoff(max(int(r["attempt_count"]) for r in rows))
        _mark_batch_status(
            row_ids,
            status="retry",
            now=now,
            apns_status=result.status_code or None,
            apns_reason=result.reason,
            next_attempt_at=next_at,
        )
        return "retry"

    _mark_batch_status(
        row_ids,
        status="failed_permanent",
        now=now,
        apns_status=result.status_code or None,
        apns_reason=result.reason,
    )
    return "failed"


def _mark_status_in_tx(connection: Any, row_ids: list[str], status: str, now: datetime) -> None:
    connection.execute(
        text(
            """
            UPDATE zacks_ios.push_outbox
            SET status = :status, lease_owner = NULL, lease_until = NULL, updated_at = :now
            WHERE id = ANY(:ids)
            """
        ),
        {"status": status, "now": now, "ids": row_ids},
    )


def run_push_cycle(
    worker_id: str,
    settings: IosSettings,
    host_settings: HostCoreSettings,
    *,
    transport: ApnsTransport,
    token_provider: ApnsTokenProvider | None = None,
    now: datetime | None = None,
    max_batches: int = 20,
) -> dict[str, int]:
    current = now or utc_now()
    counts: dict[str, int] = {"submitted": 0, "skipped": 0, "failed": 0, "retried": 0, "unknown": 0}
    _release_expired_leases(current)
    _expire_past_slots(current)

    with transaction() as connection:
        push_enabled = bool(
            connection.execute(
                text("SELECT push_enabled FROM zacks_ios.runtime_control WHERE singleton = true")
            ).scalar_one()
        )
    if not push_enabled or not settings.apns_configured:
        return counts

    provider = token_provider or ApnsTokenProvider(settings)
    for _ in range(max_batches):
        batch = _claim_next_batch(worker_id, current)
        if not batch:
            break
        outcome = _process_batch(
            batch,
            settings=settings,
            host_settings=host_settings,
            token_provider=provider,
            transport=transport,
            now=current,
        )
        if outcome == "submitted":
            counts["submitted"] += 1
        elif outcome == "retry":
            counts["retried"] += 1
        elif outcome == "submission_unknown":
            counts["unknown"] += 1
        elif outcome in {"failed", "invalid_token"}:
            counts["failed"] += 1
        else:
            counts["skipped"] += 1
    return counts


def push_worker_health() -> bool:
    with transaction() as connection:
        row = (
            connection.execute(
                text(
                    """
                    SELECT deployment_commit, healthy, updated_at
                    FROM zacks.runtime_heartbeats
                    WHERE component = :component
                    """
                ),
                {"component": PUSH_WORKER_COMPONENT},
            )
            .mappings()
            .first()
        )
    return bool(
        row
        and row["healthy"]
        and row["deployment_commit"] == os.environ.get("DEPLOYMENT_COMMIT")
        and row["updated_at"] > utc_now() - timedelta(seconds=PUSH_WORKER_HEARTBEAT_MAX_AGE_SECONDS)
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--healthcheck", action="store_true")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if args.healthcheck:
        raise SystemExit(0 if push_worker_health() else 1)

    ensure_ios_schema()
    worker_id = _worker_id()
    transport = CurlHttp2ApnsTransport()
    poll_interval = max(1.0, float(os.environ.get("IOS_PUSH_POLL_INTERVAL_SECONDS", "2")))
    while True:
        settings = load_ios_settings()
        host_settings = load_settings()
        counts = run_push_cycle(worker_id, settings, host_settings, transport=transport)
        runtime_heartbeat(
            PUSH_WORKER_COMPONENT,
            settings.deployment_commit,
            {"counts": counts, "apnsConfigured": settings.apns_configured},
        )
        if args.once:
            break
        time.sleep(poll_interval)


if __name__ == "__main__":
    main()
