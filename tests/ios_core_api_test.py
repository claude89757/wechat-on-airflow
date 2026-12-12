"""FastAPI contract tests for `/zacks-api/api/ios/*` endpoints."""

from __future__ import annotations

import importlib
from contextlib import contextmanager
from datetime import UTC, date, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from wechat_airflow.host_core import api
from wechat_airflow.host_core.domain import DURABLE_VENUES, VENUES
from wechat_airflow.host_core.settings import HostCoreSettings

ios_router_module = importlib.import_module("wechat_airflow.ios_core.router")

EDGE_HEADERS = {"X-Zacks-Edge-Token": "test-ios-edge-token"}


class _FakeResult:
    def __init__(self, *, rows: list[dict[str, Any]] | None = None, scalar: Any = None) -> None:
        self._rows = rows or []
        self._scalar = scalar

    def mappings(self) -> _FakeResult:
        return self

    def all(self) -> list[dict[str, Any]]:
        return list(self._rows)

    def first(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None

    def __iter__(self):  # type: ignore[no-untyped-def]
        return iter(self._rows)

    def scalar_one(self) -> Any:
        return self._scalar


class _FakeConnection:
    def __init__(self, venue_rows: list[dict[str, Any]], slot_rows: list[dict[str, Any]]) -> None:
        self._venue_rows = venue_rows
        self._slot_rows = slot_rows

    def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _FakeResult:
        sql = str(statement)
        if "FROM zacks.venue_status" in sql:
            if params and "venue_id" in params:
                matched = [r for r in self._venue_rows if r["venue_id"] == params["venue_id"]]
                return _FakeResult(rows=matched)
            return _FakeResult(rows=self._venue_rows)
        if "FROM zacks.observed_slots" in sql:
            assert "zacks.current_availability" in sql, (
                "iOS endpoints must filter against zacks.current_availability, never stale observed_slots"
            )
            if params and "venue_id" in params:
                matched = [r for r in self._slot_rows if r["venue_id"] == params["venue_id"]]
                return _FakeResult(rows=matched)
            return _FakeResult(rows=self._slot_rows)
        if "FROM zacks_ios.runtime_control" in sql:
            return _FakeResult(scalar=False)
        if "FROM zacks_ios.venue_requests" in sql:
            return _FakeResult(rows=[])
        raise AssertionError(f"Unexpected SQL in test: {sql}")


@pytest.fixture
def ios_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("ZACKS_EDGE_TOKEN", "test-ios-edge-token")
    monkeypatch.setenv("ZACKS_VERIFICATION_PEPPER", "test-pepper")
    monkeypatch.setenv("ZACKS_INVITE_PEPPER", "test-invite-pepper")
    monkeypatch.setenv("DEPLOYMENT_COMMIT", "a" * 40)

    checked_at = datetime(2026, 12, 11, 6, 0, tzinfo=UTC)
    venue_rows = [
        {
            "venue_id": venue_id,
            "venue_name": venue_name,
            "healthy": True,
            "last_inspection_at": checked_at,
            "last_notification_at": None,
        }
        for venue_id, venue_name in sorted(DURABLE_VENUES.items())
    ]
    slot_rows = [
        {
            "event_key": "szw:2026-12-12:1号场:19:00-20:00",
            "venue_id": "szw",
            "court_name": "1号场",
            "booking_date": date(2026, 12, 12),
            "start_time": "19:00",
            "end_time": "20:00",
            "first_observed_at": checked_at,
            "last_observed_at": checked_at,
        },
        {
            "event_key": "szw:2026-12-12:1号场:20:00-21:00",
            "venue_id": "szw",
            "court_name": "1号场",
            "booking_date": date(2026, 12, 12),
            "start_time": "20:00",
            "end_time": "21:00",
            "first_observed_at": checked_at,
            "last_observed_at": checked_at,
        },
        {
            # Non-active / retired venue slot must never surface in iOS bootstrap.
            "event_key": "retired_demo:2026-12-12:2号场:18:00-19:00",
            "venue_id": "retired_demo",
            "court_name": "2号场",
            "booking_date": date(2026, 12, 12),
            "start_time": "18:00",
            "end_time": "19:00",
            "first_observed_at": checked_at,
            "last_observed_at": checked_at,
        },
    ]

    @contextmanager
    def fake_transaction():  # type: ignore[no-untyped-def]
        yield _FakeConnection(venue_rows, slot_rows)

    monkeypatch.setattr(
        api,
        "_settings",
        lambda: HostCoreSettings(
            deployment_commit="a" * 40,
            observation_mode="host",
            delivery_owner="airflow_host",
            wechat_gate_source="airflow_host",
            edge_token="test-ios-edge-token",
            verification_pepper="test-pepper",
            invite_pepper="test-invite-pepper",
            standard_daily_email_limit=10,
            priority_daily_email_limit=100,
            standard_active_subscription_limit=5,
            priority_active_subscription_limit=10,
            notification_daily_send_limit=500,
            weather_gate_enabled=False,
            weather_threshold_mm=0.2,
            weather_latitude=22.5431,
            weather_longitude=114.0579,
            redis_url=None,
        ),
    )
    monkeypatch.setattr(ios_router_module, "ensure_ios_schema", lambda: None)
    monkeypatch.setattr(ios_router_module, "ios_schema_ready", lambda: True)
    monkeypatch.setattr(ios_router_module, "transaction", fake_transaction)
    monkeypatch.setattr(ios_router_module, "utc_now", lambda: checked_at)
    return TestClient(api.app, raise_server_exceptions=True)


def test_ios_endpoints_require_edge_token(ios_client: TestClient) -> None:
    response = ios_client.get("/zacks-api/api/ios/bootstrap")
    assert response.status_code == 401


def test_ios_bootstrap_returns_sorted_active_venues_slots_and_booking_channels(
    ios_client: TestClient,
) -> None:
    response = ios_client.get("/zacks-api/api/ios/bootstrap", headers=EDGE_HEADERS)
    assert response.status_code == 200
    payload = response.json()

    assert payload["metrics"]["totalVenues"] == len(VENUES)
    assert payload["metrics"]["healthyVenues"] == len(VENUES)
    assert payload["metrics"]["venuesWithSlots"] == 1
    assert payload["metrics"]["totalAvailableSlots"] == 2
    assert payload["identity"]["authenticated"] is False
    assert payload["identity"]["tier"] == "free"
    assert payload["lulu"]["state"] == "celebrating"
    assert payload["service"]["minimumIosVersion"] == "17.0"
    assert payload["service"]["pushEnabled"] is False

    venues = payload["venues"]
    assert len(venues) == len(VENUES)
    assert all(item["id"] != "retired_demo" for item in venues)
    # Venue with open slots floats to the top.
    top = venues[0]
    assert top["id"] == "szw"
    assert top["availableSlotCount"] == 2
    assert top["bookingChannel"]["miniProgramName"] == "未来荟"
    assert top["bookingChannel"]["miniProgramLink"].startswith("#小程序://未来荟/")


def test_ios_venue_slots_endpoint_returns_single_venue_and_rejects_retired_or_unknown(
    ios_client: TestClient,
) -> None:
    ok = ios_client.get("/zacks-api/api/ios/venues/szw/slots", headers=EDGE_HEADERS)
    assert ok.status_code == 200
    body = ok.json()
    assert body["venue"]["id"] == "szw"
    assert body["venue"]["availableSlotCount"] == 2
    assert body["venue"]["availableSlots"][0]["bookingDate"] == "2026-12-12"

    retired = ios_client.get("/zacks-api/api/ios/venues/retired_demo/slots", headers=EDGE_HEADERS)
    assert retired.status_code == 404

    unknown = ios_client.get("/zacks-api/api/ios/venues/nonexistent/slots", headers=EDGE_HEADERS)
    assert unknown.status_code == 404


def test_ios_healthz_reports_schema_and_push_switch(ios_client: TestClient) -> None:
    response = ios_client.get("/zacks-api/api/ios/healthz", headers=EDGE_HEADERS)
    assert response.status_code == 200
    assert response.headers.get("cache-control") == "no-store"
    assert response.headers.get("vary") == "Authorization"
    payload = response.json()
    assert payload["ok"] is True
    assert payload["service"] == "zacks-ios-api"
    assert payload["schemaReady"] is True
    assert payload["pushEnabled"] is False
    assert payload["deploymentCommit"] == "a" * 40


def test_ios_bootstrap_returns_401_for_expired_bearer_so_client_refreshes(
    ios_client: TestClient,
) -> None:
    from wechat_airflow.ios_core.jwt_crypto import sign_hs256
    from wechat_airflow.ios_core.settings import load_ios_settings

    settings = load_ios_settings()
    expired_token = sign_hs256(
        {
            "sub": "user-1",
            "did": "11111111-1111-4111-8111-111111111111",
            "typ": "ios_access",
            "exp": 1000,
        },
        settings.access_jwt_secret,
    )
    response = ios_client.get(
        "/zacks-api/api/ios/bootstrap",
        headers={**EDGE_HEADERS, "Authorization": f"Bearer {expired_token}"},
    )
    assert response.status_code == 401
    assert response.headers.get("cache-control") == "no-store"
    assert "error" in response.json()

    malformed = ios_client.get(
        "/zacks-api/api/ios/bootstrap",
        headers={**EDGE_HEADERS, "Authorization": "bearer not-a-jwt"},
    )
    assert malformed.status_code == 401

    # Validation errors return {"error": ...} instead of raw FastAPI {"detail": [...]}.
    bad_body = ios_client.post(
        "/zacks-api/api/ios/auth/apple",
        headers=EDGE_HEADERS,
        json={},
    )
    assert bad_body.status_code == 422
    assert "error" in bad_body.json()


def test_patch_preferences_preserves_partial_patch_and_clears_full_struct_without_quiet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Backward-compat: Build 3 sends full struct omitting nil quiet hours; single-field patch preserves."""
    from datetime import UTC, datetime

    from wechat_airflow.ios_core.subscriptions_service import update_preferences

    class _FakeResult:
        def __init__(self, row: dict[str, object] | None = None) -> None:
            self._row = row

        def mappings(self) -> _FakeResult:
            return self

        def first(self) -> dict[str, object] | None:
            return self._row

    class _FakeConn:
        def __init__(self) -> None:
            self.existing: dict[str, object] = {
                "quiet_hours_start": 23,
                "quiet_hours_end": 7,
                "weather_gate_enabled": True,
                "sound_preference": "tennis_pop",
                "time_sensitive_enabled": True,
            }
            self.last_params: dict[str, object] = {}

        def execute(self, statement: object, params: dict[str, object]) -> _FakeResult:
            sql = str(statement)
            if "SELECT quiet_hours_start" in sql:
                return _FakeResult(self.existing)
            self.last_params = dict(params)
            self.existing.update(
                {
                    "quiet_hours_start": params["quiet_start"],
                    "quiet_hours_end": params["quiet_end"],
                    "weather_gate_enabled": params["weather_gate"],
                    "sound_preference": params["sound"],
                    "time_sensitive_enabled": params["time_sensitive"],
                }
            )
            return _FakeResult()

    now = datetime(2026, 12, 12, 6, 0, tzinfo=UTC)
    conn = _FakeConn()

    # 1. Partial single-field PATCH preserves quietHoursStart/End (23..7).
    partial = update_preferences(
        conn,  # type: ignore[arg-type]
        user_id="user-1",
        payload={"weatherGateEnabled": False},
        now=now,
        provided_fields={"weatherGateEnabled"},
    )
    assert partial["quietHoursStart"] == 23
    assert partial["quietHoursEnd"] == 7
    assert partial["weatherGateEnabled"] is False

    # 2. Legacy full-struct PATCH omitting nil quiet hours clears quietHoursStart/End to None.
    cleared = update_preferences(
        conn,  # type: ignore[arg-type]
        user_id="user-1",
        payload={
            "weatherGateEnabled": True,
            "soundPreference": "tennis_pop",
            "timeSensitiveEnabled": True,
        },
        now=now,
        provided_fields={"weatherGateEnabled", "soundPreference", "timeSensitiveEnabled"},
    )
    assert cleared["quietHoursStart"] is None
    assert cleared["quietHoursEnd"] is None
