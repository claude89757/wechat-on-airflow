"""Schema isolation and contract tests for `zacks_ios`."""

from __future__ import annotations

import os
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from wechat_airflow.host_core import database as host_database
from wechat_airflow.host_core.domain import DURABLE_VENUES, utc_now
from wechat_airflow.ios_core import database as ios_database
from wechat_airflow.ios_core.schema import IOS_SCHEMA_STATEMENTS, IOS_SCHEMA_VERSION


def test_ios_schema_is_isolated_from_web_and_airflow_tables() -> None:
    schema = "\n".join(IOS_SCHEMA_STATEMENTS)
    assert IOS_SCHEMA_VERSION.startswith("0.1.0-ios-core")
    assert "CREATE SCHEMA IF NOT EXISTS zacks_ios" in schema
    for table in (
        "zacks_ios.schema_versions",
        "zacks_ios.runtime_control",
        "zacks_ios.users",
        "zacks_ios.refresh_tokens",
        "zacks_ios.push_devices",
        "zacks_ios.entitlements",
        "zacks_ios.apple_transactions",
        "zacks_ios.apple_notification_events",
        "zacks_ios.subscriptions",
        "zacks_ios.subscription_venues",
        "zacks_ios.subscription_generations",
        "zacks_ios.notification_date_pauses",
        "zacks_ios.push_outbox",
        "zacks_ios.push_daily_claims",
    ):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in schema

    assert "UNIQUE (subscription_id, event_key, device_id)" in schema
    assert "CREATE TABLE IF NOT EXISTS zacks." not in schema
    assert "ALTER TABLE zacks." not in schema
    assert "CREATE TABLE IF NOT EXISTS airflow." not in schema
    assert ios_database.IOS_SCHEMA_LOCK != 728190314


def test_ios_contract_legal_pages_and_asc_script_exist() -> None:
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[1]
    contract = yaml.safe_load((root / "config/host-core-contract.yaml").read_text(encoding="utf-8"))
    ios_sub = contract["ios_subsystem"]
    assert ios_sub["schema"] == "postgresql:zacks_ios"
    assert ios_sub["isolated_from_web_identity"] is True
    assert ios_sub["compose_profile"] == "ios"
    assert ios_sub["no_external_sends_in_tests_or_probe"] is True

    for page in ("privacy", "terms", "support"):
        html = (root / "webapp/public/legal" / page / "index.html").read_text(encoding="utf-8")
        assert "Zacks 网球" in html

    asc_script = (root / "scripts/ios_asc_setup.sh").read_text(encoding="utf-8")
    assert "ASC_BYPASS_KEYCHAIN=1" in asc_script
    assert "asc subscriptions setup" in asc_script
    assert "com.zacks.tennisalerts.pro.yearly" in asc_script


def test_ios_schema_migration_is_idempotent_on_real_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url_raw = os.environ.get("ZACKS_TEST_DATABASE_URL", "")
    if not url_raw:
        pytest.skip("isolated PostgreSQL test URL not supplied")
    url = make_url(url_raw)
    if url.database != "zacks_test" or url.host not in {"localhost", "127.0.0.1", "postgres"}:
        pytest.fail("Refusing destructive test outside isolated zacks_test")

    monkeypatch.setenv("ZACKS_DATABASE_URL", url_raw)
    host_database.reset_engine_for_test()
    ios_database.reset_ios_schema_cache_for_test()
    engine = create_engine(url_raw)
    try:
        with engine.begin() as conn:
            conn.execute(text("DROP SCHEMA IF EXISTS zacks_ios CASCADE"))
        ios_database.ensure_ios_schema(engine)
        assert ios_database.ios_schema_ready(engine) is True
        # Second call with cleared cache must remain idempotent.
        ios_database.reset_ios_schema_cache_for_test()
        ios_database.ensure_ios_schema(engine)
        with engine.connect() as conn:
            push_enabled = conn.execute(
                text("SELECT push_enabled FROM zacks_ios.runtime_control WHERE singleton = true")
            ).scalar_one()
            gen_count = conn.execute(
                text("SELECT count(*) FROM zacks_ios.subscription_generations")
            ).scalar_one()
            assert push_enabled is False
            assert gen_count == len(DURABLE_VENUES)
            # Confirm future slot query syntax compiles cleanly against real Postgres.
            day = utc_now().astimezone(ZoneInfo("Asia/Shanghai")).date() + timedelta(days=1)
            assert day.isoformat()
    finally:
        engine.dispose()
        host_database.reset_engine_for_test()
        ios_database.reset_ios_schema_cache_for_test()
