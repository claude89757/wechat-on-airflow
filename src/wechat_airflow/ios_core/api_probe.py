"""Transaction-rollback production readiness probe for `zacks_ios` (zero real pushes)."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import text

from wechat_airflow.host_core.database import get_engine
from wechat_airflow.host_core.domain import SHANGHAI, utc_now

from .apple_auth import VerifiedAppleIdentity
from .auth_service import delete_account, rotate_refresh_token, sign_in_with_apple
from .database import IOS_SCHEMA_REVISION, ios_schema_ready
from .settings import load_ios_settings
from .subscriptions_service import (
    create_subscription,
    list_subscriptions_and_pauses,
    register_push_device,
    update_date_pauses,
)
from .widget_service import build_widget_summary


class _ProbeAppleClient:
    """In-memory stub ensuring the probe NEVER makes outbound requests to Apple."""

    def __init__(self, sub: str) -> None:
        self._sub = sub

    def verify_identity_token(
        self,
        identity_token: str,
        *,
        raw_nonce: str | None,
        now: Any,
    ) -> VerifiedAppleIdentity:
        return VerifiedAppleIdentity(subject=self._sub, is_private_email=True)

    def exchange_authorization_code(self, authorization_code: str, *, now: Any) -> str | None:
        return None

    def revoke_refresh_token(self, refresh_token: str, *, now: Any) -> None:
        return None


def run_ios_transaction_probe() -> dict[str, Any]:
    """Exercise the core `zacks_ios` DB lifecycle inside a rolled-back transaction."""
    now = utc_now()
    settings = load_ios_settings()
    ready = ios_schema_ready()
    if not ready:
        return {
            "ok": False,
            "mode": "production_transaction_rollback",
            "schemaReady": False,
            "schemaRevision": IOS_SCHEMA_REVISION,
            "externalTestSends": 0,
            "generatedAt": now.isoformat(),
        }

    engine = get_engine()
    checks: dict[str, bool] = {}
    with engine.connect() as connection:
        tx = connection.begin()
        try:
            probe_sub = f"probe:{uuid.uuid4().hex}"
            device_id = str(uuid.uuid4())
            auth = sign_in_with_apple(
                connection,
                identity_token="probe.token",
                raw_nonce=None,
                authorization_code=None,
                device_id=device_id,
                settings=settings,
                apple_client=_ProbeAppleClient(probe_sub),
                now=now,
            )
            user_id = str(auth["user"]["userId"])
            checks["appleSignInUpsert"] = bool(user_id and auth["accessToken"])

            rotated = rotate_refresh_token(
                connection,
                refresh_token=str(auth["refreshToken"]),
                device_id=device_id,
                settings=settings,
                now=now + timedelta(seconds=2),
            )
            checks["refreshTokenRotation"] = rotated["refreshToken"] != auth["refreshToken"]

            register_push_device(
                connection,
                user_id=user_id,
                device_id=device_id,
                payload={"apnsToken": "0" * 64, "apnsEnvironment": "sandbox"},
                now=now,
            )
            checks["apnsDeviceRegistration"] = True

            sub = create_subscription(
                connection,
                user_id=user_id,
                payload={
                    "venueIds": ["szw"],
                    "startTime": "18:00",
                    "endTime": "21:00",
                    "weekdays": [1, 2, 3, 4, 5, 6, 7],
                    "termCode": "7d",
                },
                now=now,
            )
            checks["subscriptionCreate"] = bool(sub["subscription"]["id"])

            tomorrow = (now.astimezone(SHANGHAI).date() + timedelta(days=1)).isoformat()
            pause = update_date_pauses(
                connection,
                user_id=user_id,
                action="pause",
                raw_dates=[tomorrow],
                now=now,
            )
            checks["datePauseAtomic"] = tomorrow in pause["pausedDates"]

            listed = list_subscriptions_and_pauses(connection, user_id=user_id, now=now)
            checks["subscriptionList"] = len(listed["subscriptions"]) == 1

            widget = build_widget_summary(connection, user_id=user_id, now=now)
            checks["widgetFreeGate"] = widget["proActive"] is False

            deleted = delete_account(
                connection,
                user_id=user_id,
                authorization_code=None,
                settings=settings,
                apple_client=_ProbeAppleClient(probe_sub),
                now=now + timedelta(seconds=3),
            )
            checks["instantAccountDeletion"] = deleted["success"] is True

            push_switch = connection.execute(
                text("SELECT push_enabled FROM zacks_ios.runtime_control WHERE singleton = true")
            ).scalar_one()
            checks["runtimeControlReadable"] = isinstance(push_switch, bool)
        finally:
            tx.rollback()

    return {
        "ok": all(checks.values()),
        "complete": True,
        "mode": "production_transaction_rollback",
        "deploymentCommit": settings.deployment_commit,
        "schemaReady": True,
        "schemaRevision": IOS_SCHEMA_REVISION,
        "externalTestSends": 0,
        "checks": checks,
        "generatedAt": now.isoformat(),
    }


def main() -> None:
    report = run_ios_transaction_probe()
    print(json.dumps(report, ensure_ascii=False))
    raise SystemExit(0 if report["ok"] else 1)


if __name__ == "__main__":
    main()
